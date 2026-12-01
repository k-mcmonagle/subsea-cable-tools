"""BAS depth ranges and slope guides for the planner's live profiles."""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import defaultdict
import math
import re

from ..slope_utils import contiguous_runs
from . import schema, tools


DEPTH_LABELS = {"burial": "Predicted burial / lowering", "cover": "Predicted cover", "target": "Target burial"}
DEPTH_COLORS = {"burial": "#8046a5", "cover": "#b45013", "target": "#1b7f3b"}
SLOPE_FIELDS = {"up": "max_upslope_deg", "down": "max_downslope_deg", "cross": "max_cross_tilt_deg"}
_NUMBER = r"(?:\d+(?:[.,]\d*)?|[.,]\d+)"
_BAND = re.compile(rf"({_NUMBER})\s*m?(?:\s*(?:-|–|—|to)\s*({_NUMBER})\s*m?)?", re.I)


def depth_band(value, upper=None):
    """Metres, positive down. A mapped maximum column requires both cells."""
    match = _BAND.fullmatch(str(value if value is not None else "").strip())
    if not match:
        return None
    lo = float(match[1].replace(",", "."))
    hi = float((match[2] or match[1]).replace(",", "."))
    if upper is not None:
        other = _BAND.fullmatch(str(upper).strip())
        if not other or match[2] or other[2]:
            return None
        hi = float(other[1].replace(",", "."))
    return (lo, hi) if math.isfinite(hi) and 0 <= lo <= hi else None


def prediction_runs(rows, mapping, scope=None):
    """Unambiguous (start, end, minimum, maximum) runs and omission counts."""
    low, high = mapping.get("value"), mapping.get("maximum")
    if not low:
        return [], ""
    changes = defaultdict(list)
    invalid = 0
    for row in rows:
        cells = row.get("values") or {}
        value = cells.get(low, "")
        upper = cells.get(high, "") if high else None
        if not str(value).strip() and not str(upper or "").strip():
            continue
        band = depth_band(value, upper)
        a, b = row.get("start_kp"), row.get("end_kp")
        if band is None or a is None or b is None or not (math.isfinite(a) and math.isfinite(b) and a < b):
            invalid += 1
            continue
        if scope:
            a, b = max(a, scope[0]), min(b, scope[1])
        if a < b:
            changes[a].append((band, 1))
            changes[b].append((band, -1))
    runs, counts = [], {}
    previous = None
    conflict = 0.0
    for kp in sorted(changes):
        if len(counts) == 1:
            band = next(iter(counts))
            if runs and runs[-1][1] == previous and runs[-1][2:] == band:
                runs[-1] = (runs[-1][0], kp, *band)
            else:
                runs.append((previous, kp, *band))
        elif counts:
            conflict += kp - previous
        for band, increment in changes[kp]:
            counts[band] = counts.get(band, 0) + increment
            if not counts[band]:
                del counts[band]
        previous = kp
    issues = []
    if invalid:
        issues.append(f"{invalid} incomplete or invalid row(s)")
    if conflict:
        issues.append(f"{conflict:g} km with conflicting predictions")
    return runs, ", ".join(issues)


def plot_band(runs, profile=None, coverage=None):
    """Step edges, or the same offsets below a positive-down sampled seabed.

    Interpolate at BAS boundaries inside a valid survey run. Keep each
    station inside the interval and break the curves at gaps and survey seams.
    """
    xs, low, high = [], [], []
    if not runs:
        return xs, low, high
    nan = float("nan")
    if profile is None:
        for a, b, lo, hi in runs:
            if xs and xs[-1] != a:
                xs.append(a)
                low.append(nan)
                high.append(nan)
            xs.extend((a, b))
            low.extend((lo, lo))
            high.extend((hi, hi))
        return xs, low, high
    ends = [b for _a, b, _lo, _hi in runs]
    kps, depths = profile.kps, profile.depths
    if coverage is None:
        coverage = contiguous_runs(kps, depths, group_ids=profile.source_ids or None)
    for first, last in coverage:
        idx = bisect_right(ends, kps[first])
        last_end = None
        while idx < len(runs) and runs[idx][0] < kps[last]:
            a, b, lo, hi = runs[idx]
            idx += 1
            a, b = max(a, kps[first]), min(b, kps[last])
            if a >= b:
                continue
            left = bisect_right(kps, a, first, last + 1)
            right = bisect_left(kps, b, left, last + 1)
            if xs and a != last_end:
                xs.append(a)
                low.append(nan)
                high.append(nan)
            baseline = [profile.depth_at(a), *depths[left:right], profile.depth_at(b)]
            xs.extend([a, *kps[left:right], b])
            low.extend(d + lo for d in baseline)
            high.extend(d + hi for d in baseline)
            last_end = b
    return xs, low, high


def slope_runs(settings, plan, sections, registry):
    """Travel-relative limits on the plot's increasing-KP pitch axis."""
    mode = settings.get("slope_mode")
    out = {key: [] for key in ("up", "down", "port", "starboard")}
    if mode == "manual":
        ranges = [(plan.get("scope_start_kp"), plan.get("scope_end_kp"), settings)]
    elif mode == "tool":
        default_id, default_config = tools.plan_default_tool(plan)
        configs = {(t["tool_id"], c.get("config_id")): c for t in registry for c in tools.parse_configs(t)}
        ranges = []
        for s in schema.ordered_sections(sections):
            if s.get("kind") == schema.SECTION_BURIAL:
                tool = s.get("tool_id") or default_id
                config = s.get("tool_config_id") or (default_config if not s.get("tool_id") else "")
                ranges.append((s["start_kp"], s["end_kp"], configs.get((tool, config), {})))
    else:
        return out
    direction = -1 if int(plan.get("direction") or 1) < 0 else 1
    for a, b, config in ranges:
        if a is None or b is None or b <= a:
            continue
        for key, field in SLOPE_FIELDS.items():
            try:
                value = float(config[field])
            except (KeyError, ValueError, TypeError):
                continue
            if not 0 <= value <= 90:
                continue
            limits = (("port", -value), ("starboard", value)) if key == "cross" else (
                (key, value * direction if key == "up" else -value * direction),)
            for curve, limit in limits:
                out[curve].append((a, b, limit, limit))
    return out
