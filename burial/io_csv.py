# -*- coding: utf-8 -*-
"""CSV export/import for the Burial Planner (pure python).

Exports carry a metadata header block (``# key: value`` lines) so an events
file is never a bare KP list: plan, RPL, method, direction, scope and
generation id travel with every export. KPs are formatted to 3 decimal
places (1 m); lat/lon to 7 places.

Imports accepted (spec §10, Review & Export tab):
- round-trip events CSV (this module's own export format);
- KP-range list ``start_kp,end_kp[,note]`` -> start/end event pairs;
- events list ``kp,event_type[,note]``.
Rows are returned as plain event dicts; the caller validates the invariants
(``events.validate_events``) and logs the import as one change.
"""

from __future__ import annotations

import csv
import io
from typing import Dict, List, Optional, Sequence, Tuple

from . import events as ev
from . import schema, section_notes
from . import target_depth
from . import tools as tools_mod

EVENT_COLUMNS = ["seq", "event_type", "label", "kp", "lat", "lon", "depth_m",
                 "source", "status", "locked", "notes"]
# Every Plan Builder Sections column is exported, hidden or not — rKP
# (route length − KP) and the RPL boundary positions need the route, and
# are blank without one. ``reasons`` is the raw reason_json;
# ``reasons_text`` is the readable Builder/report rendering.
SECTION_COLUMNS = ["section_ref", "kind", "start_kp", "end_kp",
                   "start_rkp", "end_rkp",
                   "start_lat", "start_lon", "end_lat", "end_lon",
                   "length_km", "state", "conclusion", "confidence", "tool",
                   "tool_config", "skip_handling", "target_burial_m",
                   "reasons", "reasons_text", "notes"]
INPUT_COLUMNS = ["role", "layer_name", "layer_source", "originator", "revision",
                 "status", "received_utc", "quality", "notes"]
HAZARD_COLUMNS = ["risk", "status", "kp", "end_kp", "offset_m", "crossing",
                  "crossing_angle_deg", "feature", "check", "lat", "lon",
                  "source", "notes", "risk_score", "auto_risk", "risk_source", "interaction"]


def _fmt(value, places: int) -> str:
    try:
        return f"{float(value):.{places}f}"
    except (TypeError, ValueError):
        return ""


def metadata_lines(plan: Dict, generation_id: str = "") -> List[str]:
    return [
        f"# plan: {plan.get('name') or ''}",
        f"# plan_id: {plan.get('plan_id') or ''}",
        f"# rpl: {plan.get('rpl_name') or ''}",
        f"# rpl_revision: {plan.get('rpl_revision') or ''}",
        f"# rpl_id: {plan.get('rpl_id') or ''}",
        f"# method: {schema.normalise_method(plan.get('method') or '')}",
        f"# direction: {'A-B' if int(plan.get('direction') or 1) >= 0 else 'B-A'}",
        f"# scope_kp: {schema.format_kp(plan.get('scope_start_kp'))}-"
        f"{schema.format_kp(plan.get('scope_end_kp'))}",
        f"# generation_id: {generation_id or ''}",
        f"# exported_utc: {schema.utc_now_iso()}",
    ]


def events_csv(plan: Dict, events: Sequence[Dict], generation_id: str = "",
               sections: Sequence[Dict] = (), tools: Sequence[Dict] = ()) -> str:
    """Events CSV; ``label`` follows each event's section tool (PLDN/PLUP for
    ploughs, Start/End PLB for trenchers and MFEs) when ``sections`` are given."""
    method = tools_mod.plan_label_method(plan, tools)
    labels = ev.event_labels(list(events), list(sections), method)
    buf = io.StringIO()
    for line in metadata_lines(plan, generation_id):
        buf.write(line + "\r\n")
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerow(EVENT_COLUMNS)
    for event in events:
        writer.writerow([
            int(event.get("seq") or 0),
            event.get("event_type") or "",
            labels.get(str(event.get("event_id") or ""))
            or ev.event_label(event.get("event_type") or "", method),
            schema.format_kp(event.get("kp")),
            _fmt(event.get("lat"), 7),
            _fmt(event.get("lon"), 7),
            _fmt(event.get("depth_m"), 1),
            event.get("source") or "",
            event.get("status") or "",
            int(event.get("locked") or 0),
            ev.export_note(event.get("notes") or ""),
        ])
    return buf.getvalue()


def _route_length_km(route) -> Optional[float]:
    """The route end KP (reverse KP = end KP − KP); None without a route."""
    if route is None:
        return None
    try:
        total = float(getattr(route, "end_kp_km", route.total_length_km))
    except (AttributeError, TypeError, ValueError):
        return None
    return total if total > 0 else None


def _rkp_text(kp, total_km: Optional[float]) -> str:
    """Reverse KP (route end KP − KP), KP Mouse convention."""
    if total_km is None or kp is None:
        return ""
    try:
        return schema.format_kp(total_km - float(kp))
    except (TypeError, ValueError):
        return ""


def _position_text(route, kp) -> Tuple[str, str]:
    """``(lat, lon)`` on the RPL at ``kp`` (7 dp, as the Builder shows)."""
    if route is None or kp is None:
        return "", ""
    try:
        point = route.point_at_kp(float(kp), clamp=True)
    except (TypeError, ValueError, AttributeError):
        return "", ""
    if point is None:
        return "", ""
    try:
        return f"{point.y():.7f}", f"{point.x():.7f}"
    except (AttributeError, TypeError, ValueError):
        return "", ""


def _section_config_text(section: Dict, plan: Dict,
                         tools: Sequence[Dict]) -> str:
    """The effective configuration label alone (blank when none applies)."""
    if (section.get("kind") or "") != schema.SECTION_BURIAL:
        return ""
    tool_id = str(section.get("tool_id") or "")
    config_id = str(section.get("tool_config_id") or "")
    default_tool, default_config = tools_mod.plan_default_tool(plan)
    if not tool_id:
        tool_id = default_tool
        config_id = config_id or default_config
    if not tool_id or not config_id:
        return ""
    tool = tools_mod.tool_by_id(tools, tool_id)
    if tool is None:
        return ""
    return (tools_mod.config_label(tools_mod.config_by_id(tool, config_id))
            or "(unknown configuration)")


def sections_csv(plan: Dict, sections: Sequence[Dict], generation_id: str = "",
                 tools: Sequence[Dict] = (), route=None) -> str:
    """Sections CSV with every Plan Builder column (see SECTION_COLUMNS).

    ``route`` is the plan's RouteFrame (or None): it supplies the reverse
    KP and start/end positions exactly as the Builder computes them.
    """
    buf = io.StringIO()
    for line in metadata_lines(plan, generation_id):
        buf.write(line + "\r\n")
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerow(SECTION_COLUMNS + section_notes.note_columns(plan))
    writer.writerows(values for _, values in section_export_rows(plan, sections, tools, route))
    return buf.getvalue()


def section_export_rows(plan, sections, tools, route):
    """Section id and ordered Builder values shared by the CSV and spatial exports."""
    from . import report as report_mod

    total_km = _route_length_km(route)
    custom_columns = section_notes.note_columns(plan)
    refs = schema.section_refs(sections, int(plan.get("direction") or 1),
                               tools_mod.plan_label_method(plan, tools))
    target_default = target_depth.plan_default(plan)
    target_ranges = target_depth.plan_ranges(plan)
    for section in schema.ordered_sections(sections, plan.get("direction") or 1):
        custom = section_notes.values(section)
        start_kp = section.get("start_kp")
        end_kp = section.get("end_kp")
        start_lat, start_lon = _position_text(route, start_kp)
        end_lat, end_lon = _position_text(route, end_kp)
        yield section.get("section_id"), [
            refs.get(str(section.get("section_id") or ""), ""),
            section.get("kind") or "",
            schema.format_kp(start_kp),
            schema.format_kp(end_kp),
            _rkp_text(start_kp, total_km),
            _rkp_text(end_kp, total_km),
            start_lat, start_lon, end_lat, end_lon,
            schema.format_kp(section.get("length_km")),
            section.get("state") or "",
            schema.CONCLUSION_LABELS.get(section.get("conclusion") or "",
                                         section.get("conclusion") or ""),
            section.get("confidence") or "",
            tools_mod.section_tool_display(section, plan, tools),
            _section_config_text(section, plan, tools),
            (schema.SKIP_HANDLING_LABELS.get(section.get("skip_handling") or "", "")
             if section.get("kind") == schema.SECTION_SKIP else ""),
            (target_depth.format_span(target_depth.depth_span(
                target_default, target_ranges, start_kp, end_kp), separator=" to ")
             if section.get("kind") == schema.SECTION_BURIAL else ""),
            section.get("reason_json") or "",
            report_mod.section_reason_text(section),
            ev.export_note(section.get("notes") or ""),
        ] + [section_notes.cell_text(custom.get(name)) for name in custom_columns]


def hazards_csv(plan: Dict, hazards: Sequence[Dict],
                risk_checks: Sequence[Dict] = ()) -> str:
    from . import risk
    from .risk_scale import RiskScale

    scale = RiskScale.from_plan(plan)
    check_names = {str(c.get("check_id") or ""): (c.get("name") or "")
                   for c in risk_checks}
    buf = io.StringIO()
    for line in metadata_lines(plan):
        buf.write(line + "\r\n")
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerow(HAZARD_COLUMNS)
    for hazard in hazards:
        writer.writerow([
            scale.label(hazard.get("risk")),
            schema.HAZARD_STATUS_LABELS.get(hazard.get("status") or "", ""),
            schema.format_kp(hazard.get("kp")),
            schema.format_kp(hazard.get("end_kp")),
            _fmt(risk.measured_offset(hazard), 1),
            int(hazard.get("crossing") or 0),
            _fmt(hazard.get("crossing_angle_deg"), 1),
            hazard.get("label") or "",
            check_names.get(str(hazard.get("check_id") or ""), "manual"),
            _fmt(hazard.get("lat"), 7),
            _fmt(hazard.get("lon"), 7),
            hazard.get("source") or "",
            hazard.get("notes") or "",
            scale.scores.get(hazard.get("risk")),
            scale.label(hazard.get("auto_risk")),
            hazard.get("risk_source") or "",
            risk.interaction(hazard),
        ])
    return buf.getvalue()


def inputs_csv(plan: Dict, inputs: Sequence[Dict]) -> str:
    buf = io.StringIO()
    for line in metadata_lines(plan):
        buf.write(line + "\r\n")
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerow(INPUT_COLUMNS)
    for row in inputs:
        writer.writerow([row.get(col) if row.get(col) is not None else ""
                         for col in INPUT_COLUMNS])
    return buf.getvalue()


# ---------------------------------------------------------------------------
# Import
# ---------------------------------------------------------------------------


class ImportError_(ValueError):
    """Raised when an import file cannot be understood."""


def _data_rows(text: str) -> List[List[str]]:
    rows: List[List[str]] = []
    for row in csv.reader(io.StringIO(text)):
        if not row or (row[0] or "").lstrip().startswith("#"):
            continue
        if all(not cell.strip() for cell in row):
            continue
        rows.append([cell.strip() for cell in row])
    return rows


def _float(cell: str) -> Optional[float]:
    try:
        return float(cell)
    except (TypeError, ValueError):
        return None


def _event(kp: float, event_type: str, source: str, note: str = "",
           status: str = schema.EVENT_STATUS_CANDIDATE, locked: int = 0) -> Dict:
    return {
        "event_id": schema.new_id(),
        "plan_id": "",
        "generation_id": "",
        "seq": 0,
        "event_type": event_type,
        "kp": kp,
        "end_kp": None,
        "lat": None,
        "lon": None,
        "depth_m": None,
        "source": source,
        "status": status,
        "locked": int(locked or 0),
        "notes": note or "",
    }


_TYPE_ALIASES = {
    "burial_start": schema.EVENT_BURIAL_START,
    "burial_end": schema.EVENT_BURIAL_END,
    "pldn": schema.EVENT_BURIAL_START,
    "plup": schema.EVENT_BURIAL_END,
    "jet_start": schema.EVENT_BURIAL_START,
    "jet_stop": schema.EVENT_BURIAL_END,
    "jet_end": schema.EVENT_BURIAL_END,
    "trench_start": schema.EVENT_BURIAL_START,
    "trench_end": schema.EVENT_BURIAL_END,
    "trench_stop": schema.EVENT_BURIAL_END,
    "start": schema.EVENT_BURIAL_START,
    "end": schema.EVENT_BURIAL_END,
    # Post-lay burial / inspection vocabulary (multi-tool plans).
    "start plb": schema.EVENT_BURIAL_START,
    "end plb": schema.EVENT_BURIAL_END,
    "start_plb": schema.EVENT_BURIAL_START,
    "end_plb": schema.EVENT_BURIAL_END,
    "plb start": schema.EVENT_BURIAL_START,
    "plb end": schema.EVENT_BURIAL_END,
    "start inspection": schema.EVENT_BURIAL_START,
    "end inspection": schema.EVENT_BURIAL_END,
}


def normalise_event_type(text: str) -> Optional[str]:
    return _TYPE_ALIASES.get(" ".join((text or "").strip().lower().split()))


def parse_events_csv(text: str, client_proposal: bool = False) -> List[Dict]:
    """Round-trip events CSV (this module's export format) -> event dicts."""
    rows = _data_rows(text)
    if not rows:
        raise ImportError_("The file contains no data rows.")
    header = [cell.lower() for cell in rows[0]]
    if "kp" not in header or "event_type" not in header:
        raise ImportError_("Expected an events CSV with 'event_type' and 'kp' columns.")
    idx = {name: header.index(name) for name in header}
    source = schema.EVENT_SOURCE_CLIENT if client_proposal else schema.EVENT_SOURCE_IMPORT
    out: List[Dict] = []
    for row in rows[1:]:
        def cell(name: str, row: List[str] = row) -> str:
            i = idx.get(name)
            return row[i] if i is not None and i < len(row) else ""
        event_type = normalise_event_type(cell("event_type")) \
            or normalise_event_type(cell("label"))
        kp = _float(cell("kp"))
        if event_type is None or kp is None:
            raise ImportError_(
                f"Row {len(out) + 2}: unrecognised event type or KP "
                f"({cell('event_type')!r}, {cell('kp')!r}).")
        event = _event(kp, event_type, source, cell("notes"))
        if (cell("status") or "").lower() == schema.EVENT_STATUS_CONFIRMED:
            event["status"] = schema.EVENT_STATUS_CONFIRMED
        if cell("locked") in ("1", "true", "yes"):
            event["locked"] = 1
        out.append(event)
    return out


def parse_kp_ranges_csv(text: str, client_proposal: bool = False) -> List[Dict]:
    """``start_kp,end_kp[,note]`` rows -> BURIAL_START/END event pairs."""
    rows = _data_rows(text)
    if rows and _float(rows[0][0]) is None:
        rows = rows[1:]  # header row
    source = schema.EVENT_SOURCE_CLIENT if client_proposal else schema.EVENT_SOURCE_IMPORT
    out: List[Dict] = []
    for n, row in enumerate(rows, start=1):
        start = _float(row[0]) if len(row) > 0 else None
        end = _float(row[1]) if len(row) > 1 else None
        note = row[2] if len(row) > 2 else ""
        if start is None or end is None:
            raise ImportError_(f"Row {n}: expected numeric start_kp and end_kp.")
        lo, hi = min(start, end), max(start, end)
        out.append(_event(lo, schema.EVENT_BURIAL_START, source, note))
        out.append(_event(hi, schema.EVENT_BURIAL_END, source, note))
    if not out:
        raise ImportError_("The file contains no KP ranges.")
    return out


def parse_events_list_csv(text: str, client_proposal: bool = False) -> List[Dict]:
    """``kp,event_type[,note]`` rows -> event dicts."""
    rows = _data_rows(text)
    if rows and _float(rows[0][0]) is None:
        rows = rows[1:]
    source = schema.EVENT_SOURCE_CLIENT if client_proposal else schema.EVENT_SOURCE_IMPORT
    out: List[Dict] = []
    for n, row in enumerate(rows, start=1):
        kp = _float(row[0]) if len(row) > 0 else None
        event_type = normalise_event_type(row[1]) if len(row) > 1 else None
        note = row[2] if len(row) > 2 else ""
        if kp is None or event_type is None:
            raise ImportError_(f"Row {n}: expected numeric KP and an event type "
                               "(PLDN/PLUP, Start PLB/End PLB, JET_START/JET_STOP, "
                               "TRENCH_START/TRENCH_END, START/END).")
        out.append(_event(kp, event_type, source, note))
    if not out:
        raise ImportError_("The file contains no events.")
    return out


def detect_and_parse(text: str, client_proposal: bool = False
                     ) -> Tuple[str, List[Dict]]:
    """Best-effort format detection: returns (format_name, events)."""
    rows = _data_rows(text)
    if not rows:
        raise ImportError_("The file contains no data rows.")
    header = [cell.lower() for cell in rows[0]]
    if "event_type" in header and "kp" in header:
        return "events_csv", parse_events_csv(text, client_proposal)
    first = rows[0] if _float(rows[0][0]) is not None else (rows[1] if len(rows) > 1 else [])
    if len(first) > 1 and _float(first[0]) is not None and _float(first[1]) is not None:
        return "kp_ranges", parse_kp_ranges_csv(text, client_proposal)
    return "events_list", parse_events_list_csv(text, client_proposal)
