# -*- coding: utf-8 -*-
"""PlanModel — the in-memory burial plan while the dock is open.

Single source of truth for the open plan (spec §13): views subscribe to its
signals; every mutating action validates the invariants, writes the store
transactionally (Planner-style error surfacing on failure), appends exactly
one change-log row with before/after JSON, rebuilds the derived sections and
refreshes the map layers in place.

Signals:
    planChanged      plan header (name/scope/direction/status/…)
    inputsChanged    registered inputs
    rulesChanged     exclusion stack
    eventsChanged    events (and therefore sections)
    sectionsChanged  sections only (conclusions, splits, …)
    analysisChanged  latest Exclusions recompute / Risk scan record
    logChanged       change log appended
    storeError(str)  a store write failed; state kept in memory
"""

from __future__ import annotations

from ..geopackage_health import is_corruption

import dataclasses
import json
import logging
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from qgis.core import QgsProject
from qgis.PyQt.QtCore import QObject, QTimer, pyqtSignal

from ..plugin_log import log_exception
from ..workbench.depth_service import DepthService, DepthSourceConfig
from ..workbench import rules_engine as eng
from ..workbench.rules_engine import Interval
from . import (analysis_state, change_log, events as ev, generation,
               io_csv, map_layers, path_data, path_layers, risk, schema, section_notes,
               target_depth, tools)
from .analysis_task import build_route_frame
from .profile_data import PlanProfile
from .risk_scale import DEFAULT_SCALE, RiskScale
from .store import BurialStore


_BUILDER_UNDO_ACTIONS = {
    change_log.ACTION_ADD_EVENT,
    change_log.ACTION_MOVE_EVENT,
    change_log.ACTION_EDIT_EVENT,
    change_log.ACTION_DELETE_EVENT,
    change_log.ACTION_CONFIRM_EVENT,
    change_log.ACTION_LOCK_EVENT,
    change_log.ACTION_SPLIT_SECTION,
    change_log.ACTION_INSERT_SECTION,
    change_log.ACTION_MERGE_SECTIONS,
    change_log.ACTION_DELETE_SECTION,
    change_log.ACTION_DISMISS_INSUFFICIENT,
    change_log.ACTION_RESOLVE_INSUFFICIENT,
    change_log.ACTION_SET_CONCLUSION,
    change_log.ACTION_EDIT_SECTION,
    change_log.ACTION_IMPORT,
}


def _route_vertices(route) -> List:
    """Every vertex of a RouteFrame (for vertex-by-vertex KP maps)."""
    from ..kp_geo_utils import iter_line_parts
    from qgis.core import QgsPointXY
    out = []
    for geom in route.geometries:
        for part in iter_line_parts(geom):
            out.extend(QgsPointXY(p) for p in part)
    return out


def describe_kp(plan_row: Dict, model) -> str:
    from ..kp_range_utils import describe_kp_mode
    mode, grid = model.kp_mode(plan_row)
    return describe_kp_mode(mode, grid)


class _DraftChanged(ValueError):
    """The saved inputs to an editor no longer match its working copy."""


class PlanModel(QObject):
    planChanged = pyqtSignal()
    inputsChanged = pyqtSignal()
    rulesChanged = pyqtSignal()
    eventsChanged = pyqtSignal()
    sectionsChanged = pyqtSignal()
    riskChanged = pyqtSignal()       # risk checks and/or hazards
    toolsChanged = pyqtSignal()      # project-scoped Burial Tools registry
    pathsChanged = pyqtSignal()      # result and/or its current/stale state
    laybacksChanged = pyqtSignal()   # project-scoped layback profiles
    vesselsChanged = pyqtSignal()    # project-scoped vessel registry
    groundChanged = pyqtSignal()     # ground-model units and/or classes
    basChanged = pyqtSignal()        # BAS register rows and/or columns
    analysisChanged = pyqtSignal()   # persisted latest analysis results
    cptsChanged = pyqtSignal()       # project-scoped CPT campaigns / settings
    logChanged = pyqtSignal()
    storeError = pyqtSignal(str)

    def __init__(self, store: BurialStore, workbench_store=None, parent=None):
        super().__init__(parent)
        self.store = store
        self.workbench_store = workbench_store
        self.plan: Dict = {}
        self.inputs: List[Dict] = []
        self.rules: List[Dict] = []
        self.events: List[Dict] = []
        self.sections: List[Dict] = []
        self.risk_checks: List[Dict] = []
        self.hazards: List[Dict] = []
        self.tools: List[Dict] = []  # project-scoped, survives close_plan
        self.layback_profiles: List[Dict] = []  # project-scoped
        self.vessels: List[Dict] = []           # project-scoped
        self.ground_units: List[Dict] = []
        self.ground_classes: List[Dict] = []    # project-scoped
        self.bas_rows: List[Dict] = []          # decoded (values dict)
        self.path_result: Optional[Dict] = None
        self._path_section_basis = None
        self.sectionsChanged.connect(self._path_sections_changed)
        self.context = generation.ResolutionContext()
        # Latest Exclusions recompute (persisted in bp_analysis). Display
        # only: section derivation keeps using ``context`` — the resolution
        # the plan was actually generated from — until the next Generate.
        self.analysis_row: Optional[Dict] = None
        self.analysis_context: Optional[generation.ResolutionContext] = None
        self.analysis_nodata: List[Interval] = []
        self._analysis_watched_layers = {}
        self._analysis_memory_fps = {}
        self._analysis_source_timer = QTimer(self)
        self._analysis_source_timer.setSingleShot(True)
        self._analysis_source_timer.setInterval(250)
        self._analysis_source_timer.timeout.connect(self.analysisChanged.emit)
        self._route_geom_fp = ""
        self._kp_path_fp: Optional[str] = None
        self.route = None            # RouteFrame over the plan's RPL (WGS84)
        self.route_layer = None
        self.cable_type_ranges: List[Tuple[float, float, str]] = []
        self.distance = None
        self.resolved_rpl_id = ""
        self.route_notice = ""
        self.acq_cache: Dict[str, Tuple[List[Interval], List[Interval]]] = {}
        self.route_error = ""
        self.bathy_profile: Optional[PlanProfile] = None
        # Section route-slice WKT memo (cleared when the route changes) and
        # the debounced layer-refresh machinery: rapid edits coalesce into
        # one spatial-layer rewrite instead of one per keystroke.
        self._segment_wkt_cache: Dict = {}
        self._pending_layer_parts: set = set()
        self._layer_timer = QTimer(self)
        self._layer_timer.setSingleShot(True)
        self._layer_timer.setInterval(150)
        self._layer_timer.timeout.connect(self._flush_layer_refresh)
        self._depth_config_cache: Optional[Tuple[Tuple, DepthSourceConfig]] = None
        # Bathymetry identity memo (see _depth_info) and the relinks the
        # last depth_config() resolution made (layer re-added -> new id).
        self._depth_info_cache: Optional[Tuple[Tuple, float, Dict]] = None
        # Sampler shared by consecutive _stamp_position calls (see there).
        self._stamp_service_cache: Optional[Tuple[int, float, DepthService]] = None
        self.depth_relinks: List[str] = []
        self._profile_cache_key: Optional[Tuple[str, str, str]] = None
        self.refresh_tools(emit=False)
        self.refresh_layback_profiles(emit=False)

    # -- store write wrapper (Planner pattern) -------------------------------
    def _store_write(self, action: str, func: Callable, *args, **kwargs):
        try:
            result = func(*args, **kwargs)
        except _DraftChanged as exc:
            self.storeError.emit(str(exc))
            return False, None
        except Exception as exc:
            help_text = (
                "\n\nSQLite reports corruption. This operation was not saved. "
                "Keep this file and its sidecars; do not replace it with an older copy. "
                "Use Plan file → Check / recover GeoPackages to compare saved copies "
                "and try recovery into a new file. For synced folders, close QGIS on "
                "both machines and pause sync before copying or recovery."
                if is_corruption(exc) else "")
            self.storeError.emit(
                f"Could not {action}: the Burial Planner GeoPackage could not "
                f"be written.\n{self.store.gpkg_path}\n\n{exc}{help_text}")
            return False, None
        return True, result

    def _store_transaction(self, action: str, func: Callable):
        """Run ``func`` inside one store transaction (atomic in SQL mode)."""
        def wrapped():
            with self.store.transaction():
                return func()
        return self._store_write(action, wrapped)

    # -- loading -------------------------------------------------------------
    @property
    def plan_id(self) -> str:
        return str(self.plan.get("plan_id") or "")

    @property
    def method(self) -> str:
        # Legacy ids (rov_jet) are healed by migration; normalise anyway so
        # an un-migrated row can never leak the old vocabulary into the UI.
        return schema.normalise_method(
            self.plan.get("method") or "") or schema.METHOD_PLOUGH

    @property
    def direction(self) -> int:
        return int(self.plan.get("direction") or 1)

    @property
    def label_method(self) -> str:
        """Vocabulary for sections without their own tool (plan default tool
        type, else the plan method). Burial sections with a tool use its type."""
        return tools.plan_label_method(self.plan, self.tools)

    def event_labels(self) -> Dict[str, str]:
        """``{event_id: label}`` — PLDN/PLUP, Start/End PLB… per section tool."""
        return ev.event_labels(self.events, self.sections, self.label_method)

    def section_method(self, section: Dict) -> str:
        return ev.section_method(section, self.label_method)

    def _display_settings(self) -> Dict:
        """Read-only small settings, cached by the exact saved JSON.

        Dense DXF geometry lives in the same legacy JSON. Re-decoding all of
        it for each KP/target/display getter stalls the GUI. Cache only the
        small settings; never duplicate the horizon geometry in this cache.
        Writers continue to decode the full document and preserve every key.
        """
        raw = self.plan.get("params_json") or "{}"
        if raw != getattr(self, "_display_settings_raw", None):
            try:
                settings = json.loads(raw)
            except (TypeError, ValueError):
                settings = {}
            if not isinstance(settings, dict):
                settings = {}
            settings.pop("subbottom_horizons", None)
            settings.pop("subbottom_annotations", None)
            self._display_settings_cache = settings
            self._display_settings_raw = raw
        return self._display_settings_cache

    def gen_params(self, params_json: Optional[Dict] = None) -> generation.GenParams:
        stored = params_json
        if stored is None:
            stored = self._display_settings()
        stored = stored or {}
        # ``refine_tol_m`` has never been user-editable. Treat the former
        # fixed 1 m value as the current fixed default so existing plans gain
        # the precision fix on their next recompute/generation.
        refine_tol_m = float(stored.get(
            "refine_tol_m", generation.BOUNDARY_REFINE_TOL_M))
        if abs(refine_tol_m - 1.0) < 1e-12:
            refine_tol_m = generation.BOUNDARY_REFINE_TOL_M
        return generation.GenParams(
            scope_start_kp=float(self.plan.get("scope_start_kp") or 0.0),
            scope_end_kp=float(self.plan.get("scope_end_kp") or 0.0),
            direction=self.direction,
            method=self.method,
            min_section_km=float(stored.get("min_section_km", 0.5)),
            coarse_step_m=float(stored.get("coarse_step_m", 50.0)),
            refine_tol_m=refine_tol_m,
            sliver_tol_km=float(stored.get("sliver_tol_km", 0.0)),
            cross_offset_m=float(stored.get("cross_offset_m", 0.0)),
            profile_step_m=float(stored.get("profile_step_m", 0.0)),
            dismissed_insufficient=generation.resolution_entries(
                stored.get("dismissed_insufficient")),
        )

    def load_plan(self, plan_id: str) -> bool:
        plan = self.store.get_plan(plan_id)
        if plan is None:
            return False
        # A debounced layer write may still be pending for the plan being
        # left; flush it (against the old plan/route state) rather than
        # dropping it, or that plan's map layers stay stale on disk.
        self._flush_layer_refresh()
        self._clear_analysis_watchers()
        self.plan = plan
        self.inputs = self.store.list_inputs(plan_id)
        self._depth_config_cache = None
        self._depth_info_cache = None
        self._stamp_service_cache = None
        self.rules = self.store.list_rules(plan_id)
        self.events = self.store.list_events(plan_id)
        self.sections = self.store.list_sections(plan_id)
        self.risk_checks = self.store.list_risk_checks(plan_id)
        self.hazards = self.store.list_hazards(plan_id)
        self.path_result = self.store.get_path_result(plan_id)
        self._path_section_basis = None  # Recheck the on-disk display after another editor's session.
        self.ground_units = self.store.list_ground_units(plan_id)
        self.refresh_ground_classes(emit=False)
        self._load_bas_rows()
        self.acq_cache.clear()
        self._load_profile(plan_id)
        self._load_context()
        self._load_route()
        self._sync_kp_datum()
        self._load_analysis()
        if self.acq_cache:
            status = self.analysis_status()
            if status["reasons"] or any(state != analysis_state.STATE_CURRENT
                                        for state in status["rule_state"].values()):
                self.acq_cache.clear()
        self._normalise_plan_status()
        self.planChanged.emit()
        self.inputsChanged.emit()
        self.rulesChanged.emit()
        self.eventsChanged.emit()
        self.sectionsChanged.emit()
        self.riskChanged.emit()
        self.pathsChanged.emit()
        self.groundChanged.emit()
        self.basChanged.emit()
        self.analysisChanged.emit()
        return True

    def _load_profile(self, plan_id: str) -> None:
        """Load the persisted bathymetry profile, reusing the parsed arrays
        when the stored row is unchanged (parsing a 500k-station JSON blob
        is expensive; reopening the same plan must not pay it twice)."""
        row = self.store.get_plan_profile(plan_id)
        if row is None:
            self.bathy_profile = None
            self._profile_cache_key = None
            return
        key = (plan_id, str(row.get("profile_id") or ""),
               str(row.get("sampled_utc") or ""))
        if self._profile_cache_key == key and self.bathy_profile is not None:
            return
        self.bathy_profile = PlanProfile.from_row(row)
        self._profile_cache_key = key

    def close_plan(self) -> None:
        self._flush_layer_refresh()  # keep a pending write, not drop it
        self._clear_analysis_watchers()
        self.plan = {}
        self._display_settings_raw = None
        self._display_settings_cache = {}
        self.inputs = []
        self.rules = []
        self.events = []
        self.sections = []
        self.risk_checks = []
        self.hazards = []
        self.ground_units = []
        self.bas_rows = []
        self.path_result = None
        self.context = generation.ResolutionContext()
        self._path_section_basis = None
        self.analysis_row = None
        self.analysis_context = None
        self.analysis_nodata = []
        self._route_geom_fp = ""
        self._kp_path_fp = None
        self.route = None
        self.cable_type_ranges = []
        self.route_layer = None
        self.resolved_rpl_id = ""
        self.route_notice = ""
        self.acq_cache.clear()
        self.bathy_profile = None
        self._profile_cache_key = None
        self._depth_config_cache = None
        self._depth_info_cache = None
        self._stamp_service_cache = None
        self.planChanged.emit()
        self.pathsChanged.emit()
        self.groundChanged.emit()
        self.basChanged.emit()
        self.analysisChanged.emit()

    def _load_context(self) -> None:
        self.context = generation.ResolutionContext()
        active = self.store.active_generation(self.plan_id)
        if not active:
            return
        try:
            summary = json.loads(active.get("summary_json") or "{}")
        except (ValueError, TypeError):
            summary = {}
        self.context = generation.context_from_dict(summary.get("context"))

    def _load_route(self) -> None:
        """Route geometry from the Workbench RPL, or any registered line layer."""
        self.route = None
        self.route_layer = None
        self.cable_type_ranges = []
        self.distance = None
        self.resolved_rpl_id = ""
        self.route_notice = ""
        self.route_error = ""
        self.rpl_positions = []
        self.kp_check = None
        self.newer_rpl = None
        rpl_row = None
        self._route_geom_fp = ""
        self._kp_path_fp = None
        self._segment_wkt_cache.clear()
        project = QgsProject.instance()
        lines_layer = None
        rpl_id = self.plan.get("rpl_id") or ""
        if rpl_id and self.workbench_store is not None:
            try:
                rpl, matched_snapshot = self._resolve_workbench_rpl()
                if rpl:
                    self.resolved_rpl_id = str(rpl.get("rpl_id") or "")
                    rpl_row = rpl
                    lines_layer = self.workbench_store.open_layer(
                        rpl.get("lines_layer") or "")
                    if matched_snapshot:
                        self.route_notice = (
                            "The saved RPL UUID was not present. A unique "
                            "Workbench RPL with the same name and revision "
                            "was matched; click Set route to save the relink.")
            except Exception:
                log_exception("Burial Planner: the plan's Workbench RPL could "
                              "not be opened")
                lines_layer = None
        if lines_layer is None:
            # Fallback: a project line layer captured at plan creation.
            from ..project_storage import resolve_source
            source = resolve_source(project, self.plan.get("rpl_gpkg_path") or "")
            if source:
                from qgis.core import QgsVectorLayer

                # Use the project layer, including memory/virtual providers
                # and current edits. Its URI is not necessarily an OGR file.
                candidate = map_layers.find_layer_by_source(project, source, want_raster=False)
                if candidate is None:
                    candidate = QgsVectorLayer(source, "bp_route", "ogr")
                if isinstance(candidate, QgsVectorLayer) and candidate.isValid() and candidate.geometryType() == 1:
                    lines_layer = candidate
        if lines_layer is None or not lines_layer.isValid():
            self.route_error = "The plan's route layer could not be opened."
            return
        self.route_layer = lines_layer
        try:
            if rpl_row is not None:
                # The one way an RPL becomes a route: measured WGS84
                # chainage anchored at the RPL's start KP.
                from .rereference_qgis import rpl_route
                self.route, self.distance, self.rpl_positions = rpl_route(
                    self.workbench_store, rpl_row, project, self.kp_mode(),
                    cable_type_ranges=self.cable_type_ranges)
            else:
                mode, grid = self.kp_mode()
                self.route, self.distance = build_route_frame(
                    lines_layer, project, distance_mode=mode, grid_crs=grid)
        except Exception as exc:
            self.route_error = f"Route could not be built: {exc}"
            return
        if self.rpl_positions:
            try:
                from .. import kp_datum
                self.kp_check = kp_datum.check_route_kps(self.route, self.rpl_positions)
            except Exception:
                log_exception("Burial Planner: RPL KP check skipped")
                self.kp_check = None
        if rpl_row is not None:
            self.newer_rpl = self._newer_revision(rpl_row)

    def route_messages(self) -> List[Tuple[str, str]]:
        """``[(text, level)]`` about the route's KP reference for the UI."""
        out: List[Tuple[str, str]] = []
        if self.route_notice:
            out.append((self.route_notice, "warn"))
        if self.route_baseline_changed():
            out.append(("The source geometry or KP datum has changed since this plan's route "
                        "was accepted. Choose Set route to review the saved KPs.", "warn"))
        if self.newer_rpl:
            out.append((
                f"A newer revision of this RPL is in the Workbench "
                f"({self.newer_rpl.get('rev_label') or self.newer_rpl.get('name') or ''}). "
                "Select it and choose Set route to review the change.", "warn"))
        check = getattr(self, "kp_check", None)
        if check is not None and check.level != "ok":
            out.append((check.summary(), check.level))
        route = getattr(self, "route", None)
        if route is not None and hasattr(route, "kp_basis_notes"):
            try:
                out.extend((text, level) for level, text in route.kp_basis_notes() if level == "warn")
            except Exception:
                log_exception("Burial Planner: KP basis check skipped", level=logging.DEBUG)
        return out

    def _newer_revision(self, rpl: Dict) -> Optional[Dict]:
        """The latest Workbench revision of the plan's route, if newer."""
        route_id = rpl.get("route_id") or ""
        if not route_id or self.workbench_store is None:
            return None
        try:
            latest = self.workbench_store.latest_revision(route_id)
        except Exception:
            log_exception("Burial Planner: newer-revision check failed",
                          level=logging.DEBUG)
            return None
        if latest and str(latest.get("rpl_id") or "") != str(rpl.get("rpl_id") or ""):
            return latest
        return None

    # -- KP datum ------------------------------------------------------------
    def kp_datum_start(self) -> Optional[float]:
        """Start KP the plan's stored KPs are numbered from (None = legacy)."""
        params = self._display_settings()
        datum = params.get("kp_datum") if isinstance(params, dict) else None
        if isinstance(datum, dict) and datum.get("start_kp") is not None:
            try:
                return float(datum["start_kp"])
            except (TypeError, ValueError):
                return None
        return None

    def kp_mode(self, plan_row: Optional[Dict] = None) -> Tuple[str, str]:
        """The plan's KP distance ``(mode, grid_crs)``.

        Plans keep their own mode (set at creation from the plugin KP
        setting) so a later change of the global setting never renumbers an
        existing plan. Plans without one are geodesic — how they were made.
        """
        try:
            params = (self._display_settings() if not plan_row or plan_row is self.plan
                      else json.loads(plan_row.get("params_json") or "{}"))
        except (TypeError, ValueError):
            params = {}
        datum = params.get("kp_datum") if isinstance(params, dict) else None
        if isinstance(datum, dict) and datum.get("mode") == "cartesian":
            return "cartesian", str(datum.get("grid_crs") or "")
        return "ellipsoidal", ""

    def kp_mode_text(self) -> str:
        from ..kp_range_utils import describe_kp_mode
        mode, grid = self.kp_mode()
        return describe_kp_mode(mode, grid)

    def kp_edit_basis(self, plan=None):
        """Saved identity of the chainage on which a table was opened."""
        row = self.plan if plan is None else plan
        params = (self._display_settings() if row is self.plan else
                  analysis_state.decode_json(row.get("params_json"), {}))
        datum = params.get("kp_datum") if isinstance(params, dict) else None
        datum = datum if isinstance(datum, dict) else {}
        return (self.store.gpkg_path, row.get("plan_id"), row.get("rpl_id") or "",
                row.get("rpl_gpkg_path") or "", datum.get("route_geometry") or "",
                datum.get("start_kp"), datum.get("mode") or "ellipsoidal",
                datum.get("grid_crs") or "")

    def _check_edit_basis(self, expected):
        if expected is not None and self.kp_edit_basis(self.store.get_plan(self.plan_id) or {}) != expected:
            raise _DraftChanged("The saved route or KP basis changed after these edits began. "
                                "Copy any edits you need, reload the plan and review its current KPs.")

    def _current_header(self, expected, *, allow_text_edits=False):
        """Reject an edit based on another plan state while holding the writer lock."""
        saved = self.store.get_plan(self.plan_id)
        if saved is None:
            raise _DraftChanged("This plan was removed. Reload the plan list before editing.")
        ignored = {"modified_utc"}
        if allow_text_edits:
            ignored.update(("description", "notes"))
        if any(saved.get(field) != expected.get(field) for field, _ in schema.PLAN_FIELDS if field not in ignored):
            raise _DraftChanged("The saved plan settings changed. Reload the plan and review the settings.")
        return saved

    def _set_kp_datum(self, plan_row: Dict, start_kp: float,
                      mode: Optional[Tuple[str, str]] = None) -> Dict:
        row = dict(plan_row)
        try:
            params = json.loads(row.get("params_json") or "{}")
        except (TypeError, ValueError):
            params = {}
        if not isinstance(params, dict):
            params = {}
        kp_mode, grid = mode if mode is not None else self.kp_mode(row)
        params["kp_datum"] = {"start_kp": round(float(start_kp), 6),
                              "rpl_id": self.resolved_rpl_id or row.get("rpl_id") or "",
                              "mode": kp_mode, "grid_crs": grid,
                              "route_geometry": self.route_geometry_fingerprint()}
        row["params_json"] = json.dumps(params)
        return row

    def change_kp_mode(self, mode: str, grid_crs: str = "", reason: str = ""):
        """Switch the plan between geodesic and Cartesian (grid) KP.

        Same route, different chainage: every stored KP is translated so
        items keep their seabed position (vertex-by-vertex KP map), as one
        undoable edit. Returns the re-reference report, or None.
        """
        from .kp_rereference import KpMap
        if self.route is None:
            raise ValueError("Set the plan route first.")
        if self.route_baseline_changed():
            raise ValueError("Review the changed route using Set route before changing its KP distance.")
        old_route = self.route
        old_plan = dict(self.plan)
        self.plan = self._set_kp_datum(self.plan, old_route.start_kp_km, (mode, grid_crs))
        self._load_route()
        new_route = self.route
        if new_route is None:
            self.plan = old_plan
            self._load_route()
            raise ValueError(self.route_error or "The route could not be rebuilt.")
        anchors = [(old_route.kp_at_point(p).kp_km, new_route.kp_at_point(p).kp_km)
                   for p in _route_vertices(new_route)]
        kp_map = KpMap.from_anchors(anchors, source_label=describe_kp(old_plan, self),
                                    target_label=self.kp_mode_text())
        if not self._plan_has_kp_data():
            self.plan = self._set_kp_datum(self.plan, new_route.start_kp_km, (mode, grid_crs))
            ok, _ = self._store_write("save the plan KP mode", self.store.save_plan, self.plan)
            if not ok:
                self.plan = old_plan
                self._load_route()
                return None
            self.planChanged.emit()
            return True
        new_label = describe_kp(self.plan, self)
        self.plan = old_plan
        report = self.rereference_plan(
            kp_map, f"KP distance → {new_label}",
            reason or "KP distance mode changed; items keep their seabed position.",
            datum_mode=(mode, grid_crs),
            datum_start=new_route.start_kp_km)
        if report is None:
            self._load_route()
            return None
        return report

    def _plan_has_kp_data(self) -> bool:
        settings = self._display_settings()
        paths = settings.get("installation_paths")
        rule_configs = (analysis_state.decode_json(rule.get("config_json"), {}) for rule in self.rules)
        return bool(self.events or self.sections or self.hazards
                    or self.ground_units or self.bas_rows
                    or self.plan.get("scope_start_kp") or self.plan.get("scope_end_kp")
                    or settings.get("dismissed_insufficient")
                    or (isinstance(paths, dict) and paths.get("adjustments"))
                    or any(rule.get("kind") == "kp_range_table" for rule in self.rules)
                    or any(config.get("ranges") or config.get("scope_ranges") for config in rule_configs)
                    or target_depth.plan_ranges(self.plan))

    def _sync_kp_datum(self) -> None:
        """Keep stored KPs numbered like the RPL (its start KP).

        Plans created before start-KP support stored chainage from 0; on an
        RPL that starts at, say, KP 12.345 every stored KP is shifted once,
        as a logged, undoable edit. Plans on KP-0 RPLs only record the datum.
        """
        if not self.plan or self.route is None or self.route_baseline_changed():
            return
        start = float(getattr(self.route, "start_kp_km", 0.0) or 0.0)
        stored = self.kp_datum_start()
        previous = 0.0 if stored is None else stored
        if abs(start - previous) > 1e-9 and self._plan_has_kp_data():
            from .kp_rereference import KpMap
            delta = start - previous
            if self.rereference_plan(
                    KpMap.shift(delta),
                    f"RPL start KP {schema.format_kp(start)}",
                    f"Plan KPs renumbered by {delta:+.3f} km to follow the RPL "
                    f"start KP ({schema.format_kp(start)}).",
                    datum_start=start):
                self.route_notice = (
                    (self.route_notice + " ") if self.route_notice else "") + (
                    f"The RPL starts at KP {schema.format_kp(start)}: this plan's "
                    f"KPs were renumbered by {delta:+.3f} km to match it "
                    "(logged; undo from Review && Export).")
            return
        if stored is None or abs(start - previous) > 1e-9 or not self._accepted_route_geometry():
            anchored = self._set_kp_datum(self.plan, start)
            ok, _ = self._store_write("record the plan KP datum", self.store.save_plan, anchored)
            if ok:
                self.plan = anchored

    def rereference_plan(self, kp_map, label: str, reason: str = "",
                         plan_updates: Optional[Dict] = None,
                         datum_start: Optional[float] = None,
                         datum_mode: Optional[Tuple[str, str]] = None):
        """Translate every stored KP through ``kp_map`` as one undoable edit.

        ``self.route`` must already be the route the new KPs refer to (event
        positions are re-stamped on it). ``plan_updates`` (e.g. the new
        RPL identity) are applied in the same change-log entry. Returns the
        :class:`plan_rereference.PlanRereferenceReport`, or None on failure.
        """
        from . import bas_model, plan_rereference

        generation_row = self.store.active_generation(self.plan_id)
        bounds = None
        if self.route is not None:
            bounds = (self.route.start_kp_km, self.route.end_kp_km)
        mapped = plan_rereference.map_plan(
            kp_map, self.plan, self.events, self.sections, self.hazards,
            self.rules, self.ground_units,
            [bas_model.encode_row(r) for r in self.bas_rows],
            generation_row, bounds, self.event_labels())
        new_plan = dict(mapped["plan"])
        new_plan.update(plan_updates or {})
        new_plan = self._set_kp_datum(
            new_plan, datum_start if datum_start is not None
            else getattr(self.route, "start_kp_km", 0.0), mode=datum_mode)
        for event in mapped["events"]:
            self._stamp_position(event)
        report = mapped["report"]
        before = {
            schema.TABLE_PLAN: [dict(self.plan)],
            schema.TABLE_EVENT: [dict(e) for e in self.events],
            schema.TABLE_SECTION: [dict(s) for s in self.sections],
            schema.TABLE_HAZARD: [dict(h) for h in self.hazards],
            schema.TABLE_RULE: [dict(r) for r in self.rules],
            schema.TABLE_GROUND_UNIT: [dict(u) for u in self.ground_units],
            schema.TABLE_BAS_ROW: [bas_model.encode_row(r) for r in self.bas_rows],
        }
        if generation_row:
            before[schema.TABLE_GENERATION] = [dict(generation_row)]

        def write() -> None:
            self.store.save_plan(new_plan)
            self.store.save_events(self.plan_id, ev.sort_events(mapped["events"], self.direction))
            self.store.save_sections(self.plan_id, mapped["sections"])
            self.store.save_hazards(self.plan_id, mapped["hazards"])
            self.store.save_rules(self.plan_id, mapped["rules"])
            self.store.save_ground_units(self.plan_id, mapped["ground_units"])
            self.store.save_bas_rows(self.plan_id, mapped["bas_rows"])
            if mapped["generation"]:
                self.store.save_generation(mapped["generation"])
            after = {
                schema.TABLE_PLAN: [dict(new_plan)],
                schema.TABLE_EVENT: self.store.list_events(self.plan_id),
                schema.TABLE_SECTION: self.store.list_sections(self.plan_id),
                schema.TABLE_HAZARD: self.store.list_hazards(self.plan_id),
                schema.TABLE_RULE: self.store.list_rules(self.plan_id),
                schema.TABLE_GROUND_UNIT: self.store.list_ground_units(self.plan_id),
                schema.TABLE_BAS_ROW: self.store.list_bas_rows(self.plan_id),
            }
            if mapped["generation"]:
                after[schema.TABLE_GENERATION] = [dict(mapped["generation"])]
            self.store.append_change(
                self.plan_id, change_log.ACTION_REREFERENCE_PLAN, label,
                before=before, after=after,
                reason=(reason + " " if reason else "") + report.summary())

        ok, _ = self._store_transaction("re-reference the plan KPs", write)
        if not ok:
            return None
        self.plan = new_plan
        self.events = self.store.list_events(self.plan_id)
        self.sections = self.store.list_sections(self.plan_id)
        self.hazards = self.store.list_hazards(self.plan_id)
        self.rules = self.store.list_rules(self.plan_id)
        self.ground_units = self.store.list_ground_units(self.plan_id)
        self._load_bas_rows()
        self._load_context()
        self.acq_cache.clear()
        self.refresh_layers()
        for signal in (self.planChanged, self.eventsChanged, self.sectionsChanged,
                       self.riskChanged, self.rulesChanged, self.groundChanged,
                       self.basChanged, self.logChanged):
            signal.emit()
        return report

    def preview_route_change(self, rpl: Dict):
        """Dry run of moving the plan onto Workbench RPL ``rpl``.

        Returns ``(kp_map, report, new_route)``: the geometry map from the
        current route to the new one (items keep their seabed position) and
        what re-referencing would do. Raises ValueError.
        """
        from .rereference_qgis import rpl_label, rpl_route

        if self.route is None:
            raise ValueError("The plan's current route is not loaded.")
        if self.workbench_store is None:
            raise ValueError("The Cable Workbench store is not available.")
        new_route, _distance, _positions = rpl_route(
            self.workbench_store, rpl, QgsProject.instance(), self.kp_mode())
        kp_map, report = self.preview_route_frame(new_route, rpl_label(rpl))
        return kp_map, report, new_route

    def preview_route_frame(self, new_route, label: str):
        """Compare two loaded routes without writing any plan data."""
        from .rereference_qgis import geometry_map

        if self.route is None or self.route_baseline_changed():
            raise ValueError("The previously accepted geometry is unavailable. "
                             "Recover the original route to translate its KPs.")
        kp_map = geometry_map(
            self.route, new_route,
            source_label=self.plan.get("rpl_name") or "current route",
            target_label=label)
        if len(kp_map.anchors) < 2:
            raise ValueError("Too little of the old and new routes coincides to translate KPs reliably.")
        return kp_map, self.route_change_report(kp_map, new_route)

    def route_change_report(self, kp_map, new_route):
        from . import bas_model, plan_rereference

        mapped = plan_rereference.map_plan(
            kp_map, self.plan, self.events, self.sections, self.hazards,
            self.rules, self.ground_units,
            [bas_model.encode_row(r) for r in self.bas_rows],
            self.store.active_generation(self.plan_id),
            (new_route.start_kp_km, new_route.end_kp_km), self.event_labels())
        return mapped["report"]

    def change_route(self, updates: Dict, kp_map=None, reason: str = "", expected_geometry: str = ""):
        """Point the plan at another RPL; with ``kp_map`` translate its KPs.

        Without a map the stored KP numbers are kept (they move with the new
        line). Returns the re-reference report (or True without a map).
        """
        previous_plan = self.plan
        # An edited layer may be the only copy of the new geometry. Keep
        # the old in-memory frame available for a retry if saving fails.
        previous_route = (self.route, self.distance, self.resolved_rpl_id, self.route_notice,
                          self.route_error, self.rpl_positions, self.kp_check, self.newer_rpl,
                          self.cable_type_ranges)
        result = None
        try:
            self.plan = dict(previous_plan, **updates)
            self._load_route()
            # Map and journal from the original RPL, stamp on the candidate.
            self.plan = previous_plan
            if self.route is None:
                raise ValueError(self.route_error or "The new route could not be loaded.")
            if expected_geometry and self.route_geometry_fingerprint() != expected_geometry:
                raise ValueError("The route changed during review. Select Set route to compare it again.")
            if kp_map is None:
                result = self._keep_route_kps(updates, reason)
            else:
                result = self.rereference_plan(
                    kp_map, str(updates.get("rpl_name") or updates.get("rpl_id") or "route"),
                    reason or "Plan moved to another route; KPs translated.", plan_updates=updates)
        finally:
            if result is None:
                self.plan = previous_plan
                (self.route, self.distance, self.resolved_rpl_id, self.route_notice,
                 self.route_error, self.rpl_positions, self.kp_check, self.newer_rpl,
                 self.cable_type_ranges) = previous_route
                self._route_geom_fp = ""
                self._kp_path_fp = None
                self._segment_wkt_cache.clear()
        if result is not None and self.path_result:
            self.refresh_path_layers()
            self.pathsChanged.emit()
        return result

    def _keep_route_kps(self, updates: Dict, reason: str):
        """Keep the exact KP values. Save derived event positions with the new reference."""
        new_plan = self._set_kp_datum(dict(self.plan, **updates), self.route.start_kp_km)
        events = [dict(event) for event in self.events]
        for event in events:
            self._stamp_position(event)

        def write():
            before = {schema.TABLE_PLAN: [self.plan]}
            after = {schema.TABLE_PLAN: [new_plan]}
            self.store.save_plan(new_plan)
            if events != self.events:
                before[schema.TABLE_EVENT] = self.events
                self.store.save_events(self.plan_id, events)
                after[schema.TABLE_EVENT] = self.store.list_events(self.plan_id)
            self.store.append_change(self.plan_id, change_log.ACTION_EDIT_PLAN,
                                     self.plan_id, before=before, after=after,
                                     reason=reason or "Route changed; KP numbers kept.")

        ok, _ = self._store_transaction("set the plan route", write)
        if not ok:
            return None
        self.plan = new_plan
        self.events = self.store.list_events(self.plan_id)
        self.acq_cache.clear()
        self.refresh_layers()
        self.planChanged.emit()
        self.eventsChanged.emit()
        self.logChanged.emit()
        return True

    def _resolve_workbench_rpl(self):
        """Return ``(row, matched_snapshot)`` for the plan's Workbench RPL."""
        if self.workbench_store is None:
            return None, False
        wanted_id = str(self.plan.get("rpl_id") or "")
        exact = self.workbench_store.get_rpl(wanted_id) if wanted_id else None
        if exact is not None:
            return exact, False
        wanted_name = str(self.plan.get("rpl_name") or "").strip().casefold()
        wanted_revision = str(
            self.plan.get("rpl_revision") or "").strip().casefold()
        if not wanted_name:
            return None, False
        matches = [
            row for row in self.workbench_store.list_rpls()
            if str(row.get("name") or "").strip().casefold() == wanted_name
            and (not wanted_revision or
                 str(row.get("rev_label") or "").strip().casefold()
                 == wanted_revision)
        ]
        return (matches[0], True) if len(matches) == 1 else (None, False)

    def current_rpl_fingerprint(self) -> str:
        if self.plan.get("rpl_id") and self.workbench_store is not None:
            try:
                rpl, _matched_snapshot = self._resolve_workbench_rpl()
            except Exception:
                log_exception("Burial Planner: RPL fingerprint lookup failed",
                              level=logging.DEBUG)
                rpl = None
            return map_layers.rpl_fingerprint(
                rpl, getattr(self.workbench_store, "gpkg_path", ""))
        return self.plan.get("rpl_fingerprint") or ""

    def _normalise_plan_status(self) -> None:
        """Retire the old blanket stale flag; each result tracks its own inputs.

        This is a compatibility cleanup, not a review or a new route anchor.
        Existing events, sections and calculation snapshots remain untouched.
        """
        if not self.plan:
            return
        updated = dict(self.plan)
        if updated.get("status") == schema.PLAN_STATUS_STALE:
            updated["status"] = schema.PLAN_STATUS_DRAFT
        params = analysis_state.decode_json(updated.get("params_json"), {})
        if "plan_stale_reasons" in params:
            params.pop("plan_stale_reasons")
            updated["params_json"] = json.dumps(params)
        if updated != self.plan:
            ok, _ = self._store_write("update the legacy plan status",
                                      self.store.save_plan, updated)
            if ok:
                self.plan = updated

    # -- route identity ------------------------------------------------------
    def _accepted_route_geometry(self) -> str:
        datum = self._display_settings().get("kp_datum")
        return str(datum.get("route_geometry") or "") if isinstance(datum, dict) else ""

    def route_baseline_changed(self) -> bool:
        accepted = self._accepted_route_geometry()
        return bool(accepted and self.route is not None and accepted != self.route_geometry_fingerprint())

    def route_geometry_fingerprint(self) -> str:
        """Content fingerprint of the route geometry (WGS84, ~1 cm).

        Unlike the Workbench RPL fingerprint (modified time + registry path)
        this only changes when the route itself moves, so editing an RPL's
        revision label or depth sources — or opening the project from a
        different folder — does not invalidate derived results.
        """
        if self.route is None:
            return ""
        if not self._route_geom_fp:
            try:
                self._route_geom_fp = map_layers.route_geometry_fingerprint(
                    self.route)
            except Exception:
                log_exception("Burial Planner: route fingerprint failed",
                              level=logging.DEBUG)
                self._route_geom_fp = ""
        return self._route_geom_fp

    # Results computed along the line as stored go stale where the KP path is
    # further than this from it (docs/KP_METHOD.md, section 3).
    KP_PATH_STALE_M = 1.0

    def kp_path_component(self) -> str:
        """``kp-path:<kind>`` when the route's KP path (the geodesic, or the
        grid line) is more than ``KP_PATH_STALE_M`` from the line as stored
        anywhere, else ''. Results without this marker were computed along
        the stored line, so they are reported stale on such routes only."""
        if self.route is None:
            return ""
        if self._kp_path_fp is None:
            try:
                from ..kp_geo_utils import kp_path_kind
                departure = float(self.route.max_path_departure_m())
                self._kp_path_fp = (f"kp-path:{kp_path_kind(self.distance or self.route._distance)}"
                                    if departure > self.KP_PATH_STALE_M else "")
            except Exception:
                log_exception("Burial Planner: KP path check failed", level=logging.DEBUG)
                self._kp_path_fp = ""
        return self._kp_path_fp

    # -- latest analysis results (bp_analysis) -------------------------------
    def _profile_stamp(self) -> str:
        profile = self.bathy_profile
        return str(profile.sampled_utc or "") if profile is not None else ""

    def _clear_analysis_watchers(self) -> None:
        self._analysis_source_timer.stop()
        for layer in self._analysis_watched_layers.values():
            for name in ("dataChanged", "featureAdded", "featureDeleted", "geometryChanged",
                         "attributeValueChanged", "subsetStringChanged", "editingStopped"):
                try:
                    signal = getattr(layer, name, None)
                    if signal is not None:
                        signal.disconnect(self._analysis_input_changed)
                except (RuntimeError, TypeError):
                    pass  # provider already removed from the project
        self._analysis_watched_layers.clear()
        self._analysis_memory_fps.clear()

    def _analysis_input_changed(self, *_args) -> None:
        self._analysis_memory_fps.clear()
        self.acq_cache.clear()
        self._analysis_source_timer.start()

    def _analysis_sources(self, rules, inputs) -> Dict:
        """Cheap persisted source stamps, with content hashes for memory inputs."""
        from qgis.core import QgsVectorLayer
        from ..workbench import rules_inputs
        project = QgsProject.instance()
        by_id = {str(r.get("input_id") or ""): r for r in inputs}
        snapshots = {}
        depth_stamp = None
        for rule in rules:
            config = analysis_state.decode_json(rule.get("config_json"), {})
            source = by_id.get(str(config.get("input_id") or ""))
            uses_depth = analysis_state.rule_uses_depth(rule)
            has_layer = bool(source or config.get("layer_id") or config.get("layer_source"))
            if not has_layer and not uses_depth:
                continue
            try:
                layer = (map_layers.resolve_input_layer(project, source) if source
                         else rules_inputs.resolve_layer(project, config) if has_layer else None)
                if not has_layer:
                    stamp = ""
                elif layer is None or not layer.isValid():
                    stamp = "missing"
                else:
                    if project.mapLayer(layer.id()) is layer and layer.id() not in self._analysis_watched_layers:
                        self._analysis_watched_layers[layer.id()] = layer
                        for name in ("dataChanged", "featureAdded", "featureDeleted", "geometryChanged",
                                     "attributeValueChanged", "subsetStringChanged", "editingStopped"):
                            signal = getattr(layer, name, None)
                            if signal is not None:
                                signal.connect(self._analysis_input_changed)
                    stamp = map_layers.layer_fingerprint(layer)
                    if isinstance(layer, QgsVectorLayer) and layer.providerType() == "memory":
                        content = self._analysis_memory_fps.get(layer.id())
                        if content is None:
                            content = analysis_state.digest([
                                (f.id(), f.attributes(), f.geometry().asWkt(12))
                                for f in layer.getFeatures()])
                            self._analysis_memory_fps[layer.id()] = content
                        stamp += "|" + content
            except Exception:
                log_exception("Burial Planner: exclusion input currency check failed", level=logging.DEBUG)
                stamp = "unavailable"
            if uses_depth:
                if depth_stamp is None:
                    depth_stamp = self.depth_fingerprint() + "|" + self._profile_stamp()
                stamp += "|depth:" + depth_stamp
            snapshots[str(rule.get("rule_id"))] = stamp
        return snapshots

    def exclusion_fingerprints(self, params: Optional[generation.GenParams] = None,
                               rules: Optional[List[Dict]] = None,
                               inputs: Optional[List[Dict]] = None,
                               profile_stamp: Optional[str] = None) -> Dict:
        fingerprints = analysis_state.exclusion_fingerprints(
            params or self.gen_params(),
            self.rules if rules is None else rules,
            self.inputs if inputs is None else inputs,
            route_fp=self.route_geometry_fingerprint(),
            profile_stamp=(self._profile_stamp() if profile_stamp is None
                           else profile_stamp),
            kp_path=self.kp_path_component())
        fingerprints["sources"] = self._analysis_sources(
            self.rules if rules is None else rules, self.inputs if inputs is None else inputs)
        fingerprints["order"] = [str(r.get("rule_id")) for r in
                                  (self.rules if rules is None else rules)]
        fingerprints["kp_mode"] = list(self.kp_mode())
        return fingerprints

    def analysis_basis(self) -> Dict:
        """What a recompute is computed from, captured at launch."""
        return {"rules": [dict(r) for r in self.rules],
                "inputs": [dict(r) for r in self.inputs],
                "profile_stamp": self._profile_stamp(),
                "fingerprints": self.exclusion_fingerprints()}

    def _load_analysis(self) -> None:
        """Read the plan's latest analysis row (tolerating a missing table
        or a corrupt payload: the tabs then fall back to the generation)."""
        self.analysis_row = None
        self.analysis_context = None
        self.analysis_nodata = []
        if not self.plan_id:
            return
        try:
            row = self.store.get_analysis(self.plan_id)
        except Exception:
            log_exception("Burial Planner: stored analysis results could not "
                          "be read")
            row = None
        if not row:
            return
        self.analysis_row = row
        payload = analysis_state.decode_json(row.get("context_json"), {})
        if payload:
            self.analysis_context = generation.context_from_dict(payload)
            nodata = []
            for pair in payload.get("nodata") or []:
                try:
                    nodata.append(Interval(float(pair[0]), float(pair[1])))
                except (IndexError, TypeError, ValueError):
                    continue
            self.analysis_nodata = nodata
            acquisitions = payload.get("acquisitions")
            for key, cached in (acquisitions if isinstance(acquisitions, dict) else {}).items():
                try:
                    import math
                    pairs = [[(float(a), float(b)) for a, b in cached[field]]
                             for field in ("footprint", "nodata")]
                    if not all(math.isfinite(a) and math.isfinite(b) and a <= b
                               for group in pairs for a, b in group):
                        continue
                    self.acq_cache[str(key)] = tuple(
                        [Interval(a, b) for a, b in group] for group in pairs)
                except (KeyError, TypeError, ValueError):
                    continue
            self._refresh_analysis_insufficient()

    def _refresh_analysis_insufficient(self) -> None:
        """Insufficient Information shown for the latest analysis follows the
        *live* resolutions: an II range resolved in Plan Builder after the
        run disappears without a recompute. Exclusions win over no-data."""
        ctx = self.analysis_context
        if ctx is None:
            return
        self._analysis_ii_key = str(self.plan.get("params_json") or "")
        params = self.gen_params()
        excluded = [Interval(v.start_km, v.end_km) for v in ctx.excluded]
        ctx.insufficient = generation.unresolved_insufficient(
            params, eng.subtract_intervals(list(self.analysis_nodata),
                                           excluded))

    def display_context(self) -> generation.ResolutionContext:
        """The resolution to *show* (fire bars, overlays, previews): the
        latest recompute when one is stored, else the generation's."""
        if self.analysis_context is not None:
            if getattr(self, "_analysis_ii_key", None) != str(
                    self.plan.get("params_json") or ""):
                self._refresh_analysis_insufficient()
            return self.analysis_context
        return self.context

    def save_analysis(self, context: generation.ResolutionContext,
                      nodata: List[Interval], params: generation.GenParams,
                      rules: List[Dict], message: str = "",
                      warnings: Optional[List[str]] = None,
                      basis: Optional[Dict] = None,
                      acquisitions: Optional[Dict] = None) -> bool:
        """Persist the latest Exclusions resolution (derived; not logged)."""
        if not self.plan_id:
            return False
        run_utc = schema.utc_now_iso()
        row = dict(self.analysis_row or {})
        row.pop("_unsaved", None)
        row.update({"plan_id": self.plan_id})
        payload = generation.context_dict(context)
        payload["acquisitions"] = {
            key: {"footprint": [[iv.start_km, iv.end_km] for iv in footprint],
                  "nodata": [[iv.start_km, iv.end_km] for iv in missing]}
            for key, (footprint, missing) in (acquisitions or {}).items()}
        row.update(analysis_state.encode_exclusions(
            payload,
            [(iv.start_km, iv.end_km) for iv in nodata],
            (basis or {}).get("fingerprints") or self.exclusion_fingerprints(
                params, rules, (basis or {}).get("inputs"),
                (basis or {}).get("profile_stamp")),
            message, warnings or [], run_utc))
        ok, _ = self._store_write("save the exclusion results",
                                  self.store.save_analysis, row)
        # Keep the result in memory even when the write failed — the user
        # still sees what they just computed (storeError already reported).
        self.analysis_row = row if ok else dict(row, _unsaved=True)
        self.analysis_context = context
        self.analysis_nodata = list(nodata)
        self._refresh_analysis_insufficient()
        self.analysisChanged.emit()
        return ok

    def analysis_status(self) -> Dict:
        """Where the displayed exclusion results came from and what changed
        since. Keys: ``source`` (recompute | generation | none), ``run_utc``,
        ``message``, ``warnings``, ``reasons`` (global changes, human text)
        and ``rule_state`` (rule_id -> analysis_state.STATE_*)."""
        current = self.exclusion_fingerprints()
        status = {"source": "none", "run_utc": "", "message": "",
                  "warnings": [], "reasons": [],
                  "rule_state": {k: analysis_state.STATE_NONE
                                 for k in current["rules"]}}
        row = self.analysis_row
        stored = None
        if row and self.analysis_context is not None:
            stored = analysis_state.decode_json(row.get("fingerprints_json"), {})
            payload = analysis_state.decode_json(row.get("context_json"), {})
            status.update(source="recompute",
                          run_utc=str(row.get("run_utc") or ""),
                          message=str(row.get("message") or ""),
                          warnings=list(payload.get("warnings") or []))
            if row.get("_unsaved"):
                status["warnings"].insert(0, "NOT SAVED — these exclusion results exist only in this session.")
        else:
            active = None
            try:
                active = self.store.active_generation(self.plan_id) \
                    if self.plan_id else None
            except Exception:
                log_exception("Burial Planner: active generation not readable",
                              level=logging.DEBUG)
                active = None
            if active:
                # Plans generated before bp_analysis existed: judge the
                # generation's context against its own frozen rule stack.
                try:
                    snapshot = json.loads(
                        active.get("rules_snapshot_json") or "[]")
                    stored_params = json.loads(active.get("params_json") or "{}")
                    # Same healing as the live parameters (legacy refine
                    # tolerance, method aliases), but the run's own
                    # scope/direction/method rather than the current plan's.
                    gen_params = dataclasses.replace(
                        self.gen_params(stored_params),
                        scope_start_kp=float(stored_params.get(
                            "scope_start_kp") or 0.0),
                        scope_end_kp=float(stored_params.get(
                            "scope_end_kp") or 0.0),
                        direction=1 if int(stored_params.get(
                            "direction") or 1) >= 0 else -1,
                        method=schema.normalise_method(
                            str(stored_params.get("method") or ""))
                        or self.method)
                    snapshot = [r for r in snapshot if isinstance(r, dict)] \
                        if isinstance(snapshot, list) else []
                    stored = analysis_state.exclusion_fingerprints(
                        gen_params, snapshot, self.inputs,
                        profile_stamp=self._profile_stamp())
                    # The generation stored no route or profile identity
                    # (nor when it ran relative to the KP path change).
                    stored["global"]["route"] = ""
                    if current["global"].get("kp_path"):
                        stored["global"]["kp_path"] = current["global"]["kp_path"]
                except (TypeError, ValueError, AttributeError):
                    stored = None
                status.update(source="generation",
                              run_utc=str(active.get("run_utc") or ""))
        if stored:
            status["reasons"] = analysis_state.compare_global(
                stored.get("global"), current["global"])
            status["rule_state"] = analysis_state.compare_items(
                stored.get("rules"), current["rules"])
            if "order" in stored and stored["order"] != current["order"]:
                status["reasons"].append("the exclusion stack order or membership")
            if "kp_mode" in stored and stored["kp_mode"] != current["kp_mode"]:
                status["reasons"].append("the KP measurement settings")
            old_sources = stored.get("sources")
            if isinstance(old_sources, dict):
                for rid, stamp in current["sources"].items():
                    if old_sources.get(rid) != stamp or stamp.startswith(("missing", "unavailable")):
                        status["rule_state"][rid] = analysis_state.STATE_CHANGED
                if any(old_sources.get(rid) != stamp or stamp.startswith(("missing", "unavailable"))
                       for rid, stamp in current["sources"].items()):
                    status["reasons"].append("the exclusion input data or its availability")
            elif current["sources"]:
                status["reasons"].append("input data verification (not recorded in this older run)")
            if any(analysis_state.rule_uses_depth(r) for r in self.rules):
                if self.bathy_profile is not None and self.profile_stale_reasons():
                    status["reasons"].append("the bathymetry used by the exclusions")
            if status["source"] == "generation":
                # No profile identity was stored with generations: never
                # report depth/slope criteria stale on that account alone.
                for rule in self.rules:
                    rid = str(rule.get("rule_id"))
                    if (rule.get("kind") or "") == "threshold_profile" \
                            and status["rule_state"].get(rid) == \
                            analysis_state.STATE_CHANGED:
                        legacy = analysis_state.rule_fingerprint(
                            rule, {str(r.get("input_id") or ""): r
                                   for r in self.inputs}, "")
                        if legacy == (stored.get("rules") or {}).get(rid):
                            status["rule_state"][rid] = \
                                analysis_state.STATE_CURRENT
        return status

    # -- risk scan records ---------------------------------------------------
    def risk_scale(self):
        return RiskScale.from_settings(self._display_settings())

    def set_risk_scale(self, rows) -> bool:
        scale = RiskScale(rows)
        current = self.risk_scale()
        if scale.rows() == current.rows():
            return True
        missing = risk.used_levels(self.risk_checks, self.hazards) - set(scale.levels)
        if missing:
            names = ", ".join(sorted(current.label(key) for key in missing))
            raise ValueError(f"Checks or hazards still use these levels: {names}. Reassign them before removal.")
        if not self.update_gen_params({"risk_scale": scale.rows()}, reason="Edit risk scoring scale"):
            return False
        self.refresh_layers(parts=("hazards",))
        self.riskChanged.emit()
        return True

    def risk_check_fingerprints(self) -> Dict[str, str]:
        by_id = {str(r.get("input_id") or ""): r for r in self.inputs}
        scores = self.risk_scale().scores
        scoring = scores if scores != DEFAULT_SCALE.scores else None
        route_fp = self.route_geometry_fingerprint()
        return {str(c.get("check_id")): analysis_state.check_fingerprint(c, by_id, scoring, route_fp)
                for c in self.risk_checks}

    def risk_runs(self) -> Dict:
        return analysis_state.risk_runs(self.analysis_row)

    def record_risk_run(self, check_ids: List[str], counts: Dict[str, int],
                        warnings: Dict[str, List[str]], message: str) -> bool:
        """Remember which checks ran, when, on what settings, and what they
        found — so "ran, found nothing" survives reopening the project."""
        if not self.plan_id:
            return False
        fps = self.risk_check_fingerprints()
        runs = analysis_state.record_risk_run(
            self.risk_runs(), {cid: fps.get(cid, "") for cid in check_ids},
            counts, warnings, message, schema.utc_now_iso())
        row = dict(self.analysis_row or {})
        row["plan_id"] = self.plan_id
        row["risk_json"] = analysis_state.canonical(runs)
        row.pop("_unsaved", None)
        ok, _ = self._store_write("save the risk scan record",
                                  self.store.save_analysis, row)
        self.analysis_row = row
        self.analysisChanged.emit()
        return ok

    def risk_status(self) -> Dict[str, Dict]:
        """``{check_id: {"state", "run_utc", "count", "warnings"}}``."""
        runs = self.risk_runs().get("runs") or {}
        out: Dict[str, Dict] = {}
        for check_id, fp in self.risk_check_fingerprints().items():
            run = runs.get(check_id)
            if not isinstance(run, dict):
                out[check_id] = {"state": analysis_state.STATE_NEW}
                continue
            try:
                count = int(run.get("count") or 0)
            except (TypeError, ValueError):
                count = 0
            warnings = run.get("warnings")
            out[check_id] = {
                "state": (analysis_state.STATE_CURRENT
                          if run.get("fp") == fp
                          else analysis_state.STATE_CHANGED),
                "run_utc": str(run.get("run_utc") or ""),
                "count": count,
                "warnings": [str(w) for w in warnings]
                if isinstance(warnings, list) else [],
            }
        return out

    # -- depth ---------------------------------------------------------------
    def _bathy_raw(self) -> str:
        for row in self.inputs:
            if row.get("role") == schema.INPUT_ROLE_BATHY:
                return row.get("config_json") or "{}"
        return ""

    def depth_config(self) -> DepthSourceConfig:
        """Return only the Burial Planner's explicitly registered source.

        Workbench RPL depth sources are intentionally not inherited. Their
        settings may suit occasional point edits but are not necessarily
        appropriate for a whole-plan longitudinal profile.

        Layers are stored by project layer id *and* source. When an id is no
        longer in the project but a layer with the same source is (the
        layer was removed and re-added, or the project rebuilt), the
        returned config points at that layer instead — in memory only;
        ``depth_relinks`` names what was relinked so the Inputs tab can
        offer to save it.

        Memoised on the raw config JSON and the project's layer ids — this
        is called many times per Generate/refresh.
        """
        raw = self._bathy_raw()
        project = QgsProject.instance()
        key = (raw, tuple(sorted(project.mapLayers().keys())))
        cached = self._depth_config_cache
        if cached is not None and cached[0] == key:
            return cached[1]
        data: Dict = {}
        if raw:
            try:
                data = json.loads(raw)
            except (ValueError, TypeError):
                data = {}
            if not isinstance(data, dict):
                data = {}
        data, relinks = map_layers.relink_depth_config(project, data)
        self.depth_relinks = relinks
        config = DepthSourceConfig(data)
        self._depth_config_cache = (key, config)
        return config

    def invalidate_depth_cache(self) -> None:
        """Forget memoised bathymetry state (layers added/removed, project
        reloaded, or the user asked to check again)."""
        self._depth_config_cache = None
        self._depth_info_cache = None
        self._stamp_service_cache = None

    def depth_service(self) -> DepthService:
        return DepthService(self.depth_config(), QgsProject.instance())

    # Short-lived: collapses the 3–4 currency checks a single refresh makes
    # (each opening mosaic children, reading GeoPackage metadata and
    # counting features) while still noticing a file edited on disk the
    # next time the user interacts.
    _DEPTH_INFO_TTL_S = 2.0

    def _depth_info(self) -> Dict:
        import time

        config = self.depth_config()
        key = (self._depth_config_cache[0] if self._depth_config_cache
               else None, id(config))
        now = time.monotonic()
        cached = self._depth_info_cache
        if cached is not None and cached[0] == key \
                and now - cached[1] < self._DEPTH_INFO_TTL_S:
            return cached[2]
        project = QgsProject.instance()
        layers = map_layers.depth_layer_fingerprints(project, config)
        info = {
            "layers": layers,
            "signature": map_layers.depth_config_signature(config),
            "fingerprint": map_layers.depth_config_fingerprint(project, config, layers),
            "names": map_layers.depth_layer_names(project, config),
        }
        try:
            info["cell"] = map_layers.min_raster_cell_size_m(project, config)
        except Exception:
            log_exception("Burial Planner: raster cell size unavailable",
                          level=logging.DEBUG)
            info["cell"] = None
        self._depth_info_cache = (key, now, info)
        return info

    def depth_fingerprint(self) -> str:
        """Combined fingerprint of the configured bathymetry layers."""
        return self._depth_info()["fingerprint"]

    def depth_at_kp(self, kp: float) -> Optional[float]:
        """Water depth magnitude at a KP for resolution-time consumers
        (water-depth-scaled Exclusion Area extensions).

        Prefers the persisted plan profile (fast interpolation over the
        stored samples); falls back to sampling the configured bathymetry at
        the route position.
        """
        profile = self.bathy_profile
        if profile is not None and profile.kps:
            value = profile.depth_at(kp)
            if value is not None:
                return abs(float(value))
        if self.route is not None:
            point = self.route.point_at_kp(kp, clamp=True)
            if point is not None:
                service = self.depth_service()
                if service.is_available():
                    value = service.sample(point.y(), point.x())
                    if value is not None:
                        return abs(float(value))
        return None

    # -- sampled plan profile ------------------------------------------------
    def resolve_profile_step_m(self, params: Optional[generation.GenParams] = None
                               ) -> float:
        """The station step the plan profile should be sampled at (m).

        Manual (``profile_step_m`` > 0) wins; Auto follows the smallest
        configured bathymetry raster cell (contours fall back to 5 m) — the
        finest scale the data actually contains. Both are clamped to the
        analysis step (so the stored series stays reusable by Generate),
        floored at 2 m, and never allowed past ~500k stations.
        """
        params = params or self.gen_params()
        if params.profile_step_m > 0:
            step = float(params.profile_step_m)
        else:
            cell = self._depth_info().get("cell")
            step = float(cell) if cell else 5.0
        step = min(max(step, 2.0), max(params.coarse_step_m, 2.0))
        floor = params.scope.length_km * 1000.0 / 500000.0
        return round(max(step, floor), 3)

    def resolve_cross_offset_m(self, params: Optional[generation.GenParams] = None
                               ) -> float:
        """Cross-slope half-span in metres.

        An entered value represents the burial vehicle's half track width.
        Auto follows the stored-profile resolution, giving a local terrain
        cross slope instead of silently averaging across the much wider
        coarse rule-search step.
        """
        params = params or self.gen_params()
        if params.cross_offset_m > 0:
            return float(params.cross_offset_m)
        return self.resolve_profile_step_m(params)

    def profile_stale_reasons(self) -> List[str]:
        """Why the stored profile is stale (empty = current or missing)."""
        profile = self.bathy_profile
        if profile is None or not profile.kps:
            return []
        params = self.gen_params()
        scope = params.scope
        try:
            info = self._depth_info()
            legacy = ""
            if not profile.depth_layers:  # sampled before v2 identity
                legacy = map_layers.legacy_depth_config_fingerprint(
                    QgsProject.instance(), self.depth_config())
            return profile.stale_reasons(
                route_fingerprint=self.current_rpl_fingerprint(),
                route_geom_fingerprint=self.route_geometry_fingerprint(),
                depth_fingerprint=info["fingerprint"],
                legacy_depth_fingerprint=legacy,
                depth_layers=info["layers"],
                depth_signature=info["signature"],
                scope_start_kp=scope.start_km, scope_end_kp=scope.end_km,
                cross_offset_m=self.resolve_cross_offset_m(params),
                # A changed target step (manual override, different raster
                # cell, tighter analysis step) also warrants a resample.
                step_m=self.resolve_profile_step_m(params),
                layer_names=info.get("names"),
                kp_path=self.kp_path_component())
        except Exception as exc:  # never let a currency check break a refresh
            return [f"the currency check failed ({exc})"]

    def profile_state(self) -> str:
        """'missing' | 'current' | 'stale' for the persisted plan profile."""
        profile = self.bathy_profile
        if profile is None or not profile.kps:
            return "missing"
        return "stale" if self.profile_stale_reasons() else "current"

    def profile_identity(self) -> Dict:
        """Identity captured when sampling starts (stored with the profile)."""
        info = self._depth_info()
        return {
            "route_fingerprint": self.current_rpl_fingerprint(),
            "route_geom_fingerprint": self.route_geometry_fingerprint(),
            "depth_fingerprint": info["fingerprint"],
            "depth_layers": dict(info["layers"]),
            "depth_signature": info["signature"],
            "depth_layer_names": dict(info.get("names") or {}),
            "kp_path": self.kp_path_component(),
        }

    def save_profile(self, profile: PlanProfile) -> bool:
        """Persist one sampling pass (derived data — not change-logged)."""
        if not self.plan_id:
            return False
        ok, _ = self._store_write(
            "save the sampled profile", self.store.save_plan_profile,
            profile.to_row(self.plan_id))
        if ok:
            self.bathy_profile = profile
            self._profile_cache_key = None  # reparse on next plan load
            if self.path_result:
                self.refresh_path_layers()
                self.pathsChanged.emit()
        return ok

    # A DepthService clones every raster provider and, on its first sample,
    # reads every contour feature into a spatial index. Stamping a batch
    # (an import, a merge, a transfer) must share one, or each event pays
    # that cost again and a large import freezes the UI for minutes.
    _STAMP_SERVICE_TTL_S = 2.0

    def _stamping_depth_service(self) -> DepthService:
        import time

        config = self.depth_config()
        now = time.monotonic()
        cached = self._stamp_service_cache
        if cached is not None and cached[0] == id(config) \
                and now - cached[1] < self._STAMP_SERVICE_TTL_S:
            service = cached[2]
        else:
            service = DepthService(config, QgsProject.instance())
        # Kept alive while in use: the window restarts on every stamp.
        self._stamp_service_cache = (id(config), now, service)
        return service

    def _stamp_position(self, event: Dict) -> None:
        """kp is the sole edit surface; lat/lon/depth are derived (spec §13)."""
        kp = float(event.get("kp") or 0.0)
        lat = lon = depth = None
        if self.route is not None:
            point = map_layers.point_at_saved_kp(self.route, kp)
            if point is not None:
                lat, lon = point.y(), point.x()
                service = self._stamping_depth_service()
                if service.is_available():
                    depth = service.sample(lat, lon)
        event["lat"] = lat
        event["lon"] = lon
        event["depth_m"] = depth

    # -- plan CRUD -----------------------------------------------------------
    # -- burial tools (project-scoped registry) ------------------------------
    def refresh_tools(self, emit: bool = True) -> None:
        try:
            self.tools = self.store.list_tools()
        except Exception as exc:
            # Keep the previous list rather than silently rendering every
            # assignment as "(unregistered tool)" in exports. getattr: the
            # error report must never itself raise on a broken store handle.
            self.storeError.emit(
                f"The Burial Tools registry could not be read:\n"
                f"{getattr(self.store, 'gpkg_path', '')}\n\n{exc}")
        if emit:
            self.toolsChanged.emit()

    def save_tool(self, row: Dict) -> str:
        """Create/update a registry tool. Project-scoped: not part of any
        plan's change log (the Planner vessels model); the row itself carries
        source_ref + modified_utc for traceability."""
        ids = self.save_tools([row])
        return ids[0] if ids else ""

    def save_tools(self, rows: List[Dict], expected=None) -> List[str]:
        """Bulk create/update: one table write, one signal, one layer refresh
        (a registry JSON import would otherwise rewrite per tool)."""
        if not rows:
            return []
        try:
            self.store.ensure_created()
        except Exception as exc:
            self.storeError.emit(
                f"Could not create the Burial Planner GeoPackage:\n{exc}")
            return []
        def save():
            for tool_id, original in (expected or {}).items():
                if self.store.get_tool(tool_id) != original:
                    raise _DraftChanged("The saved tool configuration changed. Reload the tools before saving.")
            return self.store.save_tools(rows)

        ok, tool_ids = self._store_transaction("save the burial tools", save)
        if not ok:
            return []
        self._after_tools_changed()
        return list(tool_ids or [])

    def delete_tool(self, tool_id: str) -> bool:
        """Remove a registry tool. Plans referencing it keep their ids and
        render "(unregistered tool)" — nothing in a plan is edited."""
        ok, _ = self._store_write("delete the burial tool",
                                  self.store.delete_tool, tool_id)
        if ok:
            self._after_tools_changed()
        return ok

    def _after_tools_changed(self) -> None:
        self.refresh_tools()
        # The sections map layer bakes the resolved tool text in at write
        # time — re-write it so renames/deletes show on the map too.
        self.refresh_layers(parts=("sections",))
        if self.path_result:
            self.refresh_path_layers()
        self.pathsChanged.emit()

    def default_tool(self) -> Tuple[str, str]:
        """The plan's default (tool_id, tool_config_id)."""
        return tools.plan_default_tool(self.plan)

    # -- installation paths -------------------------------------------------
    def refresh_layback_profiles(self, emit: bool = True) -> None:
        try:
            self.layback_profiles = self.store.list_layback_profiles()
        except Exception as exc:
            self.storeError.emit(
                f"The layback profile registry could not be read:\n"
                f"{getattr(self.store, 'gpkg_path', '')}\n\n{exc}")
        self.refresh_vessels(emit=emit)
        if emit:
            self.laybacksChanged.emit()
            self.pathsChanged.emit()

    def refresh_vessels(self, emit: bool = True) -> None:
        try:
            self.vessels = self.store.list_vessels()
        except Exception as exc:
            self.storeError.emit(
                f"The vessel registry could not be read:\n"
                f"{getattr(self.store, 'gpkg_path', '')}\n\n{exc}")
        if emit:
            self.vesselsChanged.emit()

    def vessel(self, vessel_id: str) -> Optional[Dict]:
        wanted = str(vessel_id or "")
        return next((row for row in self.vessels
                     if str(row.get("vessel_id") or "") == wanted), None)

    def save_vessel(self, row: Dict) -> str:
        try:
            self.store.ensure_created()
        except Exception as exc:
            self.storeError.emit(
                f"Could not create the Burial Planner GeoPackage:\n{exc}")
            return ""
        ok, vessel_id = self._store_write(
            "save the vessel", self.store.save_vessel, row)
        if not ok:
            return ""
        self.refresh_vessels()
        self.pathsChanged.emit()
        return str(vessel_id or "")

    def delete_vessel(self, vessel_id: str) -> bool:
        ok, _ = self._store_write(
            "delete the vessel", self.store.delete_vessel, vessel_id)
        if ok:
            self.refresh_vessels()
            self.pathsChanged.emit()
        return ok

    def layback_profile(self, layback_id: str) -> Optional[Dict]:
        wanted = str(layback_id or "")
        return next((row for row in self.layback_profiles
                     if str(row.get("layback_id") or "") == wanted), None)

    def save_layback_profile(self, row: Dict) -> str:
        try:
            self.store.ensure_created()
        except Exception as exc:
            self.storeError.emit(
                f"Could not create the Burial Planner GeoPackage:\n{exc}")
            return ""
        ok, layback_id = self._store_write(
            "save the layback profile", self.store.save_layback_profile, row)
        if not ok:
            return ""
        self.refresh_layback_profiles()
        if self.path_result:
            self.refresh_path_layers()
        return str(layback_id or "")

    def delete_layback_profile(self, layback_id: str) -> bool:
        ok, _ = self._store_write(
            "delete the layback profile", self.store.delete_layback_profile,
            layback_id)
        if ok:
            self.refresh_layback_profiles()
            if self.path_result:
                self.refresh_path_layers()
        return ok

    def path_config(self) -> Dict:
        return path_data.config_from_plan(self.plan)

    def path_plough_limits(self) -> path_data.PloughLimits:
        return path_data.planned_plough_limits(self.sections, self.label_method, self.direction)

    def _path_sections_changed(self) -> None:
        if not self.path_result or not self.path_config().get("plough_sections_only"):
            self._path_section_basis = None
            return
        basis = (self.path_result.get("path_id"), self.path_plough_limits())
        previous = self._path_section_basis
        if basis == previous:
            return
        self._path_section_basis = basis
        if previous is None or previous[0] != basis[0]:
            try:
                matches = path_layers.track_caches_match(
                    self.store, self.plan, self.path_result, self.path_state())
            except Exception as exc:
                self.storeError.emit(f"Installation path layers could not be checked: {exc}")
                matches = True  # Leave the saved display available if the file could not be read.
            if not matches:
                displayed = map_layers.plan_layer_exists(
                    QgsProject.instance(), self.store.gpkg_path, self.plan, schema.tool_path_layer_name)
                self.refresh_path_layers(ensure=displayed)
        else:
            stored = path_data.parse_json_field(self.path_result, "fingerprints_json", {})
            if stored.get("plough_limits") in (basis[1].fingerprint(), previous[1].fingerprint()):
                self.refresh_path_layers()
        self.pathsChanged.emit()

    def path_fingerprints(self, config: Optional[Dict] = None,
                          depth_basis: Optional[str] = None) -> Dict[str, str]:
        config = dict(config or self.path_config())
        tool, tool_config = path_data.effective_tool_and_config(
            self.plan, self.tools)
        layback = self.layback_profile(config.get("layback_id") or "")
        if depth_basis is None:
            depth_basis = self.depth_fingerprint()
        if len(path_data.layback_points(layback)) > 1 \
                or config.get("radius_rules"):
            profile = self.bathy_profile
            if profile is not None and self.profile_state() == "current":
                depth_basis += (f"|profile:{profile.sampled_utc}:"
                                f"{profile.step_m:g}")
            else:
                depth_basis += "|live-sampling"
        return path_data.build_fingerprints(
            self.plan, self.route_geometry_fingerprint(), tool, tool_config,
            config, layback, depth_basis, kp_path=self.kp_path_component(),
            plough_limits=self.path_plough_limits() if config.get("plough_sections_only") else None)

    def path_state(self, config: Optional[Dict] = None) -> Dict[str, str]:
        state = path_data.result_state(
            self.path_result, self.path_fingerprints(config))
        if self.path_result and "stale" in state.values():
            # Results computed before the content-based bathymetry
            # fingerprint: judge them by the formula they were stored with
            # rather than flagging every one stale on upgrade.
            legacy = map_layers.legacy_depth_config_fingerprint(
                QgsProject.instance(), self.depth_config())
            if legacy:
                old = path_data.result_state(
                    self.path_result, self.path_fingerprints(
                        config, depth_basis=legacy))
                if list(old.values()).count("current") > \
                        list(state.values()).count("current"):
                    return old
        return state

    def path_rerun_message(self, state: Dict[str, str]) -> str:
        if "stale" not in state.values():
            return ""
        stored = path_data.parse_json_field(self.path_result, "fingerprints_json", {})
        if self.path_config().get("plough_sections_only") and stored.get("plough_limits"):
            limits = self.path_plough_limits()
            if stored["plough_limits"] != limits.fingerprint():
                return "Planned PLDN / PLUP limits changed. " + (
                    limits.issue or "Generate the installation paths again.")
        return "Installation path inputs changed. Generate the installation paths again."

    def save_path_result(self, row: Dict, expected_path_id: Optional[str] = None) -> bool:
        """Persist one derived result, then refresh its map caches."""
        if not self.plan_id:
            return False
        row = dict(row)
        row["plan_id"] = self.plan_id

        def write():
            saved = self._current_header(self.plan, allow_text_edits=True)
            if expected_path_id is not None:
                current = self.store.get_path_result(self.plan_id) or {}
                if (current.get("path_id") or "") != expected_path_id:
                    raise _DraftChanged("The saved installation path changed during generation. "
                                        "Reload the plan before generating again.")
            basis = path_data.parse_json_field(row, "fingerprints_json", {}).get("plough_limits")
            if basis:
                saved_tools = self.store.list_tools()
                if (tools.plan_default_config(saved, saved_tools)
                        != tools.plan_default_config(self.plan, self.tools)):
                    raise _DraftChanged("The saved plough configuration changed during generation. "
                                        "Reload the plan and generate the installation paths again.")
                limits = path_data.planned_plough_limits(
                    self.store.list_sections(self.plan_id),
                    tools.plan_label_method(saved, saved_tools), self.direction)
                if limits.fingerprint() != basis:
                    raise _DraftChanged("The saved PLDN / PLUP limits changed during generation. "
                                        "Reload the plan and generate the installation paths again.")
            self.store.save_path_result(row)

        ok, _ = self._store_transaction("save the installation paths", write)
        if not ok:
            return False
        self.path_result = self.store.get_path_result(self.plan_id)
        self.refresh_path_layers()
        self.pathsChanged.emit()
        return True

    def delete_path_result(self) -> bool:
        if not self.plan_id:
            return False
        ok, _ = self._store_write(
            "clear the installation paths", self.store.delete_path_result,
            self.plan_id)
        if not ok:
            return False
        self.path_result = None
        self.refresh_path_layers()
        self.pathsChanged.emit()
        return True

    def refresh_path_layers(self, ensure: bool = True) -> None:
        if not self.plan:
            return
        self._path_section_basis = ((self.path_result.get("path_id"), self.path_plough_limits())
                                    if self.path_result and self.path_config().get("plough_sections_only")
                                    else None)
        try:
            path_layers.write_path_layers(
                self.store, self.plan, self.path_result, self.path_state())
            if ensure:
                path_layers.ensure_path_layers(
                    QgsProject.instance(), self.store.gpkg_path, self.plan)
        except Exception as exc:
            self.storeError.emit(
                f"Installation path layers could not be refreshed: {exc}")

    def create_plan(self, name: str, method: str, description: str = "",
                    rpl_row: Optional[Dict] = None) -> Optional[str]:
        plan = {
            "plan_id": schema.new_id(),
            "name": name,
            "description": description,
            "notes": "",
            "method": method,
            "rpl_id": (rpl_row or {}).get("rpl_id") or "",
            "rpl_name": (rpl_row or {}).get("name") or "",
            "rpl_revision": (rpl_row or {}).get("rev_label") or "",
            "rpl_gpkg_path": (rpl_row or {}).get("gpkg_path") or "",
            "rpl_fingerprint": "",
            "scope_start_kp": 0.0,
            "scope_end_kp": 0.0,
            "direction": 1,
            "target_burial_m": None,
            "status": schema.PLAN_STATUS_DRAFT,
            "rev_label": "Rev 1",
            "supersedes_id": "",
        }
        # New plans take the plugin-wide KP distance setting and keep it.
        from ..kp_range_utils import (KP_MODE_CARTESIAN, kp_distance_mode,
                                      kp_grid_crs_setting, resolve_grid_crs)
        if kp_distance_mode() == KP_MODE_CARTESIAN:
            grid = resolve_grid_crs(kp_grid_crs_setting())
            plan["params_json"] = json.dumps({"kp_datum": {
                "start_kp": 0.0, "rpl_id": plan["rpl_id"], "mode": KP_MODE_CARTESIAN,
                "grid_crs": grid.authid() if grid is not None else ""}})

        def write() -> str:
            plan_id = self.store.save_plan(plan)
            self.store.append_change(plan_id, change_log.ACTION_CREATE_PLAN,
                                     plan_id, after={schema.TABLE_PLAN: [plan]})
            return plan_id

        # Header and its change-log row commit together: a plan must never
        # exist without the entry that created it (or vice versa).
        ok, plan_id = self._store_transaction("create the plan", write)
        if not ok:
            return None
        self.load_plan(plan_id)
        return plan_id

    def update_plan(self, updates: Dict, reason: str = "", expected_basis=None, expected_header=None) -> bool:
        if not self.plan:
            return False
        before = dict(self.plan)

        def write():
            self._check_edit_basis(expected_basis)
            saved = self._current_header(expected_header or before, allow_text_edits=expected_header is None)
            if any(saved.get(k) != before.get(k) and saved.get(k) != value for k, value in updates.items()):
                raise _DraftChanged("Another editor changed these plan settings. Reload the plan before saving.")
            updated = dict(saved, **updates)
            self.store.save_plan(updated)
            updated = self.store.get_plan(self.plan_id)
            self.store.append_change(
                self.plan_id, change_log.ACTION_EDIT_PLAN, self.plan_id,
                before={schema.TABLE_PLAN: [saved]},
                after={schema.TABLE_PLAN: [updated]}, reason=reason)
            return updated

        ok, updated = self._store_transaction("save the plan", write)
        if not ok:
            return False
        self.plan = updated
        self.logChanged.emit()
        changed_keys = {key for key in updates if before.get(key) != self.plan.get(key)}
        if (before.get("name"), before.get("rev_label")) != (
                self.plan.get("name"), self.plan.get("rev_label")):
            # The spatial layer names embed the plan name and revision:
            # retire the old-named project layers and rewrite under the new
            # names, or the map keeps showing the stale pre-rename layers
            # alongside the new ones forever.
            map_layers.remove_plan_layers(QgsProject.instance(),
                                          self.store.gpkg_path, before)
            self.refresh_layers(immediate=True)
        # Setting the same project layer again must also pick up edits or a relink.
        if "rpl_id" in updates or "rpl_gpkg_path" in updates:
            self._load_route()
        if {"target_burial_m", "scope_start_kp", "scope_end_kp"} & changed_keys:
            # The ground overlay's target-depth ribbon and its clipping
            # window follow these plan values.
            self.refresh_layers(parts=("ground",))
        if self.path_result and ({
                "scope_start_kp", "scope_end_kp", "direction", "rpl_id",
                "rpl_gpkg_path", "params_json", "name", "rev_label",
        } & changed_keys):
            self.refresh_path_layers()
            self.pathsChanged.emit()
        self.planChanged.emit()
        return True

    def update_gen_params(self, updates: Dict, reason: str = "",
                          stale: bool = True, expected_header=None) -> bool:
        """Patch selected workflow parameters without overwriting other tabs.

        Bathymetry preparation, exclusion analysis and candidate generation
        deliberately expose different parts of ``params_json``. Each tab must
        preserve the values owned by the others when it applies its settings.
        ``stale`` is retained for caller compatibility. Currency belongs to
        the individual calculated results, not to the authored plan.
        """
        if not self.plan:
            return False
        try:
            stored = json.loads(self.plan.get("params_json") or "{}")
        except (TypeError, ValueError):
            stored = {}
        if not isinstance(stored, dict):
            stored = {}
        if all(key in stored and stored[key] == value for key, value in updates.items()):
            return True
        stored.update(updates)
        checks = {"expected_header": expected_header} if expected_header is not None else {}
        return self.update_plan({"params_json": json.dumps(stored)}, reason=reason, **checks)

    # -- inputs / rules ------------------------------------------------------
    def save_input(self, row: Dict) -> bool:
        before_row = self.store.get_input(row.get("input_id") or "")
        row = dict(row)
        row["plan_id"] = self.plan_id

        def write() -> None:
            input_id = self.store.save_input(row)
            row["input_id"] = input_id
            self.store.append_change(
                self.plan_id, change_log.ACTION_SET_INPUT, input_id,
                before={schema.TABLE_INPUT: [before_row] if before_row else []},
                after={schema.TABLE_INPUT: [row]})
            self.inputs = self.store.list_inputs(self.plan_id)

        ok, _ = self._store_transaction("save the input", write)
        if not ok:
            return False
        if self.path_result:
            self.refresh_path_layers()
            self.pathsChanged.emit()
        self.inputsChanged.emit()
        self.logChanged.emit()
        return True

    def save_inputs(self, rows: List[Dict],
                    remove_ids: Sequence[str] = ()) -> bool:
        """Register new inputs, update existing ones (rows carrying their
        ``input_id``) and unregister ``remove_ids`` in one transaction and
        one change-log entry (the multi-layer Inputs dialog)."""
        remove_ids = [str(i) for i in remove_ids or [] if i]
        if not self.plan_id or not (rows or remove_ids):
            return False
        prepared = []
        before_rows = []
        added = updated = 0
        for row in rows or []:
            row = dict(row)
            row["plan_id"] = self.plan_id
            existing = (self.store.get_input(row["input_id"])
                        if row.get("input_id") else None)
            if existing:
                before_rows.append(existing)
                updated += 1
            else:
                row.setdefault("input_id", schema.new_id())
                added += 1
            prepared.append(row)
        removed = []
        for input_id in remove_ids:
            existing = self.store.get_input(input_id)
            if existing:
                before_rows.append(existing)
                removed.append(input_id)
        parts = [f"{label} {count} input(s)" for label, count in (
            ("registered", added), ("updated", updated),
            ("removed", len(removed))) if count]

        def write() -> None:
            for row in prepared:
                self.store.save_input(row)
            for input_id in removed:
                self.store.delete_input(input_id)
            self.store.append_change(
                self.plan_id,
                change_log.ACTION_SET_INPUT if prepared
                else change_log.ACTION_DELETE_INPUT,
                ",".join([str(r["input_id"]) for r in prepared] + removed),
                before={schema.TABLE_INPUT: before_rows},
                after={schema.TABLE_INPUT: prepared},
                reason=", ".join(parts))
            self.inputs = self.store.list_inputs(self.plan_id)

        ok, _ = self._store_transaction("register the inputs", write)
        if not ok:
            return False
        if self.path_result:
            self.refresh_path_layers()
            self.pathsChanged.emit()
        self.inputsChanged.emit()
        self.logChanged.emit()
        return True

    def input_usage(self) -> Dict[str, List[str]]:
        """``{input_id: ["Exclusion: name", "Risk check: name", …]}``."""
        usage: Dict[str, List[str]] = {}

        def walk(value, label: str) -> None:
            if isinstance(value, dict):
                for key, item in value.items():
                    if key == "input_id" and item:
                        names = usage.setdefault(str(item), [])
                        if label not in names:
                            names.append(label)
                    else:
                        walk(item, label)
            elif isinstance(value, list):
                for item in value:
                    walk(item, label)

        for kind, rows in (("Exclusion", self.rules),
                           ("Risk check", self.risk_checks)):
            for row in rows:
                try:
                    config = json.loads(row.get("config_json") or "{}")
                except (TypeError, ValueError):
                    continue
                walk(config, f"{kind}: {row.get('name') or 'unnamed'}")
        return usage

    def input_status(self, row: Dict) -> Tuple[str, str, Optional[object]]:
        """``(state, detail, layer)`` for a registered input.

        state: ``ok`` (the saved project layer) | ``relinked`` (found in the
        project by source — the saved id is gone) | ``file`` (not in the
        project; opened from its source) | ``missing``.
        """
        project = QgsProject.instance()
        hint = row.get("layer_id_hint") or ""
        layer = project.mapLayer(hint) if hint else None
        if layer is not None and layer.isValid():
            return "ok", layer.name(), layer
        source = row.get("layer_source") or ""
        match = map_layers.find_layer_by_source(project, source)
        if match is not None:
            return ("relinked", f"found in the project as '{match.name()}' "
                    "(the saved layer id is gone)", match)
        try:
            layer = map_layers.resolve_input_layer(project, row)
        except Exception:
            log_exception("Burial Planner: input layer could not be resolved",
                          level=logging.DEBUG)
            layer = None
        if layer is not None:
            return ("file", "not in the project — read from its file "
                    "(add it to the map to review it)", layer)
        return ("missing", "not in the project and its source could not be "
                "opened — relink it (Edit…) or remove it", None)

    def relink_input(self, input_id: str, layer) -> bool:
        """Point an input at a project layer (keeps its register metadata)."""
        row = next((r for r in self.inputs
                    if r.get("input_id") == input_id), None)
        if row is None or layer is None:
            return False
        updated = dict(row)
        updated.update({"layer_name": layer.name(),
                        "layer_source": layer.source(),
                        "layer_id_hint": layer.id()})
        return self.save_input(updated)

    # -- target burial depth ---------------------------------------------------
    def target_ranges(self) -> List[Dict]:
        return target_depth.normalise_ranges(self._display_settings().get(target_depth.PARAMS_KEY))

    def target_default(self) -> Optional[float]:
        return target_depth.plan_default(self.plan)

    def target_runs(self, start_kp: Optional[float] = None,
                    end_kp: Optional[float] = None):
        scope = self.gen_params().scope
        return target_depth.target_runs(
            self.target_default(), self.target_ranges(),
            scope.start_km if start_kp is None else start_kp,
            scope.end_km if end_kp is None else end_kp)

    def update_targets(self, default_m: Optional[float],
                       ranges: List[Dict], expected_basis=None) -> bool:
        """Save the default target and its KP-range overrides together (one
        change-log entry); refreshes the ground overlay's target horizon."""
        try:
            params = json.loads(self.plan.get("params_json") or "{}")
        except (TypeError, ValueError):
            params = {}
        if not isinstance(params, dict):
            params = {}
        cleaned = target_depth.normalise_ranges(ranges)
        if cleaned:
            params[target_depth.PARAMS_KEY] = cleaned
        else:
            params.pop(target_depth.PARAMS_KEY, None)
        ok = self.update_plan({
            "target_burial_m": default_m if default_m else None,
            "params_json": json.dumps(params),
        }, reason="target burial depth", expected_basis=expected_basis)
        if ok and "target_burial_m" not in self.plan:
            self.refresh_layers(parts=("ground",))
        return ok

    def delete_input(self, input_id: str) -> bool:
        before_row = self.store.get_input(input_id)

        def write() -> None:
            self.store.delete_input(input_id)
            self.store.append_change(
                self.plan_id, change_log.ACTION_DELETE_INPUT, input_id,
                before={schema.TABLE_INPUT: [before_row] if before_row else []},
                after={schema.TABLE_INPUT: []})
            self.inputs = self.store.list_inputs(self.plan_id)

        ok, _ = self._store_transaction("delete the input", write)
        if not ok:
            return False
        if self.path_result:
            self.refresh_path_layers()
            self.pathsChanged.emit()
        self.inputsChanged.emit()
        self.logChanged.emit()
        return True

    def save_rules(self, rules: List[Dict], target_id: str = "",
                   action: str = change_log.ACTION_EDIT_RULE) -> bool:
        before_rules = self.store.list_rules(self.plan_id)

        def write() -> None:
            self.store.save_rules(self.plan_id, rules)
            self.rules = self.store.list_rules(self.plan_id)
            self.store.append_change(
                self.plan_id, action, target_id,
                before={schema.TABLE_RULE: before_rules},
                after={schema.TABLE_RULE: [dict(r) for r in self.rules]})

        ok, _ = self._store_transaction("save the rules", write)
        if not ok:
            return False
        self.rulesChanged.emit()
        self.logChanged.emit()
        return True

    # -- ground model --------------------------------------------------------
    def refresh_ground_classes(self, emit: bool = True) -> None:
        try:
            self.ground_classes = self.store.list_ground_classes()
        except Exception as exc:
            self.storeError.emit(
                f"The soil-class registry could not be read:\n"
                f"{getattr(self.store, 'gpkg_path', '')}\n\n{exc}")
        if emit:
            self.groundChanged.emit()

    def save_ground_classes(self, rows: List[Dict]) -> bool:
        """Replace the project-scoped soil-class vocabulary (not plan
        state, so not change-logged — like tools and vessels)."""
        try:
            self.store.ensure_created()
        except Exception as exc:
            self.storeError.emit(
                f"Could not create the Burial Planner GeoPackage:\n{exc}")
            return False
        ok, _ = self._store_write("save the soil classes",
                                  self.store.save_ground_classes, rows)
        if not ok:
            return False
        self.refresh_ground_classes()
        self.refresh_layers(parts=("ground",))  # colours/labels ride on features
        return True

    def save_ground_units(self, units: List[Dict],
                          action: str = change_log.ACTION_EDIT_GROUND,
                          reason: str = "", new_classes: Optional[List[Dict]] = None,
                          params_updates: Optional[Dict] = None, expected_basis=None, expected_rows=None) -> bool:
        """One logged replacement of the plan's ground-model units.

        ``new_classes`` (codes the units use that the registry lacks) are
        appended to the vocabulary in the same transaction; ``params_updates``
        patches ``params_json`` (import provenance / the KP map) without
        marking the plan stale — the ground model does not feed generation.
        """
        if not self.plan:
            return False
        from . import ground_model

        ordered = ground_model.sort_units(units)
        for unit in ordered:
            unit["plan_id"] = self.plan_id
            unit.setdefault("unit_id", schema.new_id())

        def write():
            self._check_edit_basis(expected_basis)
            saved = self.store.list_ground_units(self.plan_id)
            if expected_rows is not None and saved != expected_rows:
                raise _DraftChanged("Ground units changed after editing began. Export your draft and reload the plan.")
            if new_classes:
                merged = list(self.store.list_ground_classes()) + list(new_classes)
                self.store.save_ground_classes(merged)
            self.store.save_ground_units(self.plan_id, ordered)
            updated = self.store.list_ground_units(self.plan_id)
            self.store.append_change(
                self.plan_id, action, "", before={schema.TABLE_GROUND_UNIT: saved},
                after={schema.TABLE_GROUND_UNIT: updated},
                reason=reason)
            return updated

        ok, updated = self._store_transaction("save the ground model", write)
        if not ok:
            return False
        self.ground_units = updated
        if new_classes:
            self.refresh_ground_classes(emit=False)
        if params_updates:
            self.update_gen_params(params_updates, reason=reason or action,
                                   stale=False)
        self.refresh_layers(parts=("ground",))
        self.groundChanged.emit()
        self.logChanged.emit()
        return True

    # -- cone penetration tests (project-scoped) -------------------------------
    CPT_VIEW_DEFAULTS = {"show": True, "channel": "qc", "max_offset_m": 250.0,
                         "half_range_m": 100.0, "full_scale": 0.0, "strip": True}

    @property
    def cpts(self):
        """The cached CPT register of the current store."""
        register = getattr(self, "_cpt_register", None)
        if register is None or register.store is not self.store:
            from .cpt_register import CptRegister
            register = self._cpt_register = CptRegister(self.store)
        return register

    def cpt_settings(self) -> Dict:
        """The project's CPT processing settings, defaults filled."""
        from ..geotech import cpt as cpt_mod
        try:
            return cpt_mod.settings(self.store.cpt_settings())
        except Exception:
            log_exception("Burial Planner: CPT settings could not be read",
                          level=logging.DEBUG)
            return cpt_mod.settings()

    def save_cpt_settings(self, values: Dict) -> bool:
        ok, _ = self._store_write("save the CPT settings", self.store.save_cpt_settings, values)
        if ok:
            self.cptsChanged.emit()
        return ok

    def cpt_view(self) -> Dict:
        """This plan's CPT display: traces on/off, channel, placement limits."""
        try:
            stored = self._display_settings().get("cpt") or {}
        except (TypeError, ValueError, AttributeError):
            stored = {}
        view = dict(self.CPT_VIEW_DEFAULTS)
        if isinstance(stored, dict):
            view.update({k: v for k, v in stored.items() if k in view})
        return view

    def save_cpt_view(self, updates: Dict, reason: str = "CPT display") -> bool:
        if not self.plan:
            return False
        view = self.cpt_view()
        view.update(updates)
        if self.update_gen_params({"cpt": view}, reason=reason, stale=False):
            self.cptsChanged.emit()
            return True
        return False

    def save_cpt_campaign(self, campaign: Dict, cpts: List[Dict],
                          readings: Dict[str, Dict]) -> Optional[str]:
        """Store one CPT import (replacing it when it exists) in one
        transaction, then rewrite the CPT locations layer. Not plan history:
        CPTs are shared by every plan, like the numeric datasets."""
        try:
            self.store.ensure_created()
        except Exception as exc:
            self.storeError.emit(f"Could not create the Burial Planner GeoPackage:\n{exc}")
            return None
        ok, campaign_id = self._store_transaction(
            "save the CPTs", lambda: self.store.save_cpt_campaign(campaign, cpts, readings))
        if not ok:
            return None
        self._after_cpts_changed()
        return campaign_id

    def delete_cpt_campaign(self, campaign_id: str) -> bool:
        ok, _ = self._store_transaction(
            "remove the CPTs", lambda: self.store.delete_cpt_campaign(campaign_id))
        if ok:
            self._after_cpts_changed()
        return ok

    def write_cpt_layer(self) -> bool:
        """Rewrite the CPT locations layer from the register (after commits:
        the layer writer cannot run inside the registry transaction)."""
        from . import cpt_register, cpt_reports
        ok, _ = self._store_write(
            "write the CPT locations layer",
            lambda: cpt_register.write_layer(self.store, self.store.list_cpt_campaigns(),
                                             cpt_reports.display_headers(self.store.list_cpts(),
                                                 self.store.read_table(schema.TABLE_CPT_REPORT)).values()))
        if ok:
            try:
                from . import map_layers
                layer = map_layers.find_layer(QgsProject.instance(), self.store.gpkg_path,
                                              schema.CPT_LAYER_NAME)
                if layer is not None:
                    layer.dataProvider().reloadData()
                    layer.updateExtents()
                    layer.triggerRepaint()
            except Exception:
                log_exception("Burial Planner: the CPT locations layer was not reloaded",
                              level=logging.DEBUG)
        return ok

    def _after_cpts_changed(self) -> None:
        self.write_cpt_layer()
        self.cpts.invalidate()
        self.cptsChanged.emit()

    def save_cpt_reports(self, original, updated):
        """Commit a reviewed set of report links without rewriting any AGS records."""
        if original == updated:
            return True
        try:
            self.store.ensure_created()
        except Exception as exc:
            self.storeError.emit(str(exc))
            return False

        def write():
            current = {r["report_id"]: r for r in self.store.read_table(schema.TABLE_CPT_REPORT)}
            if current != original:
                raise ValueError("The report mappings changed elsewhere. Reopen the report list to review them.")
            chosen = {r["ags_id"] for key, r in updated.items() if r.get("ags_id")
                      and r["ags_id"] != original.get(key, {}).get("ags_id")}
            if chosen and chosen - {c["cpt_id"] for c in self.store.list_cpts()}:
                raise ValueError("A selected AGS test was removed. Reopen the report list to review that match.")
            if self.store._sql() is None:
                self.store.write_table(schema.TABLE_CPT_REPORT, list(updated.values()))
                return
            self.store.upsert_rows(schema.TABLE_CPT_REPORT, [r for key, r in updated.items()
                                   if original.get(key) != r])
            self.store.delete_rows(schema.TABLE_CPT_REPORT, list(original.keys() - updated.keys()))

        ok, _ = self._store_transaction("save CPT report mappings", write)
        if ok:
            self._after_cpts_changed()
        return ok

    # -- BAS register --------------------------------------------------------
    def _load_bas_rows(self) -> None:
        from . import bas_model

        self.bas_rows = [bas_model.decode_row(r)
                         for r in self.store.list_bas_rows(self.plan_id)]

    def bas_meta(self) -> Dict:
        """Column list + provenance stored in ``params_json["bas"]``."""
        meta = self._display_settings().get("bas")
        return dict(meta) if isinstance(meta, dict) else {}

    def bas_columns(self) -> List[Dict]:
        from . import bas_model

        return bas_model.normalise_columns(self.bas_meta().get("columns"))

    def profile_guides(self):
        settings = self._display_settings() if self.plan else {}
        config = settings.get("profile_guides")
        extra = settings.get("profile_bas_display")
        result = dict(config) if isinstance(config, dict) else {}
        if isinstance(extra, dict):
            result.update({k: extra[k] for k in ("surface_class", "bas_target") if k in extra})
        return result

    def section_note_columns(self):
        return section_notes.names_from_settings(self._display_settings())

    def save_bas(self, rows: List[Dict], columns: Optional[List[Dict]] = None,
                 action: str = change_log.ACTION_EDIT_BAS, reason: str = "",
                 meta_updates: Optional[Dict] = None, expected_basis=None,
                 expected_rows=None, expected_columns=None) -> bool:
        """One logged replacement of the BAS rows; ``columns`` (when given)
        and ``meta_updates`` patch ``params_json["bas"]`` without marking
        the plan stale (the register does not feed generation)."""
        if not self.plan:
            return False
        from . import bas_model

        ordered = [bas_model.encode_row(r) for r in bas_model.sort_rows(rows)]
        for row in ordered:
            row["plan_id"] = self.plan_id
            if not row.get("row_id"):
                row["row_id"] = schema.new_id()

        def write():
            self._check_edit_basis(expected_basis)
            before = {schema.TABLE_BAS_ROW: self.store.list_bas_rows(self.plan_id)}
            if expected_rows is not None and [bas_model.decode_row(r) for r in before[schema.TABLE_BAS_ROW]] != expected_rows:
                raise _DraftChanged("The saved BAS rows changed after editing began. Export your draft and reload the plan.")
            after = {schema.TABLE_BAS_ROW: ordered}
            updated_plan = None
            if columns is not None or meta_updates or expected_columns is not None:
                plan = self.store.get_plan(self.plan_id)
                if not plan:
                    raise ValueError("The plan was removed before the BAS register could be saved.")
                try:
                    params = json.loads(plan.get("params_json") or "{}")
                except (TypeError, ValueError):
                    params = {}
                if not isinstance(params, dict):
                    params = {}
                meta = dict(params["bas"]) if isinstance(params.get("bas"), dict) else {}
                if expected_columns is not None and bas_model.normalise_columns(meta.get("columns") or []) != expected_columns:
                    raise _DraftChanged("The saved BAS columns changed after editing began. Export your draft and reload the plan.")
                if columns is not None:
                    meta["columns"] = bas_model.normalise_columns(columns)
                meta.update(meta_updates or {})
                if (columns is not None or meta_updates) and meta != params.get("bas"):
                    params["bas"] = meta
                    updated_plan = dict(plan, params_json=json.dumps(params))
                    self.store.save_plan(updated_plan)
                    before[schema.TABLE_PLAN] = [plan]
                    after[schema.TABLE_PLAN] = [updated_plan]
            self.store.save_bas_rows(self.plan_id, ordered)
            self.store.append_change(self.plan_id, action, "", before=before, after=after, reason=reason)
            return updated_plan

        ok, updated_plan = self._store_transaction("save the BAS register", write)
        if not ok:
            return False
        self._load_bas_rows()
        if updated_plan is not None:
            self.plan = updated_plan
            if self.path_result:
                self.refresh_path_layers()
                self.pathsChanged.emit()
            self.planChanged.emit()
        self.refresh_layers(parts=("bas",))
        self.basChanged.emit()
        self.logChanged.emit()
        return True

    def save_bas_columns(self, columns: List[Dict], reason: str = "") -> bool:
        """Column list only (labels/kinds/order); values keep their keys."""
        from . import bas_model

        meta = self.bas_meta()
        meta["columns"] = bas_model.normalise_columns(columns)
        if not self.update_gen_params({"bas": meta}, reason=reason or "BAS columns",
                                      stale=False):
            return False
        self.refresh_layers(parts=("bas",))  # the layer's field set follows
        self.basChanged.emit()
        return True

    def ground_meta(self) -> Dict:
        """Import provenance / KP map stored in ``params_json``."""
        try:
            stored = json.loads(self.plan.get("params_json") or "{}")
        except (TypeError, ValueError):
            return {}
        meta = stored.get("ground_model") if isinstance(stored, dict) else None
        return meta if isinstance(meta, dict) else {}

    # -- risk profile --------------------------------------------------------
    def save_risk_checks(self, checks: List[Dict], target_id: str = "",
                         action: str = change_log.ACTION_EDIT_RISK_CHECK) -> bool:
        before_checks = self.store.list_risk_checks(self.plan_id)

        def write() -> None:
            self.store.save_risk_checks(self.plan_id, checks)
            self.risk_checks = self.store.list_risk_checks(self.plan_id)
            self.store.append_change(
                self.plan_id, action, target_id,
                before={schema.TABLE_RISK_CHECK: before_checks},
                after={schema.TABLE_RISK_CHECK: [dict(c) for c in self.risk_checks]})

        ok, _ = self._store_transaction("save the risk checks", write)
        if not ok:
            return False
        self.riskChanged.emit()
        self.logChanged.emit()
        return True

    def delete_risk_check(self, check_id: str) -> bool:
        """Delete one check and its scanned hazards atomically.

        One transaction and one change-log entry covering both tables (the
        events+sections pattern), so a failure can never leave orphan
        hazards rendered as "manual" and rollback restores both at once.
        """
        wanted = str(check_id or "")
        checks = [dict(c) for c in self.risk_checks
                  if str(c.get("check_id") or "") != wanted]
        if len(checks) == len(self.risk_checks):
            return False
        hazards = [dict(h) for h in self.hazards
                   if str(h.get("check_id") or "") != wanted]
        before = {
            schema.TABLE_RISK_CHECK: [dict(c) for c in self.risk_checks],
            schema.TABLE_HAZARD: [dict(h) for h in self.hazards],
        }

        def write() -> None:
            self.store.save_risk_checks(self.plan_id, checks)
            self.risk_checks = self.store.list_risk_checks(self.plan_id)
            self.store.save_hazards(self.plan_id, risk.sort_hazards(hazards, self.risk_scale()))
            self.hazards = self.store.list_hazards(self.plan_id)
            self.store.append_change(
                self.plan_id, change_log.ACTION_DELETE_RISK_CHECK, wanted,
                before=before,
                after={
                    schema.TABLE_RISK_CHECK: [dict(c) for c in self.risk_checks],
                    schema.TABLE_HAZARD: [dict(h) for h in self.hazards],
                })

        ok, _ = self._store_transaction("delete the risk check", write)
        if not ok:
            return False
        self.refresh_layers(parts=("hazards",))
        self.riskChanged.emit()
        self.logChanged.emit()
        return True

    def _write_hazards(self, action: str, target_id: str,
                       new_hazards: List[Dict], reason: str = "") -> bool:
        """One logged, store-written hazard mutation (atomic in SQL mode)."""
        before = {schema.TABLE_HAZARD: [dict(h) for h in self.hazards]}

        def write() -> None:
            self.store.save_hazards(self.plan_id,
                                    risk.sort_hazards(new_hazards, self.risk_scale()))
            self.hazards = self.store.list_hazards(self.plan_id)
            self.store.append_change(
                self.plan_id, action, target_id, before=before,
                after={schema.TABLE_HAZARD: [dict(h) for h in self.hazards]},
                reason=reason)

        ok, _ = self._store_transaction("save the hazards", write)
        if not ok:
            return False
        self.refresh_layers(parts=("hazards",))
        self.riskChanged.emit()
        self.logChanged.emit()
        return True

    def apply_risk_scan(self, auto_hazards: List[Dict],
                        check_ids: Optional[List[str]] = None) -> bool:
        """Replace scanned hazards with the fresh results, carrying the
        user's review (status/notes/user-set risk) over by feature identity.

        ``check_ids`` limits the replacement to those checks (a single-check
        run must not wipe other checks' findings); manual hazards always
        survive.
        """
        wanted = set(check_ids or [])

        def replaced(hazard: Dict) -> bool:
            if (hazard.get("source") or "") == schema.HAZARD_SOURCE_MANUAL:
                return False
            return not wanted or str(hazard.get("check_id") or "") in wanted

        kept = [dict(h) for h in self.hazards if not replaced(h)]
        previous = [h for h in self.hazards if replaced(h)]
        merged = kept + risk.carry_over_hazards(auto_hazards, previous)
        return self._write_hazards(change_log.ACTION_RISK_SCAN,
                                   ",".join(sorted(wanted)) or "all", merged)

    def add_manual_hazard(self, kp: float, end_kp: Optional[float],
                          label: str, risk_level: str, notes: str = "") -> bool:
        lo, hi = self._scope_bounds()
        lo, hi = min(lo, hi), max(lo, hi)
        end = float(kp) if end_kp is None else float(end_kp)
        if not (lo - 1e-9 <= float(kp) <= end <= hi + 1e-9):
            raise ValueError(
                f"Enter the hazard KP or an increasing range inside the plan scope "
                f"KP {schema.format_kp(lo)}-{schema.format_kp(hi)}.")
        row = risk.new_hazard_row(
            self.plan_id, "", f"manual-{schema.new_id()[:8]}", label,
            float(kp), float(end_kp) if end_kp is not None else None,
            0.0, False, None, None, None, "",
            source=schema.HAZARD_SOURCE_MANUAL, notes=notes)
        if self.route is not None:
            point = self.route.point_at_kp(float(kp), clamp=True)
            if point is not None:
                row["lat"], row["lon"] = point.y(), point.x()
        row["risk"] = risk_level or ""
        row["risk_source"] = schema.RISK_SOURCE_USER
        return self._write_hazards(change_log.ACTION_ADD_HAZARD,
                                   row["hazard_id"],
                                   [dict(h) for h in self.hazards] + [row])

    def update_hazards(self, hazard_ids: List[str], updates: Dict,
                       action: str = change_log.ACTION_EDIT_HAZARD) -> bool:
        wanted = {str(h) for h in hazard_ids if h}
        if not wanted:
            return False
        changed = False
        restoring = updates.get("risk_source") == schema.RISK_SOURCE_AUTO and "risk" not in updates
        rows = []
        for hazard in self.hazards:
            row = dict(hazard)
            if str(row.get("hazard_id") or "") in wanted and (not restoring or row.get("check_id")):
                if restoring:
                    row["risk"] = row.get("auto_risk") or ""
                elif "risk" in updates:
                    row["risk_source"] = schema.RISK_SOURCE_USER
                row.update(updates)
                changed = changed or row != hazard
            rows.append(row)
        if not changed:
            return False
        return self._write_hazards(action, ",".join(sorted(wanted)), rows)

    def delete_hazards(self, hazard_ids: List[str]) -> bool:
        wanted = {str(h) for h in hazard_ids if h}
        remaining = [dict(h) for h in self.hazards
                     if str(h.get("hazard_id") or "") not in wanted]
        if len(remaining) == len(self.hazards):
            return False
        return self._write_hazards(change_log.ACTION_DELETE_HAZARD,
                                   ",".join(sorted(wanted)), remaining)

    # -- events --------------------------------------------------------------
    def _scope_bounds(self) -> Tuple[float, float]:
        return (float(self.plan.get("scope_start_kp") or 0.0),
                float(self.plan.get("scope_end_kp") or 0.0))

    def _write_events_and_sections(self, action: str, target_id: str,
                                   new_events: List[Dict], reason: str,
                                   note_specs: Optional[List[Tuple[
                                       float, Callable[[str], str]]]] = None,
                                   dismiss: Optional[List[Tuple]] = None,
                                   section_patch: Optional[Callable[
                                       [List[Dict]], Dict[str, Dict]]] = None
                                   ) -> bool:
        """One logged, store-written event mutation + derived section rebuild.

        Events, sections and the change-log entry commit together (one
        transaction in SQL mode) so a failure can never leave events moved
        with sections still describing the old boundaries.

        ``note_specs`` are ``(kp, apply)`` pairs: after the sections are
        re-derived, ``apply(existing_notes)`` rewrites the Notes of every
        section containing that KP — the mechanism behind the automatic
        audit notes in the Plan Builder Notes columns. A KP sitting exactly
        on a boundary annotates both adjacent sections.

        ``dismiss`` lists no-data KP ranges to remove from the plan's
        Insufficient Information context in the same edit, as
        ``(start, end)`` pairs (resolve as skip) or ``(start, end, kind)``
        entries (kind ``skip`` or ``burial``): the resolution context, the
        plan's persisted resolution list (``params_json``) and the active
        generation's stored context all update together, so the resolved
        range keeps its skip/burial state after reopening the plan and
        across later Generate runs, and the change-log entry rolls all of
        it back.

        ``section_patch(new_sections) -> {section_id: updates}`` sets fields
        on the re-derived sections before they are saved (plan import uses
        it to stamp per-section tools and notes in the same logged edit).
        """
        before = {
            schema.TABLE_EVENT: [dict(e) for e in self.events],
            schema.TABLE_SECTION: [dict(s) for s in self.sections],
        }
        dismiss_entries = generation.resolution_entries(dismiss)
        dismiss_intervals = [Interval(a, b) for a, b, _k in dismiss_entries]
        plan_before: Optional[Dict] = None
        gen_before: Optional[Dict] = None
        gen_after: Optional[Dict] = None
        old_insufficient: Optional[List[Interval]] = None
        if dismiss_intervals:
            plan_before = dict(self.plan)
            gen_before = self.store.active_generation(self.plan_id)
            old_insufficient = list(self.context.insufficient)
            self.context.insufficient = eng.subtract_intervals(
                self.context.insufficient, dismiss_intervals)
            before[schema.TABLE_PLAN] = [dict(plan_before)]
            if gen_before:
                before[schema.TABLE_GENERATION] = [dict(gen_before)]
            # Persist the resolution for future Generate runs — before the
            # section rebuild, which reads it to tag the resulting
            # sections. New entries are appended so they override earlier
            # overlapping ones (latest decision wins).
            try:
                stored = json.loads(self.plan.get("params_json") or "{}")
            except (TypeError, ValueError):
                stored = {}
            if not isinstance(stored, dict):
                stored = {}
            entries = generation.resolution_entries(
                stored.get("dismissed_insufficient"))
            entries.extend(dismiss_entries)
            stored["dismissed_insufficient"] = \
                generation.normalise_resolutions(entries)
            self.plan["params_json"] = json.dumps(stored)
        new_events = ev.sort_events(new_events, self.direction)
        new_sections = self._derive_sections(new_events)
        tol = 1e-6
        for kp, apply_fn in note_specs or []:
            for section in new_sections:
                try:
                    lo = float(section.get("start_kp"))
                    hi = float(section.get("end_kp"))
                except (TypeError, ValueError):
                    continue
                if lo - tol <= float(kp) <= hi + tol:
                    section["notes"] = apply_fn(section.get("notes") or "")
        if section_patch is not None:
            patches = section_patch(new_sections) or {}
            for section in new_sections:
                updates = patches.get(str(section.get("section_id") or ""))
                if updates:
                    if "notes" in updates:
                        updates = dict(updates, notes=section_notes.replace_manual(
                            section.get("notes") or "", updates["notes"] or ""))
                    section.update(self._normalised_section_updates(updates))

        if dismiss_intervals:
            if gen_before:
                # Keep the active generation's stored context (and headline
                # lengths) in step with the re-derived sections, or the plan
                # would regrow the II section when reopened.
                try:
                    summary = json.loads(gen_before.get("summary_json") or "{}")
                except (TypeError, ValueError):
                    summary = {}
                if not isinstance(summary, dict):
                    summary = {}
                context = summary.get("context")
                if not isinstance(context, dict):
                    context = {}
                context["insufficient"] = [
                    [iv.start_km, iv.end_km]
                    for iv in self.context.insufficient]
                summary["context"] = context
                summary["burial_km"] = round(sum(
                    float(s.get("length_km") or 0.0) for s in new_sections
                    if s.get("kind") == schema.SECTION_BURIAL), 6)
                scope_km = float(summary.get("scope_km") or 0.0)
                if scope_km > 0:
                    summary["burial_pct"] = round(
                        100.0 * summary["burial_km"] / scope_km, 2)
                summary["skip_km"] = round(sum(
                    float(s.get("length_km") or 0.0) for s in new_sections
                    if s.get("kind") == schema.SECTION_SKIP), 6)
                summary["insufficient_km"] = round(sum(
                    float(s.get("length_km") or 0.0) for s in new_sections
                    if s.get("kind") == schema.SECTION_INSUFFICIENT), 6)
                summary["section_count"] = len(new_sections)
                gen_after = dict(gen_before)
                gen_after["summary_json"] = json.dumps(summary)

        def write():
            self._current_header(plan_before or self.plan, allow_text_edits=not dismiss_intervals)
            if (self.store.list_events(self.plan_id) != before[schema.TABLE_EVENT]
                    or self.store.list_sections(self.plan_id) != before[schema.TABLE_SECTION]):
                raise _DraftChanged("The saved events or sections changed. Reload this plan before editing its boundaries.")
            if dismiss_intervals:
                self.store.save_plan(self.plan)
                if gen_after:
                    self.store.save_generation(gen_after)
            self.store.save_events(self.plan_id, new_events)
            self.store.save_sections(self.plan_id, new_sections)
            saved_events = self.store.list_events(self.plan_id)
            saved_sections = self.store.list_sections(self.plan_id)
            after = {
                schema.TABLE_EVENT: saved_events,
                schema.TABLE_SECTION: saved_sections,
            }
            if dismiss_intervals:
                after[schema.TABLE_PLAN] = [dict(self.plan)]
                if gen_after:
                    after[schema.TABLE_GENERATION] = [dict(gen_after)]
            self.store.append_change(
                self.plan_id, action, target_id, before=before,
                after=after, reason=reason)
            return saved_events, saved_sections

        ok, saved = self._store_transaction("save the events and sections", write)
        if not ok:
            if dismiss_intervals:
                # Roll the in-memory curation back with the failed write.
                if old_insufficient is not None:
                    self.context.insufficient = old_insufficient
                if plan_before is not None:
                    self.plan = plan_before
            return False
        self.events, self.sections = saved
        self.refresh_layers(parts=("sections", "events"))
        self.eventsChanged.emit()
        self.sectionsChanged.emit()
        self.logChanged.emit()
        if dismiss_intervals:
            self.planChanged.emit()
        return True

    def _derive_sections(self, events: List[Dict]) -> List[Dict]:
        params = self.gen_params(self._active_params() or None)
        rule_names = {str(r.get("rule_id")): (r.get("name") or "") for r in self.rules}
        # Resolved no-data ranges come from the *plan* params (live
        # curation), not the active generation's snapshot, which predates
        # any resolutions made since that run.
        live_params = self.gen_params()
        dismissed = generation.dismissed_intervals(live_params)
        resolved_burial = generation.resolved_intervals(
            live_params, generation.RESOLVE_BURIAL)
        return generation.build_sections(
            events, params, self.context.excluded, self.context.screening,
            self.context.influence, self.context.insufficient,
            self.context.dropped_short, rule_names,
            previous_sections=self.sections, plan_id=self.plan_id,
            # Interactive edits move boundaries deliberately; the adjacent
            # sections' notes/conclusions/tools must survive the rebuild.
            carry_by_overlap=True, dismissed=dismissed,
            resolved_burial=resolved_burial)

    def _active_params(self) -> Dict:
        active = self.store.active_generation(self.plan_id)
        if not active:
            return {}
        try:
            return json.loads(active.get("params_json") or "{}")
        except (ValueError, TypeError):
            return {}

    def add_event(self, kp: float, event_type: str, note: str = "",
                  reason: str = "", source: str = schema.EVENT_SOURCE_MANUAL) -> Optional[str]:
        lo, hi = self._scope_bounds()
        event = {
            "event_id": schema.new_id(),
            "plan_id": self.plan_id,
            "generation_id": "",
            "seq": 0,
            "event_type": event_type,
            "kp": float(kp),
            "end_kp": None,
            "source": source,
            "status": schema.EVENT_STATUS_CANDIDATE,
            "locked": 0,
            "notes": note,
        }
        self._stamp_position(event)
        candidate = [dict(e) for e in self.events] + [event]
        result = ev.validate_events(candidate, lo, hi, self.direction, self.method)
        if result.errors:
            raise ValueError(result.errors[0])
        if self._write_events_and_sections(change_log.ACTION_ADD_EVENT,
                                           event["event_id"], candidate, reason):
            return event["event_id"]
        return None

    def move_event(self, event_id: str, new_kp: float, reason: str = "") -> bool:
        target = next((event for event in self.events
                       if event.get("event_id") == event_id), None)
        if target is None:
            raise ValueError("Event not found.")
        if int(target.get("locked") or 0):
            raise ValueError("Unlock the event before moving it.")
        lo, hi = self._scope_bounds()
        message = ev.check_move(self.events, event_id, new_kp, lo, hi,
                                self.direction, self.method)
        if message:
            raise ValueError(message)
        old_kp = float(target.get("kp") or 0.0)
        labels = self.event_labels()
        label = labels.get(event_id) or ev.event_label(
            target.get("event_type") or "", self.label_method)
        # A tool transition (END + START at one KP) moves as one boundary.
        partner = ev.transition_partner(self.events, event_id)
        if partner is not None and int(partner.get("locked") or 0):
            raise ValueError("This boundary is a tool transition and its partner "
                             "event is locked — unlock it first.")
        partner_id = partner.get("event_id") if partner is not None else None
        # "moved" is the confirmation dialog's fallback, not a real reason.
        note_reason = "" if reason in ("", "moved") else reason
        moved = []
        for event in self.events:
            copy = dict(event)
            if copy.get("event_id") and copy.get("event_id") in (event_id, partner_id):
                copy["kp"] = float(new_kp)
                copy["notes"] = ev.upsert_move_note(
                    copy.get("notes") or "",
                    labels.get(copy.get("event_id")) or label, old_kp, new_kp,
                    note_reason)
                self._stamp_position(copy)
            moved.append(copy)
        # The new KP sits exactly on the shared boundary, so this annotates
        # both adjacent sections; move chains coalesce into one note.
        note_specs = [(float(new_kp),
                       lambda existing: ev.upsert_move_note(
                           existing, label, old_kp, new_kp, note_reason))]
        return self._write_events_and_sections(change_log.ACTION_MOVE_EVENT,
                                               event_id, moved, reason,
                                               note_specs)

    def delete_event(self, event_id: str, reason: str = "") -> bool:
        return self.delete_events([event_id], reason)

    def delete_events(self, event_ids: List[str], reason: str = "") -> bool:
        """Delete a valid event selection atomically as one undoable edit."""
        wanted = {str(event_id) for event_id in event_ids if event_id}
        locked = [event for event in self.events
                  if str(event.get("event_id") or "") in wanted
                  and int(event.get("locked") or 0)]
        if locked:
            raise ValueError("Locked events cannot be deleted — unlock them first.")
        remaining = [dict(event) for event in self.events
                     if str(event.get("event_id") or "") not in wanted]
        lo, hi = self._scope_bounds()
        result = ev.validate_events(
            remaining, lo, hi, self.direction, self.method)
        if result.errors:
            raise ValueError(result.errors[0])
        note_specs = []
        for event in self.events:
            if str(event.get("event_id") or "") not in wanted:
                continue
            kp = float(event.get("kp") or 0.0)
            text = ev.audit_note(
                f"{ev.event_label(event.get('event_type') or '', self.method)}"
                f" at KP {schema.format_kp(kp)} deleted", reason)
            note_specs.append(
                (kp, lambda existing, t=text: ev.append_note(existing, t)))
        return self._write_events_and_sections(change_log.ACTION_DELETE_EVENT,
                                               ",".join(sorted(wanted)),
                                               remaining, reason, note_specs)

    def set_event_status(self, event_ids: List[str], status: str,
                         action: str = change_log.ACTION_CONFIRM_EVENT) -> bool:
        wanted = set(event_ids)
        updated = []
        for event in self.events:
            copy = dict(event)
            if copy.get("event_id") in wanted:
                copy["status"] = status
            updated.append(copy)
        return self._write_events_and_sections(
            action, ",".join(sorted(wanted)), updated, "")

    def set_event_notes(self, event_id: str, notes: str) -> bool:
        updated = []
        for event in self.events:
            copy = dict(event)
            if copy.get("event_id") == event_id:
                copy["notes"] = section_notes.replace_manual(event.get("notes") or "", notes or "")
            updated.append(copy)
        return self._write_events_and_sections(
            change_log.ACTION_EDIT_EVENT, event_id, updated, "notes edit")

    def set_event_locked(self, event_ids: List[str], locked: bool) -> bool:
        wanted = set(event_ids)
        updated = []
        for event in self.events:
            copy = dict(event)
            if copy.get("event_id") in wanted:
                copy["locked"] = 1 if locked else 0
            updated.append(copy)
        return self._write_events_and_sections(
            change_log.ACTION_LOCK_EVENT, ",".join(sorted(wanted)), updated, "")

    def import_events(self, imported: List[Dict], label: str,
                      client_proposal: bool = False) -> bool:
        lo, hi = self._scope_bounds()
        prepared = []
        for event in imported:
            copy = dict(event)
            copy["plan_id"] = self.plan_id
            if label == "kp_ranges" and self.direction < 0:
                # KP-range rows become START at the low KP; in a plan laid
                # against KP the start is the high end.
                copy["event_type"] = (schema.EVENT_BURIAL_END
                                      if copy.get("event_type") == schema.EVENT_BURIAL_START
                                      else schema.EVENT_BURIAL_START)
            if client_proposal:
                copy["source"] = schema.EVENT_SOURCE_CLIENT
            self._stamp_position(copy)
            prepared.append(copy)
        candidate = [dict(e) for e in self.events] + prepared
        result = ev.validate_events(candidate, lo, hi, self.direction, self.method)
        if result.errors:
            raise ValueError(result.errors[0])
        return self._write_events_and_sections(
            change_log.ACTION_IMPORT, label, candidate,
            "client proposal" if client_proposal else "")

    def import_plan(self, new_events: List[Dict], label: str,
                    section_patch: Optional[Callable[[List[Dict]], Dict[str, Dict]]] = None,
                    reason: str = "") -> bool:
        """Replace the plan's events with ``new_events`` as one undoable import.

        Unlike :meth:`import_events` (which appends), the caller supplies the
        complete event list — the import wizard builds it for both *replace*
        and *overlay* modes. ``section_patch`` stamps tools/notes on the
        derived sections in the same change-log entry.
        """
        lo, hi = self._scope_bounds()
        prepared = []
        for event in new_events:
            copy = dict(event)
            copy["plan_id"] = self.plan_id
            if copy.get("lat") is None or copy.get("lon") is None:
                self._stamp_position(copy)
            prepared.append(copy)
        result = ev.validate_events(prepared, lo, hi, self.direction, self.method)
        if result.errors:
            raise ValueError(result.errors[0])
        return self._write_events_and_sections(
            change_log.ACTION_IMPORT, label, prepared, reason,
            section_patch=section_patch)

    # -- section operations --------------------------------------------------
    def _normalised_section_updates(self, updates: Dict) -> Dict:
        """Apply the per-section tool invariant to an update dict."""
        if "tool_id" not in updates:
            return updates
        # Model-level invariant for every writer (combo, import, bulk
        # edit): changing the tool clears a configuration that belonged
        # to the previous tool and stamps the section method with the
        # tool's type ("" = inherit the plan default/method).
        updates = dict(updates)
        tool = tools.tool_by_id(self.tools, updates.get("tool_id") or "")
        updates.setdefault("tool_config_id", "")
        updates["method"] = schema.normalise_method(
            (tool or {}).get("tool_type") or "")
        return updates

    def update_section(self, section_id: str, updates: Dict,
                       action: str = change_log.ACTION_SET_CONCLUSION) -> bool:
        original = next((s for s in self.sections if s.get("section_id") == section_id), None)
        if original is None:
            return False
        updates = self._normalised_section_updates(updates)
        if "notes" in updates:
            updates = dict(updates, notes=section_notes.replace_manual(original.get("notes") or "", updates["notes"] or ""))

        def write():
            self._current_header(self.plan, allow_text_edits=True)
            current = next((s for s in self.store.list_sections(self.plan_id)
                            if s["section_id"] == section_id), None)
            if current != original:
                raise _DraftChanged("The saved section changed. Reload this plan before editing the section.")
            updated = dict(current, **updates)
            self.store.upsert_rows(schema.TABLE_SECTION, [updated])
            self.store.append_change(
                self.plan_id, action, section_id,
                before={schema.TABLE_SECTION: [current]},
                after={schema.TABLE_SECTION: [updated]})
            return self.store.list_sections(self.plan_id)

        ok, saved = self._store_transaction("save the section", write)
        if not ok:
            return False
        self.sections = saved
        self.refresh_layers(parts=("sections",))
        self.sectionsChanged.emit()
        self.logChanged.emit()
        return True

    def assign_skip_handling(self, transit_max_km: float,
                             overwrite: bool = False) -> int:
        """Auto-assign skip handling by length as one undoable edit.

        Skips ≤ ``transit_max_km`` become mid-water transits, longer skips
        recover-to-deck; only TBC skips change unless ``overwrite``.
        Returns the number of skips changed (-1 when the store write failed).
        """
        if not self.plan:
            return 0
        updated, changed = generation.assign_skip_handling(
            self.sections, transit_max_km, overwrite)
        if not changed:
            return 0
        before = {schema.TABLE_SECTION: [dict(s) for s in self.sections]}

        def write() -> None:
            self.store.save_sections(self.plan_id, updated)
            self.sections = self.store.list_sections(self.plan_id)
            self.store.append_change(
                self.plan_id, change_log.ACTION_EDIT_SECTION,
                "skip_handling_auto", before=before,
                after={schema.TABLE_SECTION: [dict(s) for s in self.sections]},
                reason=f"auto-assign skip handling (mid-water transit ≤ "
                       f"{float(transit_max_km):g} km)")

        ok, _ = self._store_transaction("save the sections", write)
        if not ok:
            return -1
        self.refresh_layers(parts=("sections",))
        self.sectionsChanged.emit()
        self.logChanged.emit()
        return changed

    def insert_opposite_section(self, section_id: str, start_kp: float,
                                end_kp: float, reason: str = "") -> bool:
        """Insert a skip inside burial, or burial inside a skip."""
        section = next((s for s in self.sections
                        if s.get("section_id") == section_id), None)
        if section is None:
            raise ValueError("Section not found.")
        section_start = float(section.get("start_kp") or 0.0)
        section_end = float(section.get("end_kp") or 0.0)
        lo, hi = sorted((float(start_kp), float(end_kp)))
        if not (section_start < lo < hi < section_end):
            raise ValueError(
                "The inserted start and end KPs must lie inside the selected section.")
        specs = ev.opposite_section_boundary_specs(
            section.get("kind") or "", lo, hi, self.direction)
        added = []
        for event_type, kp in specs:
            event = {
                "event_id": schema.new_id(), "plan_id": self.plan_id,
                "generation_id": "", "seq": 0, "event_type": event_type,
                "kp": float(kp), "end_kp": None,
                "source": schema.EVENT_SOURCE_MANUAL,
                "status": schema.EVENT_STATUS_CANDIDATE, "locked": 0, "notes": "",
            }
            self._stamp_position(event)
            added.append(event)
        candidate = [dict(e) for e in self.events] + added
        scope_lo, scope_hi = self._scope_bounds()
        result = ev.validate_events(
            candidate, scope_lo, scope_hi, self.direction, self.method)
        if result.errors:
            raise ValueError(result.errors[0])
        inserted_kind = (schema.SECTION_SKIP
                         if section.get("kind") == schema.SECTION_BURIAL
                         else schema.SECTION_BURIAL)
        text = ev.audit_note(
            f"{schema.section_kind_label(inserted_kind, self.method)} KP "
            f"{schema.format_kp(lo)} to {schema.format_kp(hi)} inserted in "
            f"{schema.section_kind_label(section.get('kind'), self.method)} KP "
            f"{schema.format_kp(section_start)} to {schema.format_kp(section_end)}", reason)
        note_specs = [(mid, lambda existing: ev.append_note(existing, text)) for mid in
                      ((section_start + lo) / 2, (lo + hi) / 2, (hi + section_end) / 2)]
        return self._write_events_and_sections(
            change_log.ACTION_INSERT_SECTION, section_id, candidate, reason,
            note_specs)

    def split_section_at(self, section_id: str, kp: float, reason: str = "") -> bool:
        """Compatibility helper: insert a visible 1 m opposite-kind range."""
        section = next((s for s in self.sections
                        if s.get("section_id") == section_id), None)
        if section is None:
            raise ValueError("Section not found.")
        start = float(section.get("start_kp") or 0.0)
        end = float(section.get("end_kp") or 0.0)
        if not (start + 0.0005 < kp < end - 0.0005):
            raise ValueError("The split KP must lie inside the section.")
        return self.insert_opposite_section(
            section_id, float(kp) - 0.0005, float(kp) + 0.0005, reason)

    def merge_sections(self, section_ids: List[str], reason: str = "") -> bool:
        """Merge selected burial sections or selected skips.

        Insufficient Information sections merge only when explicitly part
        of the selection: their no-data ranges are dismissed (persistently —
        see ``_write_events_and_sections``) so the merged neighbour extends
        across them.
        """
        remaining, _removed, kind, dismissed, moved = ev.merge_section_events(
            self.events, self.sections, section_ids, self.method)
        for event in moved:
            # A boundary event extended across an edge II range: its lat/
            # lon/depth are derived from the KP and must follow the move.
            self._stamp_position(event)
        lo, hi = self._scope_bounds()
        result = ev.validate_events(
            remaining, lo, hi, self.direction, self.method)
        if result.errors:
            raise ValueError(result.errors[0])
        wanted = {str(section_id) for section_id in section_ids if section_id}
        selected = [s for s in self.sections
                    if str(s.get("section_id") or "") in wanted]
        span_lo = min(float(s.get("start_kp") or 0.0) for s in selected)
        span_hi = max(float(s.get("end_kp") or 0.0) for s in selected)
        text = (f"{len(selected)} sections merged KP "
                f"{schema.format_kp(span_lo)}-{schema.format_kp(span_hi)}")
        if dismissed:
            ranges = ", ".join(
                f"KP {schema.format_kp(a)}-{schema.format_kp(b)}"
                for a, b in dismissed)
            text += f" (Insufficient Information dismissed {ranges})"
        audit = ev.audit_note(text, reason)
        note_specs = [((span_lo + span_hi) / 2.0,
                       lambda existing: ev.append_note(existing, audit))]
        # A range merged into a burial section is a burial resolution: the
        # engineer accepted burial across the gap, so later Generate runs
        # must keep it burial (a skip merge keeps today's skip dismissal).
        resolve_kind = (generation.RESOLVE_BURIAL
                        if kind == schema.SECTION_BURIAL
                        else generation.RESOLVE_SKIP)
        patch = None
        if kind == schema.SECTION_BURIAL:
            # Merging across a tool transition: the merged section keeps the
            # tool of the first selected burial section in travel order
            # (carry-over alone drops it when two parents overlap).
            burial = sorted((s for s in selected if s.get("kind") == schema.SECTION_BURIAL),
                            key=lambda s: float(s.get("start_kp") or 0.0),
                            reverse=self.direction < 0)
            first = burial[0] if burial else {}
            keep = {"tool_id": first.get("tool_id") or "",
                    "tool_config_id": first.get("tool_config_id") or "",
                    "method": first.get("method") or ""}
            mid = (span_lo + span_hi) / 2.0

            def patch(sections):
                return {str(s.get("section_id") or ""): dict(keep) for s in sections
                        if s.get("kind") == schema.SECTION_BURIAL
                        and float(s.get("start_kp") or 0.0) <= mid
                        <= float(s.get("end_kp") or 0.0)}
        return self._write_events_and_sections(
            change_log.ACTION_MERGE_SECTIONS, ",".join(section_ids),
            remaining, reason, note_specs,
            dismiss=[(a, b, resolve_kind) for a, b in dismissed] or None,
            section_patch=patch)

    def set_tool_for_range(self, section_id: str, start_kp: float, end_kp: float,
                           tool_id: str, tool_config_id: str = "",
                           reason: str = "") -> bool:
        """Give part of a burial section another tool (Plough → PLB → Plough).

        Inserts a tool transition (END + START at one KP, no skip) at each
        end of ``start_kp``–``end_kp`` that lies inside the section, then
        assigns ``tool_id`` to the middle piece; the outer pieces keep the
        section's tool. One undoable edit.
        """
        section = next((s for s in self.sections
                        if s.get("section_id") == section_id), None)
        if section is None:
            raise ValueError("Section not found.")
        if section.get("kind") != schema.SECTION_BURIAL:
            raise ValueError("Only burial sections carry a tool.")
        s_lo = float(section.get("start_kp") or 0.0)
        s_hi = float(section.get("end_kp") or 0.0)
        a, b = sorted((float(start_kp), float(end_kp)))
        a, b = max(a, s_lo), min(b, s_hi)
        if b - a < 0.001:
            raise ValueError("The KP range must lie inside the section and be at "
                             "least 1 m long.")
        new_events = [dict(e) for e in self.events]
        for kp in (a, b):
            if not s_lo + 0.0005 < kp < s_hi - 0.0005:
                continue
            for event_type in (schema.EVENT_BURIAL_END, schema.EVENT_BURIAL_START):
                event = {
                    "event_id": schema.new_id(), "plan_id": self.plan_id,
                    "generation_id": "", "seq": 0, "event_type": event_type,
                    "kp": round(kp, 6), "end_kp": None, "lat": None, "lon": None,
                    "depth_m": None, "source": schema.EVENT_SOURCE_MANUAL,
                    "status": schema.EVENT_STATUS_CANDIDATE, "locked": 0,
                    "notes": ""}
                self._stamp_position(event)
                new_events.append(event)
        lo, hi = self._scope_bounds()
        result = ev.validate_events(new_events, lo, hi, self.direction, self.method)
        if result.errors:
            raise ValueError(result.errors[0])
        updates = {"tool_id": tool_id or "", "tool_config_id": tool_config_id or ""}
        mid = (a + b) / 2.0

        def patch(sections):
            return {str(s.get("section_id") or ""): dict(updates) for s in sections
                    if s.get("kind") == schema.SECTION_BURIAL
                    and float(s.get("start_kp") or 0.0) <= mid
                    <= float(s.get("end_kp") or 0.0)}

        tool = tools.tool_by_id(self.tools, tool_id or "")
        text = (f"Tool {tool.get('name') if tool else 'plan default'} set for KP "
                f"{schema.format_kp(a)}-{schema.format_kp(b)}")
        audit = ev.audit_note(text, reason)
        note_specs = [(mid, lambda existing: ev.append_note(existing, audit))]
        return self._write_events_and_sections(
            change_log.ACTION_EDIT_SECTION, section_id, new_events, reason,
            note_specs, section_patch=patch)

    def preview_merge_span(self, section_ids: List[str], target_kind: str
                           ) -> ev.SpanMerge:
        """Dry run of :meth:`merge_span` (for the confirmation dialog)."""
        wanted = {str(section_id) for section_id in section_ids if section_id}
        selected = [s for s in self.sections
                    if str(s.get("section_id") or "") in wanted]
        if len(selected) != len(wanted) or not selected:
            raise ValueError("Select at least one section.")
        lo = min(float(s.get("start_kp") or 0.0) for s in selected)
        hi = max(float(s.get("end_kp") or 0.0) for s in selected)
        return ev.merge_span_events(self.events, self.sections, lo, hi,
                                    target_kind, self.direction)

    def merge_span(self, section_ids: List[str], target_kind: str,
                   reason: str = "") -> bool:
        """Merge the selection's KP hull into one burial section or skip.

        Unlike :meth:`merge_sections` (same-kind rows only, target implied)
        the target is explicit, so mixed selections and single-row
        reclassification work: intervening opposite-kind rows are absorbed,
        edge events are kept/moved/created so PLDN/PLUP alternation holds,
        and Insufficient Information rows inside are resolved as the target
        kind (persistently, like the resolve actions). One undoable change-
        log entry.
        """
        plan = self.preview_merge_span(section_ids, target_kind)
        remaining = plan.remaining
        for event in plan.moved:
            self._stamp_position(event)
        for event_type, kp in plan.specs:
            event = {
                "event_id": schema.new_id(), "plan_id": self.plan_id,
                "generation_id": "", "seq": 0, "event_type": event_type,
                "kp": float(kp), "end_kp": None,
                "source": schema.EVENT_SOURCE_MANUAL,
                "status": schema.EVENT_STATUS_CANDIDATE, "locked": 0,
                "notes": "",
            }
            self._stamp_position(event)
            remaining.append(event)
        lo, hi = self._scope_bounds()
        result = ev.validate_events(
            remaining, lo, hi, self.direction, self.method)
        if result.errors:
            raise ValueError(result.errors[0])
        span_lo, span_hi = plan.span
        kind_label = schema.section_kind_label(target_kind, self.method)
        text = (f"{len(plan.absorbed)} section(s) merged into one "
                f"{kind_label} KP {schema.format_kp(span_lo)}-"
                f"{schema.format_kp(span_hi)}")
        if plan.dismissed:
            ranges = ", ".join(
                f"KP {schema.format_kp(a)}-{schema.format_kp(b)}"
                for a, b in plan.dismissed)
            text += f" (Insufficient Information resolved as {kind_label}: {ranges})"
        audit = ev.audit_note(text, reason)
        note_specs = [((span_lo + span_hi) / 2.0,
                       lambda existing: ev.append_note(existing, audit))]
        resolve_kind = (generation.RESOLVE_BURIAL
                        if target_kind == schema.SECTION_BURIAL
                        else generation.RESOLVE_SKIP)
        return self._write_events_and_sections(
            change_log.ACTION_MERGE_SECTIONS, ",".join(section_ids),
            remaining, reason, note_specs,
            dismiss=[(a, b, resolve_kind) for a, b in plan.dismissed] or None)

    def delete_section(self, section_id: str, reason: str = "") -> bool:
        """Delete a burial section or skip outright.

        Its boundary events are removed and the neighbouring sections merge
        into one; the notes of the removed section and its neighbours are
        folded into the merged section together with an audit note naming
        the removed KP range.

        Deleting an Insufficient Information section removes no events:
        its no-data range is dismissed (persistently) and the range becomes
        a skip, coalescing with any adjacent skips.
        """
        target = next((s for s in self.sections
                       if str(s.get("section_id") or "") == str(section_id)),
                      None)
        if target is not None and \
                target.get("kind") == schema.SECTION_INSUFFICIENT:
            return self._dismiss_insufficient_section(target, reason)
        remaining, _removed, section = ev.delete_section_events(
            self.events, self.sections, section_id, self.method)
        lo, hi = self._scope_bounds()
        result = ev.validate_events(
            remaining, lo, hi, self.direction, self.method)
        if result.errors:
            raise ValueError(result.errors[0])
        start = float(section.get("start_kp") or 0.0)
        end = float(section.get("end_kp") or 0.0)
        audit = ev.audit_note(
            f"{schema.section_kind_label(section.get('kind') or '', self.method)}"
            f" KP {schema.format_kp(start)}-{schema.format_kp(end)} removed, "
            "neighbours merged", reason)
        note_specs = [((start + end) / 2, lambda existing: ev.append_note(existing, audit))]
        return self._write_events_and_sections(
            change_log.ACTION_DELETE_SECTION, section_id, remaining, reason, note_specs)

    def _dismiss_insufficient_section(self, section: Dict,
                                      reason: str = "") -> bool:
        """Dismiss one Insufficient Information section's no-data range.

        No events change: the range simply stops being reported as II and
        becomes a skip (coalescing with adjacent skips). The dismissal is
        persisted with the plan, so the range stays a skip across later
        Generate runs; the edit is one undoable change-log entry.
        """
        start = float(section.get("start_kp") or 0.0)
        end = float(section.get("end_kp") or 0.0)
        audit = ev.audit_note(
            f"Insufficient Information KP {schema.format_kp(start)}-"
            f"{schema.format_kp(end)} dismissed", reason)
        note_specs = [((start + end) / 2.0,
                       lambda existing: ev.append_note(existing, audit))]
        return self._write_events_and_sections(
            change_log.ACTION_DISMISS_INSUFFICIENT,
            str(section.get("section_id") or ""),
            [dict(e) for e in self.events], reason, note_specs,
            dismiss=[(start, end)])

    def resolve_insufficient_sections(self, section_ids: List[str],
                                      as_kind: str, reason: str = "") -> bool:
        """Resolve Insufficient Information sections as skip or burial.

        One undoable change-log entry covers every selected range. Resolving
        as skip is a (bulk) dismissal: no events change, the ranges become
        skips coalescing with their neighbours. Resolving as burial inserts
        or extends boundary events so the ranges become burial sections,
        merging with abutting burial sections; the resulting sections carry
        an ``insufficient_override`` flag because there is still no data
        there. Both resolutions persist across later Generate runs and
        reset on Generate (fresh).
        """
        wanted = {str(section_id) for section_id in section_ids if section_id}
        selected = [s for s in self.sections
                    if str(s.get("section_id") or "") in wanted]
        if len(selected) != len(wanted) or not selected:
            raise ValueError("Section not found.")
        if any(s.get("kind") != schema.SECTION_INSUFFICIENT
               for s in selected):
            raise ValueError(
                "Only Insufficient Information sections can be resolved.")
        if as_kind not in (schema.SECTION_BURIAL, schema.SECTION_SKIP):
            raise ValueError("Resolve as a burial section or a skip.")
        ranges = sorted((float(s.get("start_kp") or 0.0),
                         float(s.get("end_kp") or 0.0)) for s in selected)
        kind_label = schema.section_kind_label(as_kind, self.method)
        note_specs = []
        for start, end in ranges:
            audit = ev.audit_note(
                f"Insufficient Information KP {schema.format_kp(start)}-"
                f"{schema.format_kp(end)} resolved as {kind_label} "
                "(no data)", reason)
            note_specs.append(((start + end) / 2.0,
                               lambda existing, text=audit: ev.append_note(existing, text)))
        target = ",".join(sorted(wanted))
        if as_kind == schema.SECTION_SKIP:
            return self._write_events_and_sections(
                change_log.ACTION_DISMISS_INSUFFICIENT, target,
                [dict(e) for e in self.events], reason, note_specs,
                dismiss=[(a, b, generation.RESOLVE_SKIP)
                         for a, b in ranges])
        remaining, specs, _removed = ev.resolve_insufficient_events(
            self.events, self.sections, list(wanted), self.direction)
        for event_type, kp in specs:
            event = {
                "event_id": schema.new_id(), "plan_id": self.plan_id,
                "generation_id": "", "seq": 0, "event_type": event_type,
                "kp": float(kp), "end_kp": None,
                "source": schema.EVENT_SOURCE_MANUAL,
                "status": schema.EVENT_STATUS_CANDIDATE, "locked": 0,
                "notes": "",
            }
            self._stamp_position(event)
            remaining.append(event)
        lo, hi = self._scope_bounds()
        result = ev.validate_events(
            remaining, lo, hi, self.direction, self.method)
        if result.errors:
            raise ValueError(result.errors[0])
        return self._write_events_and_sections(
            change_log.ACTION_RESOLVE_INSUFFICIENT, target,
            remaining, reason, note_specs,
            dismiss=[(a, b, generation.RESOLVE_BURIAL) for a, b in ranges])

    # -- generation ----------------------------------------------------------
    def apply_generation(self, output: generation.GenerationOutput,
                         params: generation.GenParams, rule_rows: List[Dict],
                         inputs_fingerprints: Dict[str, str],
                         generation_id: str) -> bool:
        """Persist one algorithm run atomically: snapshot row + events +
        sections + change log in one transaction (main thread)."""
        # Snapshot only the generation rows that this run actually changes
        # (the currently-active ones flip to inactive). Snapshotting every
        # historic generation made each Generate's log entry grow with the
        # plan's history — every prior row carries its own full context.
        previously_active = [
            dict(g) for g in self.store.list_generations(self.plan_id)
            if int(g.get("active") or 0)]
        before = {
            schema.TABLE_EVENT: [dict(e) for e in self.events],
            schema.TABLE_SECTION: [dict(s) for s in self.sections],
            schema.TABLE_GENERATION: previously_active,
            schema.TABLE_PLAN: [dict(self.plan)],
        }
        # The run's dismissed-II list is authoritative: a fresh run passes
        # an empty list (dismissals are curation and a fresh run drops
        # curation), a normal run carries the plan's list through. Sync it
        # back so the plan and the run can never disagree.
        try:
            stored_params = json.loads(self.plan.get("params_json") or "{}")
        except (TypeError, ValueError):
            stored_params = {}
        if not isinstance(stored_params, dict):
            stored_params = {}
        run_entries = generation.normalise_resolutions(
            params.dismissed_insufficient)
        if run_entries or "dismissed_insufficient" in stored_params:
            stored_params["dismissed_insufficient"] = run_entries
        summary = dict(output.summary)
        summary["context"] = generation.context_to_dict(output)
        gen_row = {
            "generation_id": generation_id,
            "plan_id": self.plan_id,
            "active": 1,
            "rules_snapshot_json": generation.rules_snapshot(rule_rows),
            "params_json": json.dumps(params.to_dict()),
            "inputs_fingerprint_json": json.dumps(inputs_fingerprints),
            "summary_json": json.dumps(summary),
            "proposal_diff_json": json.dumps(output.proposal_diff or {}),
        }

        stored_params.pop("plan_stale_reasons", None)
        plan_after = dict(self.plan, status=schema.PLAN_STATUS_DRAFT, params_json=json.dumps(stored_params),
                          rpl_fingerprint=self.current_rpl_fingerprint())

        def write():
            self._current_header(before[schema.TABLE_PLAN][0])
            if (self.store.list_events(self.plan_id) != before[schema.TABLE_EVENT]
                    or self.store.list_sections(self.plan_id) != before[schema.TABLE_SECTION]):
                raise _DraftChanged("The saved events or sections changed. Reload this plan before generating.")
            self.store.save_generation(gen_row)
            self.store.save_events(self.plan_id, output.events)
            self.store.save_sections(self.plan_id, output.sections)
            saved_events = self.store.list_events(self.plan_id)
            saved_sections = self.store.list_sections(self.plan_id)
            self.store.save_plan(plan_after)
            deactivated = [dict(row, active=0) for row in previously_active]
            self.store.append_change(
                self.plan_id, change_log.ACTION_GENERATE, generation_id,
                before=before,
                after={
                    schema.TABLE_EVENT: saved_events,
                    schema.TABLE_SECTION: saved_sections,
                    schema.TABLE_GENERATION: deactivated + [gen_row],
                    schema.TABLE_PLAN: [plan_after],
                })
            return saved_events, saved_sections

        ok, saved = self._store_transaction("save the generation", write)
        if not ok:
            return False
        self.plan = plan_after
        self.events, self.sections = saved
        self.context = generation.context_from_dict(summary["context"])
        self.refresh_layers(parts=("sections", "events"))
        self.planChanged.emit()
        self.eventsChanged.emit()
        self.sectionsChanged.emit()
        self.logChanged.emit()
        return True

    # -- rollback ------------------------------------------------------------
    def last_undoable_builder_change(self) -> Optional[Dict]:
        """Latest effective change when it is a safe Plan Builder edit."""
        if not self.plan_id:
            return None
        entry = change_log.latest_effective_entry(
            self.store.list_change_log(self.plan_id))
        if entry is None or entry.get("action") not in _BUILDER_UNDO_ACTIONS:
            return None
        return entry

    def undo_last_builder_edit(self) -> Optional[Dict]:
        """Undo one Plan Builder edit without reloading route/bathymetry."""
        entry = self.last_undoable_builder_change()
        if entry is None:
            return None
        ok, _ = self._store_write(
            "undo the last Plan Builder edit", self.store.rollback_to,
            self.plan_id, entry.get("change_id") or "")
        if not ok:
            return None
        self.events = self.store.list_events(self.plan_id)
        self.sections = self.store.list_sections(self.plan_id)
        # An Insufficient Information dismissal (or a merge that included
        # one) also rewrote the plan params and the active generation's
        # stored context; reload them so the II range truly comes back.
        touched = set()
        for payload in (entry.get("before_json"), entry.get("after_json")):
            try:
                data = json.loads(payload or "{}")
            except (TypeError, ValueError):
                data = {}
            if isinstance(data, dict):
                touched.update(data)
        if schema.TABLE_PLAN in touched:
            self.plan = self.store.get_plan(self.plan_id) or self.plan
        if schema.TABLE_GENERATION in touched:
            self._load_context()
        self.refresh_layers()
        self.eventsChanged.emit()
        self.sectionsChanged.emit()
        self.logChanged.emit()
        if schema.TABLE_PLAN in touched:
            self.planChanged.emit()
        return entry

    def rollback_to(self, change_id: str) -> bool:
        ok, _ = self._store_write("roll back", self.store.rollback_to,
                                  self.plan_id, change_id)
        if not ok:
            return False
        self.load_plan(self.plan_id)
        self.refresh_layers()
        self.logChanged.emit()
        return True

    # -- layers --------------------------------------------------------------
    def refresh_layers(self, parts=None, immediate: bool = False) -> None:
        """Schedule a spatial-layer refresh (debounced, per changed part).

        ``parts`` names the layers whose data changed ("sections",
        "events", "hazards"); None refreshes all three. Rapid consecutive
        edits coalesce into one write ~150 ms after the last one; pass
        ``immediate=True`` to flush synchronously.
        """
        if not self.plan or self.route is None:
            return
        self._pending_layer_parts.update(
            map_layers.ALL_PLAN_LAYER_PARTS if parts is None else parts)
        if immediate:
            self._flush_layer_refresh()
        else:
            self._layer_timer.start()

    def flush_layer_refresh(self, ensure: bool = True, *, keep_on_failure=False) -> bool:
        """Write a debounced layer refresh now (dock close / unload).

        ``ensure=False`` writes the plan file only and adds nothing to the
        QGIS project — for a project that is being cleared.
        """
        return self._flush_layer_refresh(ensure=ensure, keep_on_failure=keep_on_failure)

    def _flush_layer_refresh(self, ensure: bool = True, *, keep_on_failure=False) -> bool:
        self._layer_timer.stop()
        parts = sorted(self._pending_layer_parts)
        self._pending_layer_parts = set()
        if not parts or not self.plan or self.route is None:
            return True
        try:
            from . import bas_model

            bas_columns = self.bas_columns()
            map_layers.write_plan_layers(
                self.store, self.plan, self.sections, self.events, self.route,
                hazards=self.hazards, risk_checks=self.risk_checks,
                tools=self.tools, parts=parts,
                segment_wkt_cache=self._segment_wkt_cache,
                ground_units=self.ground_units,
                ground_classes=self.ground_classes,
                bas_rows=self.bas_rows, bas_columns=bas_columns)
            if ensure:
                map_layers.ensure_plan_layers(
                    QgsProject.instance(), self.store.gpkg_path, self.plan,
                    parts=parts, bas_fields=bas_model.layer_fields(bas_columns))
        except Exception as exc:
            if keep_on_failure:
                self._pending_layer_parts.update(parts)
            self.storeError.emit(f"Plan layers could not be refreshed: {exc}")
            return False
        return True

    # -- export --------------------------------------------------------------
    def export_events_csv(self) -> str:
        active = self.store.active_generation(self.plan_id) or {}
        return io_csv.events_csv(self.plan, self.events,
                                 active.get("generation_id") or "",
                                 self.sections, self.tools)

    def export_sections_csv(self) -> str:
        active = self.store.active_generation(self.plan_id) or {}
        return io_csv.sections_csv(self.plan, self.sections,
                                   active.get("generation_id") or "",
                                   tools=self.tools, route=self.route)

    def export_inputs_csv(self) -> str:
        return io_csv.inputs_csv(self.plan, self.inputs)

    def export_hazards_csv(self) -> str:
        return io_csv.hazards_csv(self.plan, self.hazards, self.risk_checks)
