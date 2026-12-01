"""Read-only RPL positions and fitted assembly bodies for the profile event lane."""
from __future__ import annotations

from dataclasses import dataclass
from bisect import bisect_right
import math
from typing import Optional

from qgis.core import QgsCoordinateReferenceSystem, QgsPointXY, QgsProject

from ..kp_range_utils import make_distance_area
from ..plugin_log import log_exception
from ..span_analysis.events import (
    COLOURS, GROUP_ALTER, GROUP_BODIES, GROUP_CROSSINGS, GROUP_OTHER, SRC_RPL, TYPE_LABELS,
    ProfileEvent, classify_event, rpl_point_event,
)
from ..workbench.assembly_model import EventClassifier, assembly_from_rows
from ..workbench.fit import FitAnchor, fit_assembly
from ..workbench.registry_access import load_model
from .rpl_plan_import import OFFSET_TOL_M
from .rpl_reference import leg_stations, measured_landing, rpl_event_rows


@dataclass
class LaneRow:
    key: str
    source: str
    position: str
    label: str
    group: str
    classification: str
    basis: str
    stated_kp: Optional[float]
    remarks: str
    event: Optional[ProfileEvent]
    offset_m: Optional[float] = None

    def shown(self, overrides, groups, fit_id):
        if self.event is None:
            return False
        if self.key in overrides:
            return overrides[self.key] is True
        if self.offset_m is not None and abs(self.offset_m) > OFFSET_TOL_M:
            return False
        if fit_id and self.source == "RPL" and self.group in ("repeater", GROUP_BODIES):
            return False
        return self.group in groups


def _classifier(store):
    try:
        return EventClassifier(store.list_event_rules()), "Workbench rule"
    except Exception:
        log_exception("Burial Planner: using default RPL event rules")
        return EventClassifier.with_defaults(), "Built-in rule"


def read_rpl_lane_events(model):
    rows, _label = rpl_event_rows(model, "", events_only=True, include_remarks=True)
    classifier, rule_basis = _classifier(model.workbench_store)
    entries = []
    for row in rows:
        text = row.event or row.remarks
        result = classifier.classify(text)
        classification = classify_event(text, lambda _text, match=result: match)
        group, kind, _ = classification
        origin = rule_basis if result.matched else ("Common name" if kind != "other" else "Unclassified")
        category = "repeater" if kind == "repeater" else group
        if category not in ("repeater", GROUP_BODIES, GROUP_ALTER, GROUP_CROSSINGS):
            category = GROUP_OTHER
        event = None
        if row.kp is not None and math.isfinite(row.kp):
            if row.event:
                event = rpl_point_event(row.event, row.kp, row.stated_kp, row.pos_no,
                                        row.remarks, classifier.classify, row.display_key, classification=classification)
                if kind == "repeater":
                    event.priority = 5
            else:
                event = ProfileEvent(row.kp, None, SRC_RPL, GROUP_OTHER, row.remarks,
                                     f"RPL position {row.name} · KP {row.kp:.3f}\nRemarks: {row.remarks}",
                                     COLOURS[GROUP_OTHER], key=row.display_key)
            if row.offset_m is not None and abs(row.offset_m) > OFFSET_TOL_M:
                event.detail += f"\nOffset from plan route {abs(row.offset_m):.1f} m"
        classification = TYPE_LABELS.get(kind, kind)
        if result.is_assembly and result.is_geographic and result.geo_type:
            classification += " / " + TYPE_LABELS.get(result.geo_type, result.geo_type)
        if not row.event:
            origin = "Remarks only"
            classification = f"Possible {classification.lower()}" if group == GROUP_BODIES else "Remark only"
        entries.append(LaneRow(row.display_key, "RPL", row.name, row.event, category if row.event else "remarks",
                               classification, origin, row.stated_kp, row.remarks, event, row.offset_m))
    return entries


def read_fit_bodies(model, fit_id):
    store, rpl_id = model.workbench_store, model.resolved_rpl_id
    fit = next((f for f in store.list_fits(rpl_id=rpl_id) if f.get("fit_id") == fit_id), None)
    if not fit:
        raise ValueError("The selected assembly fit is unavailable for this RPL revision.")
    header, items = store.get_assembly(fit.get("assembly_id") or "")
    if not header:
        raise ValueError("The fitted assembly is unavailable.")
    assembly = assembly_from_rows(header, items)
    anchor = FitAnchor(float(fit.get("anchor_kp_km") or 0), float(fit.get("anchor_cable_dist_m") or 0),
                       -1 if int(fit.get("direction") or 1) < 0 else 1)
    da = make_distance_area(QgsCoordinateReferenceSystem("EPSG:4326"), QgsProject.instance().transformContext())
    document = load_model(store, rpl_id)
    result = fit_assembly(assembly, document, anchor, da=da)
    printed = [p.dist_cum_km for p in document.points]
    stations = leg_stations(model.route, len(printed))
    if (any(kp is None or not math.isfinite(kp) for kp in printed)
            or any(a >= b for a, b in zip(printed, printed[1:]))):
        stations = []
    classifier, _basis = _classifier(store)
    rows = []
    for body in result.bodies:
        item = body.item
        label = item.name or "Cable body"
        # The assembly item establishes that it is a body. Text can identify its subtype.
        group, kind, _ = classify_event(label, classifier.classify)
        if group != GROUP_BODIES:
            group, kind, _ = classify_event(item.remarks or "", classifier.classify)
        kind = kind if group == GROUP_BODIES else "body"
        key = f"fit:{fit_id}:{item.item_id}"
        event = None
        offset = None
        if body.on_route and body.lon is not None and body.lat is not None:
            station = None
            if stations and printed[0] <= body.kp_km <= printed[-1]:
                leg = min(bisect_right(printed, body.kp_km) - 1, len(printed) - 2)
                fraction = (body.kp_km - printed[leg]) / (printed[leg + 1] - printed[leg])
                station = stations[leg] + fraction * (stations[leg + 1] - stations[leg])
            kp, offset = measured_landing(model.route, QgsPointXY(body.lon, body.lat), station, da)
            if kp is not None and math.isfinite(kp):
                detail = (f"Fitted body · {assembly.name}\n{label} · plan KP {kp:.3f}\n"
                          f"Fit KP {body.kp_km:.3f} · assembly cable distance {body.cable_dist_m:g} m")
                if abs(offset) > OFFSET_TOL_M:
                    detail += f"\nOffset from plan route {abs(offset):.1f} m"
                event = ProfileEvent(kp, None, SRC_RPL, GROUP_BODIES, f"{label} (fit)", detail,
                                     COLOURS[GROUP_BODIES], 5 if kind == "repeater" else 10, kind, key=key)
        rows.append(LaneRow(key, "Assembly fit", assembly.name, label, "repeater" if kind == "repeater" else GROUP_BODIES,
                            TYPE_LABELS.get(kind, "Cable body"), "Fitted assembly item", body.kp_km, item.remarks, event, offset))
    return rows, " ".join(result.warnings)
