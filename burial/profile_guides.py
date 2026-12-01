"""BAS depth ranges and slope guides for the planner's live profiles."""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import defaultdict
import math
import re
from typing import NamedTuple, Optional
import unicodedata

from ..slope_utils import contiguous_runs
from . import schema, tools


BAS_DEPTHS = ("burial", "cover", "bas_target")
DEPTH_LABELS = {"burial": "Predicted burial / lowering", "cover": "Predicted cover",
                "bas_target": "BAS target", "target": "Plan target burial"}
DEPTH_COLORS = {"burial": "#8046a5", "cover": "#b45013", "bas_target": "#006b86", "target": "#1b7f3b"}
SLOPE_FIELDS = {"up": "max_upslope_deg", "down": "max_downslope_deg", "cross": "max_cross_tilt_deg"}
_NUMBER = r"(?:\d+(?:[.,]\d*)?|[.,]\d+)"
_UNIT = r"(?:m|metres?|meters?)"
_VALUE = rf"({_NUMBER})\s*(?:{_UNIT})?"
_SCALAR = re.compile(_VALUE, re.I)
_INTERVAL = re.compile(rf"(≥|>=|>)?\s*{_VALUE}\s*(?:-|to)\s*(≤|<=|<)?\s*{_VALUE}", re.I)
_BETWEEN = re.compile(rf"between\s+{_VALUE}\s+and\s+{_VALUE}", re.I)
_PREFIX = {
    "<": r"<|less than|under|shallower than", ">": r">|greater than|more than|over|deeper than",
    "≤": r"≤|<=|at most|up to|(?:no|not) (?:more|greater) than|less than or equal to|maximum(?: of)?|max\.?",
    "≥": r"≥|>=|at least|(?:no|not) less than|greater than or equal to|minimum(?: of)?|min\.?",
}
_SUFFIX = {"≤": r"or less|or shallower|or lower|max(?:imum)?\.?",
           "≥": r"or more|or deeper|or greater|and over|min(?:imum)?\.?|\+"}
_QUALIFIED = [(op, re.compile(rf"(?:{words})\s*{_VALUE}", re.I)) for op, words in _PREFIX.items()]
_QUALIFIED.extend((op, re.compile(rf"{_VALUE}\s*(?:{words})", re.I)) for op, words in _SUFFIX.items())
_DASHES = str.maketrans("‐‑‒–—−", "------")


class DepthBand(NamedTuple):
    low: Optional[float]
    high: Optional[float]
    low_closed: bool = True
    high_closed: bool = True

    @property
    def limit(self):
        if self.low is None:
            return "≤" if self.high_closed else "<"
        if self.high is None:
            return "≥" if self.low_closed else ">"
        return ""

    def label(self):
        if self.limit:
            value = self.high if self.low is None else self.low
            return f"{self.limit} {value:g} m"
        if self.low == self.high:
            return f"{self.low:g} m"
        if self.low_closed and self.high_closed:
            return f"{self.low:g} to {self.high:g} m"
        return f"{self.low:g} {'≤' if self.low_closed else '<'} depth {'≤' if self.high_closed else '<'} {self.high:g} m"


def _bounded(lo, hi, low_closed=True, high_closed=True):
    if not math.isfinite(hi) or lo > hi or (lo == hi and not (low_closed and high_closed)):
        return None
    return DepthBand(lo, hi, low_closed, high_closed)


def _depth_cell(value):
    text = unicodedata.normalize("NFKC", str(value if value is not None else "")).translate(_DASHES)
    text = " ".join(text.lower().split())
    text = re.sub(r"([<>])\s+=", r"\1=", text)
    match = _SCALAR.fullmatch(text)
    if match:
        n = float(match[1].replace(",", "."))
        return _bounded(n, n)
    match = _INTERVAL.fullmatch(text)
    if match:
        return _bounded(float(match[2].replace(",", ".")), float(match[4].replace(",", ".")),
                        match[1] != ">", match[3] != "<")
    match = _BETWEEN.fullmatch(text)
    if match:
        lo = float(match[1].replace(",", "."))
        hi = float(match[2].replace(",", "."))
        return _bounded(lo, hi)
    # A plus can also appear between the number and the unit ("2+ m").
    text = re.sub(rf"\+\s*({_UNIT})$", r" \1+", text)
    for op, pattern in _QUALIFIED:
        match = pattern.fullmatch(text)
        if match:
            n = float(match[1].replace(",", "."))
            if not math.isfinite(n) or (op == "<" and n == 0):
                return None
            if op in ("<", "≤"):
                return DepthBand(None, n, high_closed=op == "≤")
            return DepthBand(n, None, low_closed=op == "≥")
    return None


def depth_band(value, upper=None):
    """Positive-down metres. Preserve one-sided and strict limits explicitly."""
    lower = _depth_cell(value)
    if upper is None:
        return lower
    higher = _depth_cell(upper)
    if not str(upper).strip():
        return lower if lower and lower.low != lower.high else None
    if value is None or not str(value).strip():
        return higher if higher and higher.low != higher.high else None
    if not lower or not higher or lower.low is None or higher.high is None:
        return None
    if lower.high not in (None, lower.low) or higher.low not in (None, higher.high):
        return None
    return _bounded(lower.low, higher.high, lower.low_closed, higher.high_closed)


def _unique_runs(values, scope, conflict_label):
    """Sweep once. Agreement extends a run, disagreement leaves a gap."""
    changes = defaultdict(list)
    invalid = 0
    for row, band in values:
        a, b = row.get("start_kp"), row.get("end_kp")
        if a is None or b is None or not (math.isfinite(a) and math.isfinite(b) and a < b):
            invalid += 1
            continue
        if scope:
            a, b = max(a, scope[0]), min(b, scope[1])
        if a < b:
            if band is None:
                invalid += 1
                continue
            changes[a].append((band, 1))
            changes[b].append((band, -1))
    runs, counts = [], {}
    previous = None
    conflict = 0.0
    for kp in sorted(changes):
        if len(counts) == 1:
            band = next(iter(counts))
            if runs and runs[-1][1] == previous and runs[-1][2] == band:
                runs[-1] = (runs[-1][0], kp, band)
            else:
                runs.append((previous, kp, band))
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
        issues.append(f"{conflict:g} km with conflicting {conflict_label}")
    return runs, ", ".join(issues)


def prediction_runs(rows, mapping, scope=None):
    low, high = mapping.get("value"), mapping.get("maximum")
    if not low:
        return [], ""

    def values():
        for row in rows:
            cells = row.get("values") or {}
            first, second = cells.get(low, ""), cells.get(high, "") if high else None
            if any(v is not None and str(v).strip() for v in (first, second)):
                yield row, depth_band(first, second)
    return _unique_runs(values(), scope, "predictions")


def surface_class_runs(rows, column, scope=None):
    labels = {}

    def values():
        for row in rows:
            value = (row.get("values") or {}).get(column)
            label = str(value).strip() if value is not None else ""
            if label:
                key = " ".join(label.casefold().split())
                labels.setdefault(key, label)
                yield row, key
    runs, issue = _unique_runs(values(), scope, "surface classes")
    return [(a, b, labels[key]) for a, b, key in runs], issue


def plot_band(runs, profile=None, coverage=None, markers=None):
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
            if markers is not None:
                markers.append(((a + b) / 2, lo))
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
            if markers is not None:
                mid = (a + b) / 2
                markers.append((mid, profile.depth_at(mid) + lo))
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
