# -*- coding: utf-8 -*-
"""Standalone HTML report for a burial plan (pure python).

One self-contained file (inline CSS, base64-embedded profile image) so the
report can be emailed or archived beside the GeoPackage. Nothing is computed
here beyond formatting: every value comes from the plan registry rows the
Review tab already holds, so the report always matches the tool state it was
exported from.
"""

from __future__ import annotations

import base64
import html
import json
from typing import Dict, List, Optional, Sequence

from ..workbench import schema as wb_schema
from . import attribute_rules
from . import events as ev
from . import schema
from . import risk
from .risk_scale import RiskScale
from . import target_depth
from . import tools as tools_mod

_KIND_LABELS = {
    wb_schema.RULE_KIND_THRESHOLD: "Water depth / slope threshold",
    wb_schema.RULE_KIND_PROXIMITY: "Crossings / proximity",
    wb_schema.RULE_KIND_POLYGON: "Seabed soils / polygon class",
    wb_schema.RULE_KIND_KP_TABLE: "KP range table",
    wb_schema.RULE_KIND_MANUAL: "Manual ranges",
}

_CSS = """
body { font-family: Segoe UI, Arial, sans-serif; color: #1a1a1a;
       margin: 2.2em auto; max-width: 62em; padding: 0 1em; }
h1 { font-size: 1.5em; margin-bottom: 0.1em; }
h2 { font-size: 1.15em; border-bottom: 1px solid #ccc; padding-bottom: 0.15em;
     margin-top: 1.6em; }
table { border-collapse: collapse; width: 100%; font-size: 0.85em;
        margin: 0.6em 0; }
th, td { border: 1px solid #d0d0d0; padding: 3px 7px; text-align: left;
         vertical-align: top; }
th { background: #f2f2f2; }
tr:nth-child(even) td { background: #fafafa; }
.meta { color: #555; font-size: 0.9em; }
.badge { display: inline-block; padding: 1px 9px; border-radius: 9px;
         font-size: 0.8em; font-weight: 600; }
.badge.draft { background: #e8f5e9; color: #1b5e20; }
.badge.stale { background: #fff3cd; color: #7a4f00; }
.badge.issued { background: #e3f2fd; color: #0d47a1; }
.kind-burial { color: #1b7f3b; font-weight: 600; }
.kind-skip { color: #d62728; }
.kind-insufficient_info { color: #757575; }
.summary { display: flex; flex-wrap: wrap; gap: 1.6em; margin: 0.8em 0; }
.summary div { min-width: 8em; }
.summary .big { font-size: 1.3em; font-weight: 600; }
.note { background: #fff8e1; border: 1px solid #f0e0a0; padding: 0.5em 0.8em;
        font-size: 0.85em; margin: 1em 0; }
.muted { color: #777; font-size: 0.85em; margin: 0.2em 0 0.6em; }
img.profile { max-width: 100%; border: 1px solid #ccc; margin: 0.5em 0; }
.footer { margin-top: 2.5em; color: #777; font-size: 0.8em;
          border-top: 1px solid #ccc; padding-top: 0.5em; }
@media print { body { margin: 0.5em; } }
"""


def _esc(value) -> str:
    return html.escape(str(value if value is not None else ""))


def _kp(value) -> str:
    return schema.format_kp(value)


def _num(value, places: int) -> str:
    try:
        return f"{float(value):.{places}f}"
    except (TypeError, ValueError):
        return ""


def _config(row: Dict) -> Dict:
    try:
        config = json.loads(row.get("config_json") or "{}")
    except (ValueError, TypeError):
        return {}
    return config if isinstance(config, dict) else {}


def section_kind_label(kind: str, method: str) -> str:
    return schema.section_kind_label(kind, method)


def section_reason_text(section: Dict) -> str:
    """Readable rendering of a section's reason_json (mirrors the Builder tab)."""
    try:
        reason = json.loads(section.get("reason_json") or "{}")
    except (ValueError, TypeError):
        return ""
    parts: List[str] = []
    if reason.get("dominant_rule"):
        parts.append(f"Excluded by {reason['dominant_rule']}")
    elif reason.get("fired_rules"):
        parts.append("Excluded by " + ", ".join(reason["fired_rules"][:3]))
    if reason.get("below_min_length"):
        parts.append("below minimum section length")
    if reason.get("insufficient_information"):
        parts.append("Insufficient Information")
    if reason.get("insufficient_dismissed"):
        parts.append("no data (Insufficient Information dismissed)")
    overrides = reason.get("insufficient_override") or []
    if overrides:
        ranges = ", ".join(f"KP {_kp(entry[0])}-{_kp(entry[1])}"
                           for entry in overrides if len(entry) >= 2)
        parts.append(f"no data over {ranges} — Insufficient Information "
                     "resolved as burial by engineer")
    if reason.get("manual"):
        parts.append("manual")
    if reason.get("dangling_start"):
        parts.append("no end event before scope end")
    for conflict in reason.get("exclusion_conflicts") or []:
        rules = ", ".join(conflict.get("rules") or []) or "configured rule"
        parts.append(f"Manual burial overlaps Exclusion Area ({rules}) at KP "
                     f"{_kp(conflict.get('start_kp'))}-{_kp(conflict.get('end_kp'))}")
    for entry in reason.get("screening") or []:
        parts.append(f"Screening: {entry.get('rule')} KP "
                     f"{_kp(entry.get('start_kp'))}-{_kp(entry.get('end_kp'))}")
    for flag in reason.get("influence_flags") or []:
        parts.append(flag.get("message") or "")
    return "; ".join(p for p in parts if p)


def rule_condition_text(rule: Dict) -> str:
    """Compact human-readable summary of one rule's condition config."""
    config = _config(rule)
    kind = rule.get("kind") or ""
    parts: List[str] = []
    if kind == wb_schema.RULE_KIND_THRESHOLD:
        profile = (config.get("profile") or "depth").lower()
        if profile == "slope":
            component = config.get("slope_component") or "long"
            profile = {"long": "longitudinal slope", "cross": "cross slope",
                       "absolute": "absolute slope"}.get(component,
                                                         f"{component} slope")
        if config.get("bands"):
            parts.append(f"{profile}: WD-banded limits "
                         f"({len(config.get('bands') or [])} bands)")
        elif config.get("slope_signed"):
            down = config.get("downslope_max_deg")
            up = config.get("upslope_max_deg")
            limits = []
            if down is not None:
                limits.append(f"down-slope > {down}°")
            if up is not None:
                limits.append(f"up-slope > {up}°")
            parts.append("signed slope: " + (" or ".join(limits) or "—"))
        else:
            op = config.get("op") or ">"
            value = config.get("value")
            unit = "°" if "slope" in profile else " m"
            text = f"{profile} {op} {value}{unit}"
            if op == "between" and config.get("value2") is not None:
                text = (f"{profile} between {value} and "
                        f"{config.get('value2')}{unit}")
            parts.append(text)
        if config.get("slope_window_m"):
            parts.append(f"slope window {config['slope_window_m']} m")
    elif kind == wb_schema.RULE_KIND_PROXIMITY:
        parts.append(f"within {config.get('distance_m') or 0} m")
        if config.get("buffer_field"):
            parts.append(f"per-feature buffer field '{config['buffer_field']}'")
        if config.get("filter_expression"):
            parts.append(f"filter: {config['filter_expression']}")
    elif kind == wb_schema.RULE_KIND_POLYGON:
        values = ", ".join(config.get("match_values") or [])
        ranges = [attribute_rules.describe_rule(rule, config.get("attribute"))
                  for rule in (config.get("match_rules") or [])
                  if isinstance(rule, dict)]
        if config.get("match_expression"):
            parts.append(f"match: {config['match_expression']}")
        elif config.get("attribute"):
            if values:
                parts.append(f"{config.get('attribute')} in [{values}]")
            if ranges:
                parts.append(" or ".join(ranges))
        corridor_mode = (config.get("route_buffer_mode") or "").lower()
        if corridor_mode == "fixed" and config.get("route_buffer_m"):
            parts.append(f"within {config['route_buffer_m']} m of route")
        elif corridor_mode == "wd" and config.get("route_buffer_wd"):
            parts.append(f"within {config['route_buffer_wd']} ×WD of route")
    elif kind == wb_schema.RULE_KIND_KP_TABLE:
        from . import kp_table
        parts.append(f"fields {config.get('start_field') or 'start_kp'}/"
                     f"{config.get('end_field') or 'end_kp'} "
                     f"({kp_table.unit(config)})")
        parts.append(f"KPs on {kp_table.reference_text(config)}")
        if config.get("filter_expression"):
            parts.append(f"filter: {config['filter_expression']}")
    elif kind == wb_schema.RULE_KIND_MANUAL:
        ranges = config.get("ranges") or []
        parts.append(", ".join(f"{_kp(r.get('start_kp'))}-{_kp(r.get('end_kp'))}"
                               for r in ranges) or "no ranges")
    elif kind == schema.RULE_KIND_COVERAGE:
        source = (config.get("coverage_source") or "bathymetry").lower()
        if source == "polygon":
            parts.append("route outside the coverage polygons -> "
                         "Insufficient Information")
            if config.get("match_expression"):
                parts.append(f"filter: {config['match_expression']}")
        else:
            parts.append("bathymetry stations without a depth sample -> "
                         "Insufficient Information")
    from . import generation as _generation

    ext = _generation.extension_config(config)
    if ext["before"] or ext["after"]:
        unit = "×WD" if ext["mode"] == _generation.EXTEND_MODE_WD else "m"
        parts.append(f"extended {ext['before']:g}/{ext['after']:g} {unit} "
                     "(before/after)")
    if config.get("influence_before_m") or config.get("influence_after_m"):
        parts.append(f"influence {config.get('influence_before_m') or 0}/"
                     f"{config.get('influence_after_m') or 0} m")
    scope_ranges = config.get("scope_ranges") or []
    if scope_ranges:
        parts.append("applies KP " + ", ".join(
            f"{_kp(r.get('start_kp'))}-{_kp(r.get('end_kp'))}"
            for r in scope_ranges))
    return "; ".join(parts)


def _target_text(plan: Dict) -> str:
    default = target_depth.plan_default(plan)
    ranges = target_depth.plan_ranges(plan)
    if not default and not ranges:
        return "—"
    return target_depth.summary_text(default, ranges).rstrip(".")


def _table(headers: Sequence[str], rows: Sequence[Sequence[str]],
           raw: bool = False) -> str:
    """rows are already-escaped (raw=True) or plain text cells."""
    head = "".join(f"<th>{_esc(h)}</th>" for h in headers)
    body = []
    for row in rows:
        cells = "".join(f"<td>{cell if raw else _esc(cell)}</td>" for cell in row)
        body.append(f"<tr>{cells}</tr>")
    return (f"<table><thead><tr>{head}</tr></thead>"
            f"<tbody>{''.join(body)}</tbody></table>")


def build_report_html(plan: Dict,
                      sections: Sequence[Dict],
                      events: Sequence[Dict],
                      rules: Sequence[Dict],
                      inputs: Sequence[Dict],
                      generation: Optional[Dict] = None,
                      change_log: Optional[Sequence[Dict]] = None,
                      profile_png: Optional[bytes] = None,
                      now_utc: str = "",
                      hazards: Optional[Sequence[Dict]] = None,
                      risk_checks: Optional[Sequence[Dict]] = None,
                      tools: Optional[Sequence[Dict]] = None,
                      path_result: Optional[Dict] = None,
                      path_state: Optional[Dict[str, str]] = None,
                      path_vessel: Optional[Dict] = None,
                      ground_units: Optional[Sequence[Dict]] = None,
                      ground_classes: Optional[Sequence[Dict]] = None,
                      bas_rows: Optional[Sequence[Dict]] = None,
                      bas_columns: Optional[Sequence[Dict]] = None,
                      profile_caption: str = "") -> str:
    """Assemble the full report; pure formatting, no QGIS access."""
    # Sections without their own tool use the plan default tool's type.
    method = tools_mod.plan_label_method(plan, tools or [])
    plan_methods = []
    for section in sections:
        if section.get("kind") == schema.SECTION_BURIAL:
            m = ev.section_method(section, method)
            if m not in plan_methods:
                plan_methods.append(m)
    event_label_map = ev.event_labels(list(events), list(sections), method)
    status = plan.get("status") or ""
    now = now_utc or schema.utc_now_iso()
    scope_start = float(plan.get("scope_start_kp") or 0.0)
    scope_end = float(plan.get("scope_end_kp") or 0.0)
    scope_km = abs(scope_end - scope_start)

    def total(kind: str) -> float:
        return sum(float(s.get("length_km") or 0.0) for s in sections
                   if s.get("kind") == kind)

    burial_km = total(schema.SECTION_BURIAL)
    skip_km = total(schema.SECTION_SKIP)
    insufficient_km = total(schema.SECTION_INSUFFICIENT)
    pct = (100.0 * burial_km / scope_km) if scope_km > 0 else 0.0

    parts: List[str] = []
    parts.append("<!DOCTYPE html><html><head><meta charset='utf-8'>")
    parts.append(f"<title>Burial plan — {_esc(plan.get('name'))}</title>")
    parts.append(f"<style>{_CSS}</style></head><body>")

    # -- header ---------------------------------------------------------------
    badge = (f"<span class='badge {_esc(status)}'>{_esc(status)}</span>"
             if status else "")
    parts.append(f"<h1>Burial plan — {_esc(plan.get('name'))} {badge}</h1>")
    direction = "A → B (with increasing KP)" if int(plan.get("direction") or 1) >= 0 \
        else "B → A (against KP)"
    default_tool_id, default_config_id = tools_mod.plan_default_tool(plan)
    default_tool_text = tools_mod.tool_display(
        tools or [], default_tool_id, default_config_id)
    meta = [
        ("Tools in plan", ", ".join(schema.METHOD_LABELS.get(m, m)
                                    for m in (plan_methods or [method]))),
        ("Default burial tool", default_tool_text or "—"),
        ("RPL", f"{plan.get('rpl_name') or '—'}"
                + (f" ({plan.get('rpl_revision')})" if plan.get("rpl_revision") else "")),
        ("Scope", f"KP {_kp(scope_start)} – {_kp(scope_end)} ({scope_km:.3f} km)"),
        ("Direction of installation", direction),
        ("Plan revision", plan.get("rev_label") or "—"),
        ("Target burial depth", _target_text(plan)),
        ("Description", plan.get("description") or "—"),
    ]
    parts.append("<p class='meta'>" + "<br>".join(
        f"<b>{_esc(k)}:</b> {_esc(v)}" for k, v in meta) + "</p>")
    target_ranges = target_depth.plan_ranges(plan)
    if target_ranges:
        parts.append("<h3>Target burial depth by KP range</h3>")
        parts.append(_table(
            ("Start KP", "End KP", "Length (km)", "Target (m)", "Notes"),
            [(_kp(r["start_kp"]), _kp(r["end_kp"]),
              f"{r['end_kp'] - r['start_kp']:.3f}", f"{r['depth_m']:g}",
              r.get("notes") or "") for r in target_ranges]))
        parts.append("<p class='meta'>Outside these ranges the default "
                     "target applies.</p>")
    if plan.get("notes"):
        parts.append(f"<p class='meta'><b>Notes:</b> {_esc(plan.get('notes'))}</p>")
    parts.append(
        "<div class='note'><b>Beta</b> — sanity-check the output. All criteria "
        "values are user-entered; see the Exclusion stack's source references "
        "below.</div>")

    # -- summary --------------------------------------------------------------
    parts.append("<h2>Summary</h2><div class='summary'>")
    for label, value in (
            ("Burial", f"{burial_km:.3f} km ({pct:.0f}%)"),
            ("Skips", f"{skip_km:.3f} km"),
            ("Insufficient information", f"{insufficient_km:.3f} km"),
            ("Sections", str(len(sections))),
            ("Events", str(len(events)))):
        parts.append(f"<div><div class='big'>{_esc(value)}</div>"
                     f"{_esc(label)}</div>")
    parts.append("</div>")
    by_conclusion: Dict[str, float] = {}
    for section in sections:
        key = section.get("conclusion") or ""
        by_conclusion[key] = by_conclusion.get(key, 0.0) \
            + float(section.get("length_km") or 0.0)
    conclusion_rows = [
        (schema.CONCLUSION_LABELS.get(key, key) or "(unassigned)",
         f"{value:.3f} km")
        for key, value in sorted(by_conclusion.items()) if value > 0]
    if conclusion_rows:
        parts.append(_table(("Operating-envelope conclusion", "Length"),
                            conclusion_rows))

    # -- profile --------------------------------------------------------------
    if profile_png or profile_caption:
        parts.append("<h2>Longitudinal profile</h2>")
    if profile_png:
        encoded = base64.b64encode(profile_png).decode("ascii")
        parts.append(f"<img class='profile' alt='Saved plan profile' "
                     f"src='data:image/png;base64,{encoded}'>")
    if profile_caption:
        parts.append(f"<p>{_esc(profile_caption)}</p>")

    # -- installation paths --------------------------------------------------
    parts.append("<h2>Installation paths</h2>")
    if path_result and path_result.get("tool_path_wkt"):
        try:
            path_summary = json.loads(path_result.get("summary_json") or "{}")
        except (ValueError, TypeError):
            path_summary = {}
        try:
            path_config = json.loads(path_result.get("config_json") or "{}")
        except (ValueError, TypeError):
            path_config = {}
        try:
            path_diagnostics = json.loads(
                path_result.get("diagnostics_json") or "[]")
        except (ValueError, TypeError):
            path_diagnostics = []
        state = path_state or {}
        objective = {
            "fillet": "Tangent circular fillets",
            "through_ac": "Pass through every course change",
        }.get(path_config.get("mode"), path_config.get("mode") or "—")
        if path_summary.get("radius_rules_count"):
            radius_text = (
                f"{_num(path_summary.get('radius_min_m'), 1)} – "
                f"{_num(path_summary.get('radius_max_m'), 1)} m "
                f"(depth-based, "
                f"{int(path_summary.get('radius_rules_count') or 0)} band(s); "
                f"tool floor {_num(path_summary.get('radius_m'), 1)} m)")
        else:
            radius_text = f"{_num(path_summary.get('radius_m'), 1)} m"
        vessel_radius = 0.0
        try:
            vessel_radius = float(
                (path_vessel or {}).get("min_turn_radius_m") or 0.0)
        except (TypeError, ValueError):
            vessel_radius = 0.0
        if not path_summary.get("barge_generated"):
            vessel_check = "no barge track generated"
        elif path_summary.get("barge_min_radius_m") is None:
            vessel_check = "the barge track is straight"
        elif vessel_radius <= 0.0:
            vessel_check = (
                f"tightest barge turn "
                f"{_num(path_summary.get('barge_min_radius_m'), 0)} m "
                "(no vessel minimum turning radius registered)")
        else:
            track_radius = float(path_summary.get("barge_min_radius_m"))
            name = (path_vessel or {}).get("name") or "vessel"
            if track_radius + 1e-6 < vessel_radius:
                vessel_check = (
                    f"EXCEEDED — tightest barge turn {_num(track_radius, 0)} "
                    f"m is inside {name}'s {_num(vessel_radius, 0)} m "
                    "minimum")
            else:
                vessel_check = (
                    f"OK — tightest barge turn {_num(track_radius, 0)} m ≥ "
                    f"{name} minimum {_num(vessel_radius, 0)} m")
        depth_diff_worst = path_summary.get("depth_diff_worst_m")
        path_meta = [
            ("Generated", path_result.get("generated_utc") or "—"),
            ("Tool-path state", state.get("tool") or "unknown"),
            ("Barge-track state", state.get("barge") or "missing"),
            ("Objective", objective),
            ("Tool", path_summary.get("tool") or "—"),
            ("Minimum turning radius", radius_text),
            ("Tool-path length", f"{_num(path_summary.get('length_m'), 1)} m"),
            ("Maximum / RMS RPL offset",
             f"{_num(path_summary.get('max_offset_m'), 1)} / "
             f"{_num(path_summary.get('rms_offset_m'), 1)} m"),
            ("Maximum DCC",
             (f"{_num(path_summary.get('dcc_max_abs_m'), 1)} m at KP "
              f"{_kp(path_summary.get('dcc_max_kp'))}")
             if path_summary.get("dcc_max_abs_m") is not None else "—"),
            ("Course changes",
             str(path_summary.get("course_change_count") or 0)),
            ("Compound clusters",
             str(path_summary.get("compound_cluster_count") or 0)),
            ("Course changes not met exactly (best fit / review)",
             str(path_summary.get("best_fit_count") or 0)),
            ("Controls in an extended turning manoeuvre",
             str(path_summary.get("recovery_control_count") or 0)),
            ("Wide endpoint recovery",
             "yes — review route scope"
             if path_summary.get("wide_recovery") else "no"),
            ("Deviation-threshold reviews",
             str(path_summary.get("deviation_review_count") or 0)),
            ("Manual path adjustments",
             str(path_summary.get("adjustment_count") or 0)),
            ("Layback profile", path_summary.get("layback_name") or "—"),
            ("Layback range",
             (f"{_num(path_summary.get('layback_min_m'), 1)} – "
              f"{_num(path_summary.get('layback_max_m'), 1)} m")
             if path_summary.get("barge_generated") else "not generated"),
            ("Barge-track length",
             f"{_num(path_summary.get('barge_length_m'), 1)} m"
             if path_summary.get("barge_generated") else "—"),
            ("Vessel turn check", vessel_check),
            ("Worst path-vs-RPL depth difference",
             f"{float(depth_diff_worst):+.1f} m"
             if depth_diff_worst is not None else "not sampled"),
        ]
        if path_summary.get("plough_runs"):
            runs = path_summary["plough_runs"]
            path_meta.append(("Plough coverage (PLDN to PLUP)",
                              ", ".join(f"KP {_kp(run['pldn_kp'])} to {_kp(run['plup_kp'])}"
                                        for run in runs)))
            if path_summary.get("barge_generated"):
                path_meta.append(("Tow track", "During plough deployments only. Vessel transit is omitted."))
            if path_summary.get("omitted_adjustments"):
                path_meta.append(("Manual offsets outside the plough run interiors",
                                  f"{path_summary['omitted_adjustments']} omitted"))
        parts.append("<p class='meta'>" + "<br>".join(
            f"<b>{_esc(key)}:</b> {_esc(value)}"
            for key, value in path_meta) + "</p>")
        parts.append(
            "<p class='muted'>Bounded-curvature planning geometry only: "
            "constant-radius joins may change curvature abruptly. The barge "
            "track is a horizontal tow-point offset and is not a dynamic "
            "tow/catenary/current simulation.</p>")
        diagnostic_rows = []
        for item in path_diagnostics if isinstance(path_diagnostics, list) else []:
            depth_diff = item.get("depth_diff_m")
            diagnostic_rows.append((
                _kp(item.get("kp")), _num(item.get("turn_deg"), 2),
                item.get("side") or "", item.get("solution") or "",
                _num(item.get("radius_m"), 0),
                _num(item.get("miss_m"), 2),
                _num(item.get("max_offset_m"), 2),
                (f"{float(depth_diff):+.1f}" if depth_diff is not None
                 else "—"),
                item.get("status") or "", item.get("message") or ""))
        if diagnostic_rows:
            parts.append(_table(
                ("KP", "Course change (°)", "Side", "Solution", "Radius (m)",
                 "Vertex miss (m)", "Cluster offset (m)", "Depth Δ (m)",
                 "Status", "Message"),
                diagnostic_rows))
    else:
        parts.append("<p class='muted'>No installation path has been generated.</p>")

    # -- sections -------------------------------------------------------------
    from . import section_notes
    custom_columns = section_notes.note_columns(plan)
    parts.append("<h2>Sections</h2>")
    section_refs = schema.section_refs(
        sections, int(plan.get("direction") or 1), method)
    parts.append(f"<p class='muted'>{_esc(schema.section_ref_legend(method, sections))}"
                 "</p>")
    section_rows = []
    for section in schema.ordered_sections(sections, plan.get("direction") or 1):
        kind = section.get("kind") or ""
        custom = section_notes.values(section)
        section_rows.append((
            _esc(section_refs.get(str(section.get("section_id") or ""), "")),
            f"<span class='kind-{_esc(kind)}'>"
            f"{_esc(section_kind_label(kind, ev.section_method(section, method)))}</span>",
            _kp(section.get("start_kp")), _kp(section.get("end_kp")),
            _num(section.get("length_km"), 3),
            _esc(section.get("state")),
            _esc(schema.CONCLUSION_LABELS.get(section.get("conclusion") or "", "")),
            _esc(section.get("confidence")),
            _esc(tools_mod.section_tool_display(section, plan, tools or [])),
            _esc(schema.SKIP_HANDLING_LABELS.get(
                section.get("skip_handling") or "", "")
                if kind == schema.SECTION_SKIP else ""),
            _esc(section_reason_text(section)),
            _esc(section.get("notes")),
            *(_esc(section_notes.cell_text(custom.get(name))).replace("\n", "<br>") for name in custom_columns),
        ))
    parts.append(_table(("ID", "Kind", "Start KP", "End KP", "Length (km)",
                         "State", "Conclusion", "Confidence", "Tool",
                         "Skip handling", "Reasons", "Notes", *custom_columns),
                        section_rows, raw=True))

    # -- events ---------------------------------------------------------------
    parts.append("<h2>Events</h2>")
    event_rows = []
    for event in events:
        event_rows.append((
            str(int(event.get("seq") or 0)),
            event_label_map.get(str(event.get("event_id") or ""))
            or ev.event_label(event.get("event_type") or "", method),
            _kp(event.get("kp")),
            _num(event.get("lat"), 7), _num(event.get("lon"), 7),
            _num(event.get("depth_m"), 1),
            event.get("source") or "", event.get("status") or "",
            "yes" if int(event.get("locked") or 0) else "",
            event.get("notes") or "",
        ))
    parts.append(_table(("Seq", "Event", "KP", "Lat", "Lon", "Depth (m)",
                         "Source", "Status", "Locked", "Notes"), event_rows))

    # -- ground model -----------------------------------------------------------
    if ground_units:
        from . import ground_model

        parts.append("<h2>Ground model</h2>")
        by_code = ground_model.class_lookup(ground_classes or [])
        try:
            meta = json.loads(plan.get("params_json") or "{}").get("ground_model") or {}
        except (TypeError, ValueError, AttributeError):
            meta = {}
        provenance = []
        if meta.get("source_ref"):
            provenance.append(f"Source: {_esc(meta['source_ref'])}")
        if meta.get("source_rpl"):
            provenance.append("KPs re-referenced from "
                              f"{_esc(meta['source_rpl'])} "
                              f"({_esc(meta.get('method') or '')})")
        target_runs = [(a, b, d) for a, b, d in target_depth.target_runs(
            target_depth.plan_default(plan), target_depth.plan_ranges(plan),
            scope_start, scope_end) if d]
        summary_rows = []
        for entry in ground_model.summarise_by_class(
                ground_units, depth_m=None, start_kp=scope_start, end_kp=scope_end):
            code = entry["soil_class"]
            summary_rows.append((code or "(no unit)",
                                 ground_model.label_for(code, by_code) if code else "",
                                 f"{entry['length_km']:.3f}"))
        parts.append(f"<p>{len(list(ground_units))} unit(s)"
                     + ("; " + "; ".join(provenance) if provenance else "")
                     + ".</p>")
        parts.append("<h3>Seabed class over the scope</h3>")
        parts.append(_table(("Class", "Label", "Length (km)"), summary_rows))
        if target_runs:
            # Each target run probes the ground model at its own depth; the
            # class lengths are summed across runs.
            lengths: Dict[str, float] = {}
            for run_lo, run_hi, run_depth in target_runs:
                for entry in ground_model.summarise_by_class(
                        ground_units, depth_m=run_depth, start_kp=run_lo,
                        end_kp=run_hi):
                    code = entry["soil_class"] or ""
                    lengths[code] = lengths.get(code, 0.0) + entry["length_km"]
            target_rows = [
                (code or "(no unit)",
                 ground_model.label_for(code, by_code) if code else "",
                 f"{km:.3f}")
                for code, km in sorted(lengths.items(),
                                       key=lambda item: -item[1])]
            depths = sorted({d for _a, _b, d in target_runs})
            depth_text = (f"{depths[0]:.2f} m" if len(depths) == 1 else
                          ", ".join(f"{d:g}" for d in depths) + " m by KP range")
            parts.append(f"<h3>Class at the target burial depth "
                         f"({depth_text} below seabed)</h3>")
            parts.append(_table(("Class", "Label", "Length (km)"), target_rows))
        unit_rows = []
        for unit in ground_model.sort_units(ground_units):
            base = unit.get("base_m")
            base_end = unit.get("base_end_m")
            top_end = unit.get("top_end_m")
            top_text = _num(unit.get("top_m"), 2) + (
                f" → {_num(top_end, 2)}" if top_end is not None else "")
            base_text = ("open" if base is None else _num(base, 2)) + (
                f" → {_num(base_end, 2)}" if base_end is not None else "")
            unit_rows.append((
                _kp(unit.get("start_kp")), _kp(unit.get("end_kp")),
                top_text, base_text,
                unit.get("soil_class") or "",
                unit.get("description") or "", unit.get("strength") or "",
                ground_model.CONFIDENCE_LABELS.get(unit.get("confidence") or "", ""),
                unit.get("source_ref") or "",
                (f"{_kp(unit.get('src_start_kp'))}–{_kp(unit.get('src_end_kp'))} "
                 f"{unit.get('src_rpl') or ''}").strip()
                if unit.get("src_start_kp") is not None else "",
                unit.get("rereference_flags") or "",
            ))
        parts.append(_table(("Start KP", "End KP", "Top (m)", "Base (m)", "Class",
                             "Description", "Strength", "Confidence", "Source",
                             "Delivered KPs", "Re-ref flags"), unit_rows))

    # -- BAS register -------------------------------------------------------------
    if bas_rows:
        from . import bas_model

        parts.append("<h2>Burial Assessment Study register</h2>")
        columns = bas_model.normalise_columns(bas_columns or [])
        try:
            bas_meta = json.loads(plan.get("params_json") or "{}").get("bas") or {}
        except (TypeError, ValueError, AttributeError):
            bas_meta = {}
        provenance = []
        if bas_meta.get("source_ref"):
            provenance.append(f"Source: {_esc(bas_meta['source_ref'])}")
        if bas_meta.get("source_rpl"):
            provenance.append("KPs re-referenced from "
                              f"{_esc(bas_meta['source_rpl'])} "
                              f"({_esc(bas_meta.get('method') or '')})")
        decoded = bas_model.sort_rows(bas_rows)
        gaps = bas_model.coverage_gaps(decoded, scope_start, scope_end)
        missing = sum(b - a for a, b in gaps)
        parts.append(f"<p>{len(decoded)} row(s)"
                     + ("; " + "; ".join(provenance) if provenance else "")
                     + (f"; {missing:.3f} km of the scope has no row" if missing > 1e-6 else "")
                     + ".</p>")
        bas_table = []
        for row in decoded:
            bas_table.append(
                [_kp(row.get("start_kp")), _kp(row.get("end_kp"))]
                + [bas_model.format_value(row["values"].get(c["key"], ""), c)
                   for c in columns]
                + [(f"{_kp(row.get('src_start_kp'))}–{_kp(row.get('src_end_kp'))} "
                    f"{row.get('src_rpl') or ''}").strip()
                   if row.get("src_start_kp") is not None else "",
                   row.get("rereference_flags") or "", row.get("notes") or ""])
        parts.append(_table(["Start KP", "End KP"] + [c["label"] for c in columns]
                            + ["Delivered KPs", "Re-ref flags", "Notes"], bas_table))

    # -- risk profile ---------------------------------------------------------
    if hazards:
        parts.append("<h2>Risk profile</h2>")
        scale = RiskScale.from_plan(plan)
        counts = risk.summarise_hazards(hazards, scale)
        summary_bits = [
            f"{counts[level]} {_esc(scale.label(level))}"
            for level in reversed(scale.levels)
            if counts.get(level)]
        if counts.get(""):
            summary_bits.append(f"{counts['']} unassigned")
        parts.append(f"<p>{len(list(hazards))} hazard(s)"
                     + (": " + ", ".join(summary_bits) if summary_bits else "")
                     + ".</p>")
        check_names = {str(c.get("check_id") or ""): (c.get("name") or "")
                       for c in (risk_checks or [])}
        hazard_rows = []
        for hazard in hazards:
            hazard_rows.append((
                _esc(scale.caption(hazard.get("risk"))),
                _esc(schema.HAZARD_STATUS_LABELS.get(
                    hazard.get("status") or "", "")),
                _kp(hazard.get("kp")),
                _kp(hazard.get("end_kp")),
                _num(risk.measured_offset(hazard), 1),
                risk.interaction(hazard),
                _num(hazard.get("crossing_angle_deg"), 1),
                _esc(hazard.get("label")),
                _esc(check_names.get(str(hazard.get("check_id") or ""),
                                     "manual")),
                _esc(hazard.get("notes")),
            ))
        parts.append(_table(("Risk", "Status", "KP", "End KP",
                             "Offset (m, +stbd/−port)", "Interaction",
                             "Angle (°)", "Feature", "Check", "Notes"),
                            hazard_rows, raw=True))

    # -- exclusion stack ------------------------------------------------------
    parts.append("<h2>Exclusion stack</h2>")
    rule_rows = []
    for rule in rules:
        rule_rows.append((
            str(int(rule.get("seq") or 0) + 1),
            rule.get("name") or "",
            schema.CRITERION_LABELS.get(rule.get("criterion_class") or "", ""),
            _KIND_LABELS.get(rule.get("kind") or "", rule.get("kind") or ""),
            rule_condition_text(rule),
            rule.get("source_ref") or "",
            "enabled" if int(rule.get("enabled") or 0) else "disabled",
            rule.get("notes") or "",
        ))
    parts.append(_table(("#", "Criterion", "Class", "Kind", "Condition",
                         "Source reference", "State", "Notes"), rule_rows))

    # -- input register -------------------------------------------------------
    if inputs:
        parts.append("<h2>Input data register</h2>")
        input_rows = []
        for row in inputs:
            input_rows.append((
                schema.INPUT_ROLE_LABELS.get(row.get("role") or "",
                                             row.get("role") or ""),
                row.get("layer_name") or "",
                row.get("originator") or "", row.get("revision") or "",
                row.get("status") or "", row.get("received_utc") or "",
                row.get("quality") or "", row.get("notes") or "",
            ))
        parts.append(_table(("Role", "Layer", "Originator", "Revision",
                             "Status", "Received", "Quality", "Notes"),
                            input_rows))

    # -- provenance -----------------------------------------------------------
    if generation:
        parts.append("<h2>Generation provenance</h2>")
        try:
            params = json.loads(generation.get("params_json") or "{}")
        except (ValueError, TypeError):
            params = {}
        try:
            fingerprints = json.loads(
                generation.get("inputs_fingerprint_json") or "{}")
        except (ValueError, TypeError):
            fingerprints = {}
        parts.append("<p class='meta'>" + "<br>".join([
            f"<b>Generation:</b> {_esc(str(generation.get('generation_id') or '')[:8])}",
            f"<b>Run (UTC):</b> {_esc(generation.get('run_utc'))}",
            "<b>Parameters:</b> " + _esc(", ".join(
                f"{k}={v}" for k, v in sorted(params.items()))),
            f"<b>Input fingerprints recorded:</b> {len(fingerprints)}",
        ]) + "</p>")

    # -- change log -----------------------------------------------------------
    entries = list(change_log or [])
    if entries:
        parts.append("<h2>Change log</h2>")
        log_rows = [(str(e.get("seq") or 0), e.get("utc") or "",
                     e.get("user") or "", e.get("action") or "",
                     str(e.get("target_id") or "")[:12], e.get("reason") or "")
                    for e in reversed(entries)]
        parts.append(_table(("Seq", "When (UTC)", "User", "Action", "Target",
                             "Reason"), log_rows))

    parts.append(f"<div class='footer'>Generated by Subsea Cable Tools — "
                 f"Burial Planner on {_esc(now)}. Plan id "
                 f"{_esc(str(plan.get('plan_id') or '')[:8])}.</div>")
    parts.append("</body></html>")
    return "".join(parts)
