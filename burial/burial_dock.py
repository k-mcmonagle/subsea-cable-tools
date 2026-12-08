# -*- coding: utf-8 -*-
"""Burial Planner (beta) dock — plan strip + workflow tabs + profile pane.

Single-instance, raise-if-open (Planner behaviour). Top strip: plan selector
+ New / Duplicate / Rename / Delete + status badge + GeoPackage path control.
Below: the guided tabs (Plan → Inputs → Bathymetry Profile → Exclusions →
Plan Builder → Review).
Bottom: the persistent longitudinal profile pane on a collapsible splitter.

All analysis runs on ``QgsApplication.taskManager()`` with non-modal in-dock
progress and a working Stop (resumable) — QGIS stays usable throughout. No
``QApplication.processEvents()`` anywhere in this package.
"""

from __future__ import annotations

import dataclasses
import logging
import math
import os
import sqlite3
from typing import Dict, List, Optional

from ..project_lifecycle import project_teardown_slots

from qgis.core import (
    QgsApplication,
    QgsCoordinateTransform,
    QgsCsException,
    QgsGeometry,
    QgsPointXY,
    QgsProject,
)
from qgis.gui import QgsVertexMarker, QgsRubberBand
from qgis.PyQt.QtGui import QColor
from qgis.PyQt.QtCore import QEvent, QSettings, Qt, QTimer
from qgis.PyQt.QtWidgets import (
    QComboBox,
    QDockWidget,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSplitter,
    QTabWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

try:
    from qgis.PyQt import sip

    _sip_isdeleted = sip.isdeleted
except (ImportError, AttributeError):  # pragma: no cover
    try:
        import sip

        _sip_isdeleted = sip.isdeleted
    except (ImportError, AttributeError):
        def _sip_isdeleted(_obj):
            return False

from ..elided_label import ElidedLabel
from ..plotkit.widgets import StayOpenMenu
from ..plugin_log import log_debug, log_exception, log_info, log_warning
from ..geopackage_health import damage_help, is_corruption
from ..schema_guard import NewerVersionError
from ..qgis_compat import (
    DIALOG_ACCEPTED,
    DISTANCE_METERS,
    GEOMETRY_LINE,
    MESSAGE_BOX_NO,
    MESSAGE_BOX_YES,
    TOOLBUTTON_POPUP_MODE_INSTANT,
    WINDOW_HINT_CLOSE,
    WINDOW_HINT_CUSTOMIZE,
    WINDOW_HINT_MIN_MAX,
    WINDOW_HINT_TITLE,
    WINDOW_TYPE_WINDOW,
    qt_exec,
)
from ..workbench import project_layers as wb_project_layers
from ..workbench import store as wb_store_module
from ..workbench.store import WorkbenchStore
from . import (analysis_task, footprint, generation, map_layers, path_data,
               profile_data, schema, watchdog)
from . import tools as tools_mod
from . import ui_helpers
from .plan_model import PlanModel
from .profile_widget import BurialProfileWidget
from .store import (
    BurialStore,
    DetachedStore,
    default_project_gpkg_path,
    project_gpkg_path,
    set_project_gpkg_path,
)
from .tabs.bas_tab import BasTab
from .tabs.builder_tab import BuilderTab
from .tabs.ground_tab import GroundTab
from .tabs.inputs_tab import InputsTab
from .tabs.plan_tab import PlanTab
from .tabs.paths_tab import PathsTab
from .tabs.profile_tab import ProfileTab
from .tabs.review_tab import ReviewTab
from .tabs.risk_tab import RiskTab
from .tabs.rules_tab import RulesTab
from .tabs.tools_tab import ToolsTab
from .acquired.controller import AcquiredController
from .tabs.acquired_tab import AcquiredDataTab
from .tabs.assessment_tab import AssessmentTab
from .tabs.reporting_tab import ReportingTab

_VERTICAL = getattr(Qt, "Orientation", Qt).Vertical

# Qt5 exposes QEvent enum members flat; Qt6 scopes them under QEvent.Type.
_EVENT_SCOPE = getattr(QEvent, "Type", QEvent)
_EVENT_MOUSE_MOVE = getattr(_EVENT_SCOPE, "MouseMove")
_EVENT_LEAVE = getattr(_EVENT_SCOPE, "Leave")


def _mouse_event_pos(event):
    """Widget-local mouse position for Qt5 (pos) and Qt6 (position)."""
    position = getattr(event, "position", None)
    if position is not None:
        return position().toPoint()
    return event.pos()

_FLOATING_GEOMETRY_KEY = "SubseaCableTools/BurialPlanner/floating_geometry"
_FLOATING_MODE_KEY = "SubseaCableTools/BurialPlanner/floating"


def _scroll_panel(widget):
    area = QScrollArea()
    area.setFrameShape(QFrame.Shape.NoFrame)
    area.setWidgetResizable(True)
    area.setWidget(widget)
    return area


class _PageTabs(QTabWidget):
    """Keep the tab bar fixed while each page scrolls within its own viewport."""

    def add_page(self, page, title):
        return self.addTab(_scroll_panel(page), title)

    def widget(self, index):
        host = super().widget(index)
        return host.widget() if isinstance(host, QScrollArea) else host

    def currentWidget(self):
        return self.widget(self.currentIndex())

    def indexOf(self, page):
        for index in range(self.count()):
            if self.widget(index) is page:
                return index
        return super().indexOf(page)

    def setCurrentWidget(self, page):
        index = self.indexOf(page)
        if index >= 0:
            self.setCurrentIndex(index)


def _path_key(path: str) -> str:
    return os.path.normcase(os.path.abspath(path)) if path else ""


def _remove_canvas_item(item) -> None:
    """Detach a QGIS canvas item without assuming it is a QObject.

    ``QgsVertexMarker`` and ``QgsRubberBand`` are QGraphicsItems in supported
    QGIS 3 builds, where ``deleteLater()`` is not available. Removing the item
    from its owning scene and dropping our Python reference is the portable
    disposal path. Every operation is guarded because shutdown may also run
    while QGIS itself is tearing down the canvas.
    """
    if item is None or _sip_isdeleted(item):
        return
    try:
        item.hide()
    except (AttributeError, RuntimeError):
        pass
    try:
        scene = item.scene()
    except (AttributeError, RuntimeError):
        scene = None
    if scene is not None:
        try:
            scene.removeItem(item)
        except (AttributeError, RuntimeError):
            pass


class _LegacyPlanFile(ValueError):
    """The installed editor needs a working copy before editing this file."""


class BurialPlannerDock(QDockWidget):
    def __init__(self, iface, parent=None):
        super().__init__("Burial Planner (beta)", parent)
        self.iface = iface
        self.canvas = iface.mapCanvas() if iface is not None else None
        self.setObjectName("SubseaCableToolsBurialPlannerDock")
        self._loading = False
        self._task: Optional[analysis_task.BurialAnalysisTask] = None
        self._task_plan_id = ""
        self._profile_task: Optional[analysis_task.ProfileSamplingTask] = None
        self._profile_generation = 0
        self._profile_scope_key = None
        self._generate_after_analysis = False
        self._generate_fresh = False
        self._fresh_keep_client = True
        self._marker = None
        self._cpt_marker = None
        self._band = None
        self._footprint_band = None
        self._vessel_band = None
        self._footprint_cache: Dict[str, object] = {}  # tool_id -> QgsGeometry
        # path_id -> (tool path points, barge points) parsed from the
        # persisted WKT; vessel_id -> outline QgsGeometry.
        self._path_points_cache: Dict[str, object] = {}
        self._vessel_outline_cache: Dict[str, object] = {}
        # path_id -> (lon scale, scaled QgsGeometry) for cursor snapping.
        self._path_snap_cache: Dict[str, object] = {}
        self._exclusion_bands: List = []
        self._pick_tool = None
        self._cursor_outline_enabled = False
        self._cursor_outline_pos = None
        self._cursor_outline_timer = None
        # Last highlighted (start, end) → canvas geometry: a row double-click
        # highlights on selection and again on go-to; slice the route once.
        self._highlight_cache = None
        # Lifecycle: closing the window suspends (resume() on the next show
        # undoes it — the plugin reuses this dock); shutdown() is the final
        # teardown on plugin unload.
        self._suspended = False
        self._shutting_down = False
        self._refresh_pending = False
        self._project_hooks = []
        # Project switches (New / Close / Open) are followed even while the
        # window is closed: see _leave_project. Released by shutdown() only.
        self._lifecycle_hooks = []
        # (plan file key, plan_id) open when the project was left: reopening
        # the same project selects that plan again.
        self._resume_selection = None
        # The plan file that last failed to open (warned about once), and
        # whether to show its file-version guidance verbatim.
        self._store_error_path = ""
        self._store_version_error = False
        # GUI-thread stall diagnostics (stdlib faulthandler; see watchdog.py).
        self._watchdog = watchdog.StallWatchdog(parent=self)

        saved_path = project_gpkg_path()
        path = saved_path or default_project_gpkg_path()
        if not saved_path and not os.path.isfile(path):
            self.store, error = DetachedStore(path), None
        else:
            self.store, path, error = self._open_store_with_recovery(path, create_if_missing=False)
        self.store_ready = not error and not self.store.detached
        if error and os.path.isfile(path):
            self._store_error_path = _path_key(path)
            QMessageBox.warning(None, "Burial Planner",
                                error if self._store_version_error else
                                "Could not open or migrate the Burial Planner "
                                f"GeoPackage.\n{error}\n\nUse Plan file → Open "
                                "existing plans to locate the original file.")
        elif saved_path and self.store_ready:
            from ..project_storage import repair_project_layers, stored_project_path
            project = QgsProject.instance()
            repair_project_layers(project, stored_project_path(project, "burial_gpkg"), path)
            set_project_gpkg_path(path)

        self.model = PlanModel(self.store, self.workbench_store())
        self.model.storeError.connect(self._on_store_error)

        container = QWidget()
        outer = QVBoxLayout(container)
        outer.addLayout(self._build_plan_strip())

        self.splitter = QSplitter(_VERTICAL)
        self.tabs = _PageTabs()
        self.plan_tab = PlanTab(self.model)
        self.inputs_tab = InputsTab(self.model, self.workbench_store, dock=self)
        self.tools_tab = ToolsTab(self.model, self)
        self.profile_tab = ProfileTab(self.model, self)
        self.ground_tab = GroundTab(self.model, self)
        self.bas_tab = BasTab(self.model, self)
        self.rules_tab = RulesTab(self.model, self)
        self.risk_tab = RiskTab(self.model, self)
        self.paths_tab = PathsTab(self.model, self)
        self.builder_tab = BuilderTab(self.model, self)
        self.review_tab = ReviewTab(self.model, self)
        self.tabs.add_page(self.plan_tab, "Plan")
        self.tabs.add_page(self.inputs_tab, "Inputs")
        self.tabs.add_page(self.tools_tab, "Burial Tools")
        self.tabs.add_page(self.profile_tab, "Bathymetry Profile")
        self.tabs.add_page(self.ground_tab, "Ground Model")
        self.tabs.add_page(self.bas_tab, "BAS")
        self.tabs.add_page(self.rules_tab, "Exclusions")
        self.tabs.add_page(self.risk_tab, "Risk Profile")
        self.tabs.add_page(self.paths_tab, "Installation Paths")
        self.tabs.add_page(self.builder_tab, "Plan Builder")
        self.tabs.add_page(self.review_tab, "Review && Export")
        # Workflow badges: these tabs gain a " ⚠" suffix (and a tooltip)
        # when a prerequisite the workflow depends on is missing or stale.
        self._tab_titles = {
            self.inputs_tab: "Inputs",
            self.profile_tab: "Bathymetry Profile",
            self.paths_tab: "Installation Paths",
        }
        self.workflow_tabs = _PageTabs()
        self.workflow_tabs.addTab(self.splitter, "Planning")
        # Acquired burial data (burial/acquired/): its own data file beside
        # the plan file, assessed against the open plan's target depth.
        self.acquired = AcquiredController(self.model, self)
        self.acquired_tab = AcquiredDataTab(self.acquired, self.model, self)
        self.assessment_tab = AssessmentTab(self.acquired, self.model, self)
        self.reporting_tab = ReportingTab(self.acquired, self.model, self.assessment_tab, self)
        self.workflow_tabs.add_page(self.acquired_tab, "Acquired Data")
        self.workflow_tabs.add_page(self.assessment_tab, "Assessment")
        self.workflow_tabs.add_page(self.reporting_tab, "Reporting")
        self.splitter.addWidget(self.tabs)

        self.profile_pane = QWidget()
        profile_layout = QVBoxLayout(self.profile_pane)
        profile_layout.setContentsMargins(0, 0, 0, 0)
        profile_layout.setSpacing(2)
        self.profile_header = QWidget()
        profile_status_row = QHBoxLayout(self.profile_header)
        profile_status_row.setContentsMargins(0, 0, 0, 0)
        self.profile_fold = QToolButton()
        self.profile_fold.setText("Profiles")
        self.profile_fold.setArrowType(Qt.ArrowType.DownArrow)
        self.profile_fold.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.profile_fold.setToolTip("Collapse profiles to give the planning table more room")
        self.profile_fold.clicked.connect(self._toggle_profiles)
        profile_status_row.addWidget(self.profile_fold)
        self.profile_status = ElidedLabel("Bathymetry profile")
        profile_status_row.addWidget(self.profile_status, 1)
        self.goto_kp_edit = QLineEdit()
        self.goto_kp_edit.setPlaceholderText("Go to KP…")
        self.goto_kp_edit.setFixedWidth(90)
        self.goto_kp_edit.setToolTip(
            "Type a KP (km) and press Enter to centre the map and the "
            "profile crosshair there.")
        self.goto_kp_edit.returnPressed.connect(self._goto_kp_entered)
        profile_status_row.addWidget(self.goto_kp_edit)
        # The profile view options live in one compact menu button so
        # the row survives narrow (screen-share) dock widths.
        self.view_button = QToolButton()
        self.view_button.setText("View")
        self.view_button.setPopupMode(TOOLBUTTON_POPUP_MODE_INSTANT)
        self.view_button.setToolTip(
            "Choose the profile layout, visible panels and editing tools.")
        view_menu = StayOpenMenu(self.view_button)
        view_menu.setToolTipsVisible(True)
        self.event_lane_toggle = view_menu.addAction("Event and section lane")
        self.event_lane_toggle.setCheckable(True)
        self.event_lane_toggle.setToolTip("Show plan and RPL events by KP. Zoom in for more labels or hover a tick for details.")
        self.cable_type_toggle = view_menu.addAction("RPL cable type bar")
        self.cable_type_toggle.setCheckable(True)
        self._cable_style_layer = None
        self.bathy_toggle = view_menu.addAction("Bathymetry")
        self.bathy_toggle.setCheckable(True)
        self.slope_toggle = view_menu.addAction("Slope")
        self.slope_toggle.setCheckable(True)
        self.slope_toggle.setChecked(bool(QSettings().value(
            "SubseaCableTools/BurialPlanner/slope_panel_visible", False,
            type=bool)))
        self.slope_toggle.setToolTip(
            "Show longitudinal (+ve = up-slope), cross (+ve = deeper to "
            "starboard of travel) and absolute slope under the depth "
            "profile. Cross/absolute need cross-offset samples — resample "
            "the profile after configuring bathymetry.")
        self.ground_toggle = view_menu.addAction("Ground model (below seabed)")
        self.ground_toggle.setCheckable(True)
        view_menu.addAction("Profile guides…", self.edit_profile_guides)
        self.navigator_toggle = view_menu.addAction("Full-route navigator")
        self.navigator_toggle.setCheckable(True)
        self.navigator_toggle.setToolTip("Drag the visible window or its edges to pan or zoom the profiles.")
        self._lane_rpl_key = None
        self._lane_rpl_rows = []
        self._lane_rpl_issue = ""
        self.workbench_events_changed = ui_helpers.coalesced(self, self.invalidate_rpl_lane)
        self._lane_filter_menu = StayOpenMenu("Event lane contents", view_menu)
        self._lane_filter_menu.setToolTipsVisible(True)
        view_menu.addMenu(self._lane_filter_menu)
        self._plan_lane_filters = {}
        for key, label in (("events", "Plan events"), ("sections", "Plan sections")):
            action = self._lane_filter_menu.addAction(label)
            action.setCheckable(True)
            action.setToolTip("Also controls this overlay on bathymetry when the event lane is closed.")
            action.triggered.connect(lambda checked, k=key: self.profile.set_overlay_visible(k, checked))
            self._plan_lane_filters[key] = action
        self._lane_filter_menu.aboutToShow.connect(self._sync_lane_filters)
        self._lane_filter_menu.addSeparator()
        self._rpl_notice = self._lane_filter_menu.addAction("")
        self._rpl_notice.setEnabled(False)
        self._rpl_filters = {}
        for key, label, enabled in (("repeater", "RPL repeaters", True), ("bodies", "Other RPL cable bodies", True),
                                    ("crossings", "RPL crossings", False), ("alter_courses", "RPL alter courses (A/C)", False),
                                    ("other", "Other RPL events", False)):
            action = self._lane_filter_menu.addAction(label)
            action.setCheckable(True)
            setting = "SubseaCableTools/BurialPlanner/lane_rpl_" + key
            action.setChecked(QSettings().value(setting, enabled, type=bool))
            action.toggled.connect(lambda checked, path=setting: QSettings().setValue(path, checked))
            action.toggled.connect(self._refresh_rpl_lane)
            self._rpl_filters[key] = action
        self._rpl_review = view_menu.addAction("Review RPL events and bodies…", self._review_rpl_events)
        view_menu.aboutToShow.connect(self._sync_lane_filters)
        view_menu.addAction("Cable type colours…", self._edit_cable_type_colours)
        view_menu.addSeparator()
        self.profile_drag_toggle = view_menu.addAction("Allow event dragging")
        self.profile_drag_toggle.setCheckable(True)
        self.profile_drag_toggle.setChecked(bool(QSettings().value(
            "SubseaCableTools/BurialPlanner/profile_drag_enabled", False,
            type=bool)))
        self.profile_drag_toggle.setToolTip(
            "When enabled, unlocked burial start/end lines (PLDN/PLUP, "
            "Start/End PLB…) can be dragged on the profile; a tool "
            "transition (PLUP / Start PLB at one KP) moves as one. "
            "A confirmation shows the exact KP (editable) with an optional "
            "reason; moves can be undone with Ctrl+Z in Plan Builder.")
        self.profile_drag_toggle.toggled.connect(self._profile_drag_toggled)
        self.footprint_toggle = view_menu.addAction("Tool outline")
        self.footprint_toggle.setCheckable(True)
        self.footprint_toggle.setChecked(bool(QSettings().value(
            "SubseaCableTools/BurialPlanner/tool_footprint_visible", False,
            type=bool)))
        self.footprint_toggle.setToolTip(
            "Show the effective burial tool's footprint on the map, to "
            "scale, at the hovered/selected profile KP — instant scale "
            "context for seabed features. Uses the section's tool (or the "
            "plan default); the tool needs a DXF footprint registered on "
            "the Burial Tools tab. When Installation Paths are generated "
            "the outline rides the tool path, and the selected vessel's "
            "outline (if imported) rides the barge track at the tow point.")
        self.footprint_toggle.toggled.connect(self._footprint_toggled)
        self.cursor_outline_toggle = view_menu.addAction(
            "Outline follows map cursor")
        self.cursor_outline_toggle.setCheckable(True)
        self.cursor_outline_toggle.setChecked(False)  # deliberate default
        self.cursor_outline_toggle.setToolTip(
            "While enabled, the burial tool outline is drawn on the map "
            "snapped to the generated tool path (or the RPL when no path "
            "exists yet) at the point closest to the mouse cursor, with "
            "the vessel outline at the matching barge-track tow point. "
            "Purely an overlay — the active map tool keeps working. Off "
            "by default each session.")
        self.cursor_outline_toggle.toggled.connect(
            self._cursor_outline_toggled)
        view_menu.addSeparator()
        view_menu.addAction("Export profile image…",
                            self._export_profile_image)
        self.view_button.setMenu(view_menu)
        self._style_view_button(self.profile_drag_toggle.isChecked())
        profile_status_row.addWidget(self.view_button)
        self.profile_expand = QToolButton()
        self.profile_expand.setText("Expand")
        self.profile_expand.setToolTip("Give profiles all the space in Planning")
        self.profile_expand.clicked.connect(self._toggle_profile_focus)
        profile_status_row.addWidget(self.profile_expand)
        self.profile_progress = QProgressBar()
        self.profile_progress.setRange(0, 100)
        self.profile_progress.setMaximumWidth(120)
        self.profile_progress.setVisible(False)
        profile_status_row.addWidget(self.profile_progress)
        self.profile_cancel = QPushButton("Stop")
        self.profile_cancel.setToolTip("Stop the running profile refresh")
        self.profile_cancel.setVisible(False)
        self.profile_cancel.clicked.connect(self._cancel_profile_refresh)
        profile_status_row.addWidget(self.profile_cancel)
        profile_layout.addWidget(self.profile_header)
        self.profile = BurialProfileWidget()
        self.profile.cptClicked.connect(lambda ident: self.ground_tab.cpts._trace_clicked(ident))
        self.profile.link_kp_plot(self.paths_tab.dcc_plot)
        self.profile.link_kp_plot(self.ground_tab.plot.plot)
        settings = QSettings()
        self._set_profile_layout(settings.value("SubseaCableTools/BurialPlanner/profile_layout", "bathy"),
                                 remember=False)
        for toggle in (self.bathy_toggle, self.slope_toggle, self.ground_toggle):
            toggle.toggled.connect(self._apply_plot_selection)
        for action, key, apply in (
                (self.event_lane_toggle, "event_lane_visible", self.profile.set_event_lane_visible),
                (self.cable_type_toggle, "cable_type_bar_visible", self._refresh_cable_type_bar),
                (self.navigator_toggle, "navigator_visible", self.profile.set_navigator_visible)):
            path = f"SubseaCableTools/BurialPlanner/{key}"
            action.setChecked(settings.value(path, False, type=bool))
            apply(action.isChecked())
            action.toggled.connect(apply)
            action.toggled.connect(lambda checked, setting=path: QSettings().setValue(setting, checked))
        self.profile.kpHovered.connect(self._on_profile_hover)
        self.profile.kpClicked.connect(self.goto_kp)
        self.profile.kpDoubleClicked.connect(self._on_profile_double_clicked)
        self.profile.eventMoveRequested.connect(self._on_profile_event_moved)
        self.event_lane_toggle.toggled.connect(self._refresh_rpl_lane)
        self.profile_scroll = _scroll_panel(self.profile)
        self.profile_scroll.setMinimumHeight(110)
        profile_layout.addWidget(self.profile_scroll, 1)
        self.splitter.addWidget(self.profile_pane)
        self._pane_mode = "split"
        self._split_sizes = [3, 2]
        self.splitter.setStretchFactor(0, 3)
        self.splitter.setStretchFactor(1, 1)
        splitter_state = QSettings().value(
            "SubseaCableTools/BurialPlanner/dock_splitter_state")
        if splitter_state is not None:
            try:
                self.splitter.restoreState(splitter_state)
            except (TypeError, ValueError):
                log_exception("Burial Planner: saved splitter layout ignored",
                              level=logging.DEBUG)
        self.splitter.setChildrenCollapsible(False)
        self.splitter.setHandleWidth(7)
        self.splitter.handle(1).setToolTip("Drag to resize the planning table and profiles")
        if splitter_state is None or not all(self.splitter.sizes()):
            self.splitter.setSizes([480, 300])
        self.splitter.splitterMoved.connect(self._save_dock_splitter_state)
        outer.addWidget(self.workflow_tabs, 1)
        self.setWidget(container)
        self._arm_watchdog()

        self.model.planChanged.connect(self._refresh_strip)
        self.model.planChanged.connect(self._refresh_profile)
        self.model.planChanged.connect(self.clear_exclusion_preview)
        self.model.planChanged.connect(self._clear_footprint_cache)
        self.model.toolsChanged.connect(self._clear_footprint_cache)
        self.model.pathsChanged.connect(self._clear_footprint_cache)
        self.model.pathsChanged.connect(self._refresh_tab_badges)
        self.model.vesselsChanged.connect(self._clear_footprint_cache)
        self.model.eventsChanged.connect(self._refresh_profile_events)
        self.model.sectionsChanged.connect(self._refresh_profile_sections)
        self._guide_profile = None
        self._guides_soon = ui_helpers.coalesced(self, self._refresh_depth_guides)
        self.model.planChanged.connect(self._guides_soon)
        self.model.basChanged.connect(self._guides_soon)
        self.model.groundChanged.connect(self._guides_soon)
        self.bas_tab.previewChanged.connect(self._guides_soon)
        slope_limits_soon = ui_helpers.coalesced(self, self._refresh_slope_limits)
        for signal in (self.model.planChanged, self.model.sectionsChanged, self.model.toolsChanged):
            signal.connect(slope_limits_soon)
        # Overlays follow the persisted analysis, the hazard register and
        # criterion names (the Insufficient Information filter lists them).
        overlays_soon = ui_helpers.coalesced(self, self._refresh_profile_overlays)
        self.model.analysisChanged.connect(overlays_soon)
        self.model.riskChanged.connect(overlays_soon)
        self.model.rulesChanged.connect(overlays_soon)
        self.model.inputsChanged.connect(self._refresh_profile)
        self.model.inputsChanged.connect(self._refresh_tab_badges)
        self.topLevelChanged.connect(self._top_level_changed)

        # Project lifecycle: re-resolve the plan file, route and layers
        # after the project is (re)opened while this dock stays open, and
        # re-check bathymetry/input availability when layers come and go.
        self._layers_timer = QTimer(self)
        self._layers_timer.setSingleShot(True)
        self._layers_timer.setInterval(300)
        self._layers_timer.timeout.connect(self._project_layers_changed)
        self._install_project_hooks()
        self._install_lifecycle_hooks()
        self._refresh_soon = ui_helpers.coalesced(self, self._refresh_if_pending)

        self._apply_store_state()
        self.refresh_plans()

    # -- store lifecycle ------------------------------------------------------
    def _open_store_with_recovery(self, path: str,
                                  create_if_missing: bool = False):
        """Open the project store without silently replacing lost plans."""
        self._store_version_error = False
        try:
            if os.path.isfile(path):
                store = self._open_existing_store(path)
            elif not create_if_missing:
                raise ValueError(
                    "The saved plan file is missing or is not a recognised "
                    "Burial Planner GeoPackage.")
            else:
                store = BurialStore(path)
                store.migrate()
            return store, path, None
        except (NewerVersionError, _LegacyPlanFile) as exc:
            # Retain the original shared project link until the user explicitly switches.
            self._store_version_error = True
            return DetachedStore(path), path, str(exc)
        except Exception as first_error:
            # A missing saved file stays disconnected until Open existing.
            # Never replace it with an empty file or a different default.
            if is_corruption(first_error):
                # Shown as written: "locate the original file" would mislead.
                self._store_version_error = True
                return DetachedStore(path), path, (
                    f"The Burial Planner file could not be read.\n{path}\n\n{first_error}\n\n"
                    + damage_help("Plan file"))
            return DetachedStore(path), path, str(first_error)

    @staticmethod
    def _open_existing_store(path: str, choose_legacy_copy=None):
        """Validate before migration so arbitrary GeoPackages stay untouched."""
        store = BurialStore(path)
        if not store.exists():
            raise ValueError(
                "This file does not contain a Burial Planner plan registry. "
                "Choose the GeoPackage originally selected in the Burial "
                "Planner, not an exported sections/events layer file.")
        version = store.file_version()
        if version < schema.SHARED_SCHEMA_VERSION:
            if choose_legacy_copy is None:
                raise _LegacyPlanFile(
                    f"{os.path.basename(path)} uses schema {version}. Choose Plan file → Open existing plans "
                    "and select it to make an editable schema 13 working copy. The original stays available "
                    "to its current editors.")
            return choose_legacy_copy(store, version)
        store.migrate()
        return store

    def _can_switch_store(self) -> bool:
        if self._analysis_running():
            QMessageBox.warning(
                self, "Burial Planner",
                "An exclusion analysis is still running. Stop it and wait "
                "for it to finish before changing the plan file.")
            return False
        if getattr(self.paths_tab, "is_running", lambda: False)():
            QMessageBox.information(
                self, "Burial Planner",
                "Installation path generation is still running. Stop it "
                "and wait for it to finish before changing the plan file.")
            return False
        return True

    def _switch_store(self, store: BurialStore, path: str, *, copy_layers=()) -> bool:
        """Switch the plan list to an already validated store."""
        if not self._can_switch_store():
            return False
        from ..project_storage import repair_project_layers, stored_project_path
        project = QgsProject.instance()
        previous = stored_project_path(project, "burial_gpkg") or self.store.gpkg_path
        selected = self.model.plan_id
        if copy_layers:
            map_layers.follow_working_copy(copy_layers, path)
        self._cancel_profile_refresh(silent=True)
        # Close the plan before the swap: a pending debounced layer write
        # lands in the file it belongs to.
        self.model.close_plan()
        self._remove_canvas_items()
        self._close_store()  # checkpoint + release the old SQL handle
        self._attach_store(store)
        repair_project_layers(project, previous, path)
        set_project_gpkg_path(path)
        self.model.workbench_store = self.workbench_store()
        self.refresh_plans(selected)
        return True

    def workbench_store(self, plan_hint: Optional[Dict] = None
                        ) -> Optional[WorkbenchStore]:
        """Resolve the Workbench registry after project/profile relocation.

        Prefer a registry containing the plan's exact RPL UUID, then a unique
        name+revision match, then the normal project/default Workbench path.

        None while no plan file is open (project closed or being switched).
        The project's Workbench entry is only rewritten in a project that
        uses the Burial Planner: a project that never did must not be
        changed (marked dirty) by merely opening this window.
        """
        if not getattr(self, "store_ready", True):
            return None
        try:
            plan = plan_hint or getattr(getattr(self, "model", None), "plan", {})
            configured = wb_store_module.project_gpkg_path()
            discovered = wb_project_layers.discover_gpkg_path()
            default = wb_store_module.default_project_gpkg_path()
            snapshot = str(plan.get("rpl_gpkg_path") or "").split("|")[0]
            project_file = QgsProject.instance().fileName()
            folders = [
                os.path.dirname(project_file) if project_file else "",
                os.path.dirname(getattr(getattr(self, "store", None),
                                        "gpkg_path", "")),
            ]
            candidates = [discovered, configured, default, snapshot]
            for original in (configured, snapshot):
                if not original:
                    continue
                basename = os.path.basename(original)
                candidates.extend(os.path.join(folder, basename)
                                  for folder in folders if folder)

            wanted_id = str(plan.get("rpl_id") or "")
            wanted_name = str(plan.get("rpl_name") or "").strip().casefold()
            wanted_revision = str(plan.get("rpl_revision") or "").strip().casefold()
            valid = []
            seen = set()
            discovered_norm = (os.path.normcase(os.path.abspath(discovered))
                               if discovered else "")
            for path in candidates:
                if not path:
                    continue
                normal = os.path.normcase(os.path.abspath(path))
                if normal in seen:
                    continue
                seen.add(normal)
                store = WorkbenchStore(path)
                if not store.exists():
                    continue
                try:
                    rpls = store.list_rpls()
                except Exception:
                    log_exception("Burial Planner: Workbench registry not "
                                  f"readable, skipped: {path}",
                                  level=logging.DEBUG)
                    continue
                score = 5 if normal == discovered_norm else 0
                if wanted_id and any(str(row.get("rpl_id") or "") == wanted_id
                                     for row in rpls):
                    score += 100
                elif wanted_name:
                    matches = [
                        row for row in rpls
                        if str(row.get("name") or "").strip().casefold() == wanted_name
                        and (not wanted_revision or
                             str(row.get("rev_label") or "").strip().casefold()
                             == wanted_revision)
                    ]
                    if len(matches) == 1:
                        score += 50
                valid.append((score, store))
            if not valid:
                return None
            _score, chosen = max(valid, key=lambda item: item[0])
            in_use = getattr(self, "_project_uses_planner", None)
            if configured != chosen.gpkg_path and (in_use is None or in_use()):
                wb_store_module.set_project_gpkg_path(chosen.gpkg_path)
            return chosen
        except Exception:
            # Without the Workbench the plan's RPL route cannot load.
            log_exception("Burial Planner: could not resolve the Workbench "
                          "registry")
            return None

    def _on_store_error(self, message: str) -> None:
        QMessageBox.warning(self, "Burial Planner", message)

    # -- plan strip -----------------------------------------------------------
    def _build_plan_strip(self) -> QHBoxLayout:
        strip = QHBoxLayout()
        strip.addWidget(QLabel("Plan:"))
        self.plan_combo = QComboBox()
        self.plan_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.plan_combo.setMinimumWidth(90)
        self.plan_combo.currentIndexChanged.connect(self._plan_chosen)
        strip.addWidget(self.plan_combo, 1)
        # One compact menu instead of four buttons so the strip fits a
        # narrow (screen-share) dock width.
        self.plan_actions_button = ui_helpers.menu_tool_button(
            "Plan",
            (("New…", self._new_plan),
             ("Duplicate…", self._duplicate_plan),
             ("Rename…", self._rename_plan),
             None,
             ("Delete…", self._delete_plan)),
            tooltip="Create, duplicate, rename or delete plans in this file.")
        strip.addWidget(self.plan_actions_button)
        self.status_badge = QLabel("")
        strip.addWidget(self.status_badge)
        self.gpkg_name = QLabel("")
        self.gpkg_name.setMinimumWidth(1)
        strip.addWidget(self.gpkg_name)
        self.gpkg_button = QPushButton("Plan file…")
        self.gpkg_button.setToolTip(self.store.gpkg_path)
        file_menu = QMenu(self.gpkg_button)
        self.file_format_action = file_menu.addAction("")
        self.file_format_action.setEnabled(False)
        file_menu.aboutToShow.connect(self._show_file_format)
        file_menu.addAction("Open existing plans…", self._pick_gpkg)
        file_menu.addAction("Create new plan file…", self._new_gpkg)
        file_menu.addAction("Save upgraded working copy…", lambda: self.ensure_extended_file("Named section notes and tool slope limits", explicit=True))
        file_menu.addSeparator()
        file_menu.addAction("Check / recover GeoPackages…", self._check_geopackages)
        self.gpkg_button.setMenu(file_menu)
        strip.addWidget(self.gpkg_button)
        return strip

    def refresh_plans(self, select_id: str = "", auto_select: bool = True) -> None:
        """Re-list the plan file's plans and (re)select one.

        ``auto_select=False`` lists without opening any plan unless
        ``select_id`` names one: a project that has never used the Burial
        Planner gets no plan layers until the user picks a plan.
        """
        try:
            plans = self.store.list_plans() if self.store_ready else []
        except Exception as exc:
            plans = []
            self.store_ready = False
            self._apply_store_state()
            QMessageBox.warning(
                self, "Burial Planner",
                "The selected plan file opened, but its plan registry could "
                f"not be read:\n{exc}")
        selected = select_id or self.model.plan_id
        self._loading = True
        try:
            self.plan_combo.clear()
            for plan in plans:
                self.plan_combo.addItem(plan.get("name") or "Plan", plan.get("plan_id"))
            index = self.plan_combo.findData(selected)
            if index < 0:
                index = 0 if plans and auto_select else -1
            self.plan_combo.setCurrentIndex(index)
            if plans:
                placeholder = "Select a plan…"
            elif self.store_ready:
                placeholder = ("No plans in this file — use Plan file… to "
                               "open an existing file")
            else:
                placeholder = ("Plan file unavailable — Plan file… → Open existing plans"
                               if project_gpkg_path() else
                               "No plan file open — choose New from the Plan menu or open a plan file")
            if hasattr(self.plan_combo, "setPlaceholderText"):
                self.plan_combo.setPlaceholderText(placeholder)
            self.plan_combo.setToolTip(placeholder if index < 0 else self.plan_combo.currentText())
        finally:
            self._loading = False
        self._plan_selected()

    def _plan_chosen(self, *_args) -> None:
        """The user picked a plan in the selector."""
        if self._loading:
            return
        if self.plan_combo.currentData() != self.model.plan_id and not self._confirm_leave_plan():
            blocked = self.plan_combo.blockSignals(True)
            try:
                self.plan_combo.setCurrentIndex(self.plan_combo.findData(self.model.plan_id))
            finally:
                self.plan_combo.blockSignals(blocked)
            return
        if self.plan_combo.currentData():
            self._adopt_project()
        self._plan_selected()

    def _confirm_leave_plan(self) -> bool:
        if not self.model.plan:
            return True
        drafts = [(tab, label) for tab, label, flag in (
            (self.plan_tab, "Plan", "_dirty"), (self.inputs_tab, "Inputs", "_dirty"),
            (self.profile_tab, "Bathymetry Profile", "_dirty"), (self.ground_tab, "Ground Model", "_dirty"),
            (self.bas_tab, "BAS", "_dirty"), (self.rules_tab, "Exclusions", "_params_dirty"),
            (self.builder_tab, "Plan Builder", "_min_section_dirty"))
            if getattr(tab, flag)]
        if not drafts:
            return True
        labels = ", ".join(label for _, label in drafts)
        discard = QMessageBox.question(
            self, "Unapplied plan edits",
            f"Discard the pending edits in {labels} and leave this plan?",
            MESSAGE_BOX_YES | MESSAGE_BOX_NO, MESSAGE_BOX_NO)
        if discard == MESSAGE_BOX_YES:
            return True
        self._show_planning_tab(drafts[0][0])
        return False

    def _plan_selected(self) -> None:
        if self._loading:
            return
        plan_id = self.plan_combo.currentData() or ""
        if plan_id and plan_id != self.model.plan_id:
            plan_hint = self.store.get_plan(plan_id) or {}
            self.model.workbench_store = self.workbench_store(plan_hint)
            self.model.load_plan(plan_id)
            sections_layer, _events_layer = map_layers.ensure_plan_layers(
                QgsProject.instance(), self.store.gpkg_path, self.model.plan)
            if sections_layer is None \
                    and (self.model.sections or self.model.events) \
                    and self.model.route is not None:
                # The plan has data but its spatial tables were never
                # written (e.g. a fresh duplicate) — build them now instead
                # of showing an empty map until the first edit.
                self.model.refresh_layers(immediate=True)
            overlay_parts = [
                part for part, rows, name_fn in (
                    ("ground", self.model.ground_units, schema.ground_layer_name),
                    ("bas", self.model.bas_rows, schema.bas_layer_name))
                if rows and self.model.route is not None
                and not map_layers.plan_layer_exists(
                    QgsProject.instance(), self.store.gpkg_path,
                    self.model.plan, name_fn)]
            if overlay_parts:
                # Same for the ground-model / BAS overlays: rows are
                # registry-authoritative, the layers are rebuildable.
                self.model.refresh_layers(parts=tuple(overlay_parts),
                                          immediate=True)
            if self.model.path_result:
                # Path WKT is authoritative in the registry; rebuildable
                # spatial layers may not yet exist after a file move/copy.
                self.model.refresh_path_layers()
            # The map follows the selector: show this plan's layers, hide
            # the other plans' (still in the project, just unchecked).
            map_layers.set_active_plan_layers(QgsProject.instance(),
                                              self.model.plan)
        elif not plan_id:
            self.model.close_plan()
        self._refresh_strip()

    def _refresh_strip(self) -> None:
        plan = self.model.plan
        method_text = schema.METHOD_LABELS.get(
            schema.normalise_method(plan.get("method") or ""), "")
        self.plan_combo.setToolTip(
            f"Method: {method_text}" if method_text else "")
        status = plan.get("status") or ""
        if status == schema.PLAN_STATUS_STALE:  # legacy / read-only plan
            status = schema.PLAN_STATUS_DRAFT
        self.status_badge.setText(status)
        self.status_badge.setStyleSheet(ui_helpers.badge_style(status))
        self.status_badge.setToolTip(
            "Plan lifecycle status. Bathymetry and analysis results show "
            "their own currency on their respective tabs.")
        self.status_badge.setVisible(bool(status and plan))
        self._refresh_tab_badges()
        self.gpkg_button.setToolTip(self.store.gpkg_path)
        plan_count = self.plan_combo.count()
        state = ("unavailable" if not self.store_ready else
                 f"{plan_count} plan{'s' if plan_count != 1 else ''}")
        if self.store.gpkg_path:
            self.gpkg_name.setText(
                f"{os.path.basename(self.store.gpkg_path)} ({state})")
        else:
            self.gpkg_name.setText("Locate plan file…" if project_gpkg_path() else "No plan file")
        self.gpkg_name.setToolTip(self.store.gpkg_path)
        index = self.plan_combo.findData(self.model.plan_id)
        if index >= 0 and self.plan_combo.currentIndex() != index:
            self._loading = True
            try:
                self.plan_combo.setCurrentIndex(index)
            finally:
                self._loading = False
        if index >= 0 and self.plan_combo.itemText(index) != (plan.get("name") or "Plan"):
            self.plan_combo.setItemText(index, plan.get("name") or "Plan")

    def _refresh_tab_badges(self) -> None:
        """Flag workflow prerequisites on the tab titles themselves."""
        def set_badge(widget, warn: bool, tip: str) -> None:
            index = self.tabs.indexOf(widget)
            if index < 0:
                return
            title = self._tab_titles.get(widget) or \
                self.tabs.tabText(index).replace(" ⚠", "")
            self.tabs.setTabText(index, title + (" ⚠" if warn else ""))
            self.tabs.setTabToolTip(index, tip if warn else "")

        plan = self.model.plan
        if not plan:
            set_badge(self.inputs_tab, False, "")
            set_badge(self.profile_tab, False, "")
            set_badge(self.paths_tab, False, "")
            return
        set_badge(self.paths_tab, bool(self.paths_tab.rerun_message), self.paths_tab.rerun_message)
        route_missing = self.model.route is None
        scope_zero = self.model.gen_params().scope.length_km <= 1e-9
        bathy_missing = not self.model.depth_config().is_configured()
        problems = []
        if route_missing:
            problems.append("no route set")
        if scope_zero:
            problems.append("scope not set")
        if bathy_missing:
            problems.append("no bathymetry source")
        set_badge(self.inputs_tab, bool(problems),
                  ("This plan still needs: " + ", ".join(problems) + ".")
                  if problems else "")
        reasons = self.model.profile_stale_reasons() if not problems else []
        state = ("missing" if problems or self.model.bathy_profile is None
                 or not self.model.bathy_profile.kps
                 else ("stale" if reasons else "current"))
        warn_profile = not problems and state != "current"
        tip = ("The stored bathymetry profile is out of date — "
               + "; ".join(reasons[:3]) + ". Rebuild it here before "
               "generating." if state == "stale"
               else "No stored bathymetry profile — build it here.")
        set_badge(self.profile_tab, warn_profile, tip)

    def _new_plan(self) -> None:
        if not self.store_ready and project_gpkg_path():
            QMessageBox.information(self, "Burial Planner", "The saved plan file is unavailable. "
                                    "Use Plan file → Open existing plans to select its new location, "
                                    "or Create new plan file for a separate set of plans.")
            return
        name, ok = QInputDialog.getText(self, "New burial plan", "Name:")
        if not ok or not name.strip() or not self._confirm_leave_plan():
            return
        if not self.store_ready and not self._create_project_store():
            return
        self._adopt_project()
        # Plans are tool-agnostic: each burial section takes its tool (and
        # labels) from the Tools registry. The stored method is only the
        # fallback vocabulary for sections without a tool.
        plan_id = self.model.create_plan(name.strip(), schema.METHOD_PLOUGH)
        if plan_id:
            self.refresh_plans(plan_id)

    def _duplicate_plan(self) -> None:
        if not self.model.plan:
            return
        proposed = f"{self.model.plan.get('name') or 'Plan'} copy"
        name, ok = QInputDialog.getText(self, "Duplicate plan", "Copy name:",
                                        text=proposed)
        if not ok or not name.strip() or not self._confirm_leave_plan():
            return
        try:
            new_id = self.store.duplicate_plan(self.model.plan_id, name.strip())
        except Exception as exc:
            QMessageBox.warning(self, "Burial Planner", f"Could not duplicate: {exc}")
            return
        self.refresh_plans(new_id)

    def _rename_plan(self) -> None:
        if not self.model.plan:
            return
        name, ok = QInputDialog.getText(self, "Rename plan", "Name:",
                                        text=self.model.plan.get("name") or "")
        if ok and name.strip():
            self.model.update_plan({"name": name.strip()}, reason="rename")
            self.refresh_plans(self.model.plan_id)

    def _delete_plan(self) -> None:
        if not self.model.plan:
            return
        name = self.model.plan.get("name") or "this plan"
        answer = QMessageBox.question(
            self, "Delete plan",
            f"Delete '{name}'? Its events, sections, rules, inputs and change "
            "log are removed from the GeoPackage; its map layers are removed "
            "from the project.",
            MESSAGE_BOX_YES | MESSAGE_BOX_NO, MESSAGE_BOX_NO)
        if answer != MESSAGE_BOX_YES:
            return
        plan = dict(self.model.plan)
        try:
            map_layers.remove_plan_layers(QgsProject.instance(),
                                          self.store.gpkg_path, plan)
            self.store.delete_plan(plan.get("plan_id") or "")
        except Exception as exc:
            QMessageBox.warning(self, "Burial Planner", f"Could not delete: {exc}")
            return
        self.model.close_plan()
        self.refresh_plans()

    def _check_geopackages(self) -> None:
        from .geopackage_health_dialog import GeoPackageHealthDialog
        dialog = GeoPackageHealthDialog(self.store.gpkg_path, self)
        dialog.exec()

    def _show_file_format(self):
        self.file_format_action.setVisible(self.store_ready)
        if self.store_ready:
            try:
                version = self.store.file_version()
                self.file_format_action.setText(f"Current plan file · schema {version}")
                self.file_format_action.setToolTip("")
            except (ValueError, RuntimeError, OSError, sqlite3.Error) as exc:
                self.file_format_action.setText("Current file format unavailable")
                self.file_format_action.setToolTip(str(exc))

    def ensure_extended_file(self, feature, *, explicit=False) -> bool:
        """Open an independent checked copy before using fields an older writer can erase."""
        from ..project_storage import choose_new_gpkg
        if not self.store_ready:
            return False
        source = self.store
        try:
            already_extended = source.supports_extended_fields()
            if already_extended and not explicit:
                return True
        except Exception as exc:
            QMessageBox.warning(self, "Burial Planner", str(exc))
            return False
        if not self._can_switch_store():
            return False
        question = (f"Create a separate schema 14 working copy of all plans in {os.path.basename(source.gpkg_path)}? "
                    if already_extended else f"{feature} requires schema 14. Create a separate working copy of all "
                    f"plans in {os.path.basename(source.gpkg_path)}? Your schema 13 original stays available to earlier editors.")
        question += ("\n\nThis QGIS project will use the copy. Later edits in the two files are independent. "
                     "Use Project → Save As to keep a separate project for the original. "
                     "Everyone editing the copy needs a plugin that supports schema 14.")
        if QMessageBox.question(self, "Save upgraded working copy", question,
                                MESSAGE_BOX_YES | MESSAGE_BOX_NO, MESSAGE_BOX_NO) != MESSAGE_BOX_YES:
            return False
        suggested = os.path.splitext(source.gpkg_path)[0] + "_schema14.gpkg"
        path = choose_new_gpkg(self, "Save upgraded Burial Planner working copy", suggested)
        if not path or self.store is not source or not self._confirm_leave_plan():
            return False
        layers = map_layers.working_copy_layers(QgsProject.instance(), source.gpkg_path)
        for layer in layers:
            if layer.isEditable():
                QMessageBox.information(self, "Save upgraded working copy",
                                        f"Finish the map layer edits to {layer.name()} before making the working copy.")
                return False
        try:
            if not self.model.flush_layer_refresh(ensure=False, keep_on_failure=True):
                return False
            copied = source.create_working_copy(path)
            layers = map_layers.working_copy_layers(QgsProject.instance(), source.gpkg_path)
            return self._switch_store(copied, path, copy_layers=layers)
        except Exception as exc:
            QMessageBox.warning(self, "Save upgraded working copy", f"Could not open the upgraded working copy.\n{exc}")
            return False

    def _choose_legacy_copy(self, source, version):
        from ..project_storage import choose_new_gpkg
        if not self._can_switch_store():
            return None
        message = (f"{os.path.basename(source.gpkg_path)} uses schema {version}. Create a separate schema 13 "
                   "working copy? Earlier editors can keep using the original. Later edits to the two files "
                   "are independent. Use Project → Save As to keep the original QGIS project link.")
        if QMessageBox.question(self, "Open older burial plans", message,
                                MESSAGE_BOX_YES | MESSAGE_BOX_NO, MESSAGE_BOX_NO) != MESSAGE_BOX_YES:
            return None
        path = choose_new_gpkg(self, "Save schema 13 working copy", os.path.splitext(source.gpkg_path)[0] + "_schema13.gpkg")
        if not path:
            return None
        for layer in map_layers.working_copy_layers(QgsProject.instance(), source.gpkg_path):
            if layer.isEditable():
                raise ValueError(f"Finish the map layer edits to {layer.name()} before making the working copy.")
        return source.create_working_copy(path, extended=False)

    def _pick_gpkg(self) -> None:
        """Open the plan registry contained in an existing GeoPackage."""
        start = (self.store.gpkg_path if os.path.exists(self.store.gpkg_path)
                 else os.path.dirname(self.store.gpkg_path))
        path, _filter = QFileDialog.getOpenFileName(
            self, "Open existing Burial Planner plans", start,
            "GeoPackage (*.gpkg)")
        if not path or not self._confirm_leave_plan():
            return
        try:
            store = self._open_existing_store(path, self._choose_legacy_copy)
            if store is not None:
                layers = map_layers.working_copy_layers(QgsProject.instance(), path) if path != store.gpkg_path else ()
                self._switch_store(store, store.gpkg_path, copy_layers=layers)
        except Exception as exc:
            QMessageBox.warning(self, "Burial Planner",
                                f"Could not open this plan file:\n{exc}"
                                + (f"\n\n{damage_help('Plan file')}" if is_corruption(exc) else ""))
            return

    def _new_gpkg(self) -> bool:
        """Create a fresh registry without overwriting an existing file."""
        from ..project_storage import choose_new_gpkg

        path = choose_new_gpkg(self, "Create new Burial Planner plan file",
                               default_project_gpkg_path(prefer_existing=False))
        if not path or not self._confirm_leave_plan():
            return False
        try:
            store = BurialStore(path)
            store.migrate()
        except Exception as exc:
            QMessageBox.warning(self, "Burial Planner", f"Could not create the plan file:\n{exc}")
            return False
        return self._switch_store(store, path)

    # -- analysis orchestration -----------------------------------------------
    def request_analysis(self) -> None:
        self._start_analysis(generate=False)

    def request_generation(self, fresh: bool = False,
                           keep_client: bool = True) -> None:
        """Generate the plan; ``fresh`` discards user-made events and section
        curation and rebuilds purely from the Exclusion stack (recorded as one
        change-log entry, so it can be rolled back)."""
        self._start_analysis(generate=True, fresh=fresh,
                             keep_client=keep_client)

    def cancel_analysis(self) -> None:
        """Stop button: ask the running analysis to stop.

        The reference is kept until the completion callback reports the
        stop: the worker may still be finishing a step, and the route and
        profile state it reads must not be shared with a new run meanwhile.
        A task that has already ended is dropped at once
        (``_analysis_running``), so nothing can stay stuck "running".
        """
        if not self._analysis_running():
            return
        self._task.cancel()
        self.builder_tab.analysis_message("Stopping…")

    def _analysis_running(self) -> bool:
        """True while ``self._task`` is a live task; drops a stale one."""
        if self._task is not None \
                and not analysis_task.task_is_active(self._task):
            # Ended without its completion callback reaching us (or it is
            # still queued behind this call): never block later runs on it.
            log_debug("Burial Planner: dropped an ended analysis task")
            self._task = None
            self._reset_analysis_ui("")
        return self._task is not None

    def _discard_analysis(self, message: str) -> None:
        """Cancel and forget the running analysis (window close / unload).

        Its late completion callback is then ignored (``_analysis_finished``
        accepts only the current task), so a run that completed just before
        the cancel took effect can no longer write into a closed store or
        touch a deleted dock.
        """
        task, self._task = self._task, None
        if task is None:
            return
        try:
            task.cancel()
        except RuntimeError:
            pass  # the task manager already deleted it
        self._reset_analysis_ui(message)

    def _reset_analysis_ui(self, message: str) -> None:
        for reset in (self.rules_tab.analysis_finished,
                      lambda: self.builder_tab.analysis_finished(message)):
            try:
                reset()
            except RuntimeError:
                pass  # widgets already deleted (plugin unload)

    def _start_analysis(self, generate: bool, fresh: bool = False,
                        keep_client: bool = True) -> None:
        if self._analysis_running():
            self.builder_tab.analysis_message("An analysis is already running.")
            return
        if self._profile_task is not None:
            # The route frame and profile store are shared state; running
            # both tasks at once risked racing their lazy indexes and
            # swapping the profile mid-analysis.
            self.builder_tab.analysis_message(
                "Wait for the profile sampling to finish (or stop it) "
                "before running the analysis.")
            return
        if not self.model.plan:
            return
        if self.model.route is None:
            QMessageBox.warning(self, "Burial Planner",
                                self.model.route_error
                                or "Set the plan's route on the Inputs tab first.")
            return
        params = self.model.gen_params()
        if params.scope.length_km <= 1e-6:
            QMessageBox.warning(self, "Burial Planner",
                                "Set the plan scope on the Inputs tab first.")
            return
        needs_profile = any(
            int(rule.get("enabled") or 0)
            and (rule.get("kind") or "") == "threshold_profile"
            for rule in self.model.rules)
        if needs_profile and self.model.profile_state() != "current":
            reasons = self.model.profile_stale_reasons()
            QMessageBox.warning(
                self, "Burial Planner",
                "Depth/slope exclusions require a current stored bathymetry "
                "profile. Open Bathymetry Profile, review the sampling "
                "settings, then click Apply & rebuild profile."
                + ("\n\nOut of date because:\n• " + "\n• ".join(reasons)
                   if reasons else ""))
            self._show_planning_tab(self.profile_tab)
            return
        stations = params.scope.length_km * 1000.0 / max(params.coarse_step_m, 1.0)
        if stations > 500000:
            answer = QMessageBox.question(
                self, "Large analysis",
                f"About {stations:,.0f} stations will be sampled. Consider a "
                "larger sample step or a smaller scope. Continue anyway?",
                MESSAGE_BOX_YES | MESSAGE_BOX_NO, MESSAGE_BOX_NO)
            if answer != MESSAGE_BOX_YES:
                return
        # Reuse the persisted plan profile for threshold rules when it is
        # current and at least as dense as the analysis step.
        depth_samples = None
        cross_profile = None
        depth_step_m = self.model.resolve_profile_step_m(params)
        stored = self.model.bathy_profile
        if (stored is not None and stored.kps
                and self.model.profile_state() == "current"):
            if stored.step_m <= params.coarse_step_m + 1e-9:
                depth_samples = stored.samples()
                depth_step_m = stored.step_m
            # Snapshot for cross/absolute slope criteria (plain lists so the
            # worker never shares live PlanProfile state).
            cross_profile = {
                "cross_max": list(stored.cross_max_deg),
                "sources": list(stored.source_ids), "cells": list(stored.cell_sizes_m),
                "kps": list(stored.kps),
                "depths": list(stored.depths),
                "port": list(stored.port_depths),
                "stbd": list(stored.stbd_depths),
                "cross_offset_m": stored.cross_offset_m,
            }
        work, warnings = analysis_task.build_work(
            self.model.route, self.model.distance, self.model.plan,
            self.model.rules, self.model.inputs, self.model.depth_config(),
            params, self.model.acq_cache, self.model.current_rpl_fingerprint(),
            depth_samples=depth_samples, depth_step_m=depth_step_m,
            cross_profile=cross_profile,
            kp_reference=self._kp_reference_resolver())
        if warnings:
            self.builder_tab.analysis_message("  ·  ".join(warnings))
        self._generate_after_analysis = generate
        self._generate_fresh = generate and fresh
        self._fresh_keep_client = keep_client
        # Results are applied against the parameters the work was built
        # with; re-reading the model after the run silently mixed old
        # intervals with new scope/method/sliver settings when the user
        # edited them mid-run.
        self._task_params = params
        self._task_plan_id = self.model.plan_id
        # The whole stack as it stood at launch (disabled and other-method
        # criteria included): their "did not fire" is part of the result,
        # and an edit made while the task runs must show as out of date.
        self._task_rules = [dict(r) for r in self.model.rules]
        self._task_basis = self.model.analysis_basis()
        self._task = analysis_task.BurialAnalysisTask(work, self._analysis_finished)
        self._task.progressMessage.connect(self.rules_tab.set_progress)
        self._task.progressMessage.connect(self.builder_tab.analysis_message)
        self._task.progressChanged.connect(self.builder_tab.analysis_progress)
        self.builder_tab.analysis_started()
        self.rules_tab.analysis_started()
        QgsApplication.taskManager().addTask(self._task)

    def _analysis_finished(self, task: analysis_task.BurialAnalysisTask) -> None:
        if task is not self._task:
            # Discarded when the window closed / the plugin unloaded, or
            # dropped as ended: its results belong to a state that is gone.
            return
        self._task = None
        try:
            self.rules_tab.analysis_finished()
        except Exception:
            # Must never block resetting the builder progress below.
            log_exception("Burial Planner: Exclusions tab reset failed")
        if getattr(self, "_task_plan_id", "") != self.model.plan_id:
            # The user switched plans (or plan files) while the analysis
            # ran — the results were built from the other plan's rules and
            # scope and must never be applied to this one.
            self.builder_tab.analysis_finished(
                "Analysis discarded — a different plan is now open. Run it "
                "again with its plan selected.")
            return
        if task.cancelled:
            self.builder_tab.analysis_finished(
                "Stopped — completed rules stay cached; run again to resume.")
            return
        if task.error:
            self.builder_tab.analysis_finished(f"Analysis failed: {task.error}")
            return
        basis = self._task_basis["fingerprints"]
        if (basis["global"]["route"] != self.model.route_geometry_fingerprint()
                or basis["kp_mode"] != list(self.model.kp_mode())):
            self.builder_tab.analysis_finished("The route changed during analysis. Run again for the current route.")
            return
        try:
            self.builder_tab.analysis_message("Applying generation results…")
            self._apply_analysis_results(task)
        except Exception as exc:
            # Without this the failure would be swallowed by the QgsTask
            # completion guard and Generate would appear to do nothing.
            self.builder_tab.analysis_finished(f"Generation failed: {exc}")
            QMessageBox.warning(
                self, "Burial Planner",
                "The analysis finished but its results could not be applied:\n"
                f"{exc}\n\nDetails are in the QGIS message log "
                "(Subsea Cable Tools).")
            raise

    def _kp_reference_resolver(self):
        """``config -> (map_range or None, notes)`` for KP-range tables,
        caching one translation per reference RPL for this run."""
        from .rpl_reference import table_kp_map
        cache: Dict = {}
        model = self.model
        return lambda config: table_kp_map(model, config, cache)

    def _apply_analysis_results(self,
                                task: analysis_task.BurialAnalysisTask) -> None:
        # The parameters snapshotted when the work was built — not a fresh
        # read that could have changed while the task ran.
        params = getattr(self, "_task_params", None) or self.model.gen_params()
        acquisitions: List[generation.RuleAcquisition] = []
        for result in task.results:
            if not result.error and result.cache_key:
                self.model.acq_cache[result.cache_key] = (result.footprint,
                                                          result.nodata)
            acquisitions.append(generation.RuleAcquisition(
                result.rule_row, result.footprint, result.nodata, result.error))

        resolved, influence, nodata, warnings = generation.resolve_stack(
            params, acquisitions, depth_at=self.model.depth_at_kp)
        # KP-table reference/translation notes (and unreadable rows) are
        # part of the analysis record, not just a transient status line.
        warnings = list(warnings) + [note for result in task.results
                                     for note in result.notes]
        verdicts = resolved.per_method.get(params.method, [])
        # Per-rule bars show the resolved footprint (resolved.rule_hits) —
        # extension buffers included — so what fires on screen is what
        # excludes in the plan.
        message = "  ·  ".join(warnings) if warnings else \
            f"Exclusion stack evaluated over KP " \
            f"{schema.format_kp(params.scope.start_km)}-" \
            f"{schema.format_kp(params.scope.end_km)}."
        task_rules = getattr(self, "_task_rules", None) or \
            [dict(r.rule_row) for r in task.results]
        # Persisted (bp_analysis) so the fire bars, resolved table and
        # profile overlays survive closing and reopening the project. The
        # generation's own context (section derivation) is left alone: the
        # plan stays built on its last Generate until the next one.
        analysis_context = generation.ResolutionContext(
            excluded=[v for v in verdicts if v.status == "excluded"],
            screening=[v for v in verdicts if v.status == "risk"],
            influence=list(influence),
            rule_hits={rule_id: list(intervals) for rule_id, intervals
                       in resolved.rule_hits.items()},
            rule_nodata=generation.rule_nodata_map(acquisitions,
                                                   params.scope))
        saved = self.model.save_analysis(analysis_context, list(nodata), params,
                                 task_rules, message, warnings,
                                 basis=getattr(self, "_task_basis", None),
                                 acquisitions={r.cache_key: (r.footprint, r.nodata)
                                               for r in task.results
                                               if r.cache_key and not r.error})
        self.rules_tab.set_results(message)
        self._refresh_profile_overlays()

        if not saved:
            self.rules_tab.set_results(message + "\nNOT SAVED — these results exist only in this session.")
            self.builder_tab.analysis_finished("Exclusions computed but NOT SAVED. Generation stopped.")
            return

        if not self._generate_after_analysis:
            self.builder_tab.analysis_finished("Exclusions recomputed and saved.")
            return

        # Full generation on the acquired (and refined) intervals. A fresh
        # run rebuilds purely from the Exclusion stack: user-made events and
        # section curation are dropped from the inputs (the prior state is
        # snapshotted in the change log by apply_generation, so it remains
        # rollback-able from Review & Export).
        generation_id = schema.new_id()
        existing_events = self.model.events
        previous_sections = self.model.sections
        if self._generate_fresh:
            existing_events = generation.fresh_existing_events(
                existing_events, keep_client=self._fresh_keep_client)
            previous_sections = None
            # Dismissed Insufficient Information ranges are curation too:
            # a fresh run rebuilds purely from the Exclusion stack, so any
            # dismissed no-data range reappears as II.
            params = dataclasses.replace(params, dismissed_insufficient=[])
        proposal = [e for e in existing_events
                    if e.get("source") == schema.EVENT_SOURCE_CLIENT]
        service = self.model.depth_service()
        route = self.model.route

        def position_fn(kp: float):
            point = route.point_at_kp(kp, clamp=True) if route else None
            return (point.y(), point.x()) if point is not None else (None, None)

        def depth_fn(kp: float):
            point = route.point_at_kp(kp, clamp=True) if route else None
            if point is None or not service.is_available():
                return None
            return service.sample(point.y(), point.x())

        output = generation.generate(
            params, acquisitions,
            existing_events=existing_events,
            position_fn=position_fn, depth_fn=depth_fn,
            previous_sections=previous_sections,
            proposal_events=proposal or None,
            plan_id=self.model.plan_id, generation_id=generation_id,
            depth_at=self.model.depth_at_kp,
            # Reuse the fire-bar resolution — resolving the identical stack
            # twice per Generate was the largest main-thread duplicate.
            resolution=(resolved, influence, nodata, warnings))

        fingerprints = {str(r.rule_row.get("rule_id")): r.cache_key
                        for r in task.results}
        if self.model.apply_generation(output, params,
                                       [dict(r.rule_row) for r in task.results],
                                       fingerprints, generation_id):
            self.builder_tab.show_diff(output.summary, output.proposal_diff)
            status = ("Fresh regeneration complete — previous state is in "
                      "the change log (Review & Export)."
                      if self._generate_fresh else "Generation complete.")
            if output.warnings:
                status += "  " + "  ·  ".join(output.warnings[:3])
            self.builder_tab.analysis_finished(status)
            self._refresh_profile()
        else:
            self.builder_tab.analysis_finished("Generation could not be saved.")

    # -- profile pane ---------------------------------------------------------
    def edit_profile_guides(self):
        if not self.model.plan:
            return
        from .profile_guides_ui import ProfileGuidesDialog
        header = dict(self.model.plan)
        _rows, columns, _draft = self.bas_tab.profile_rows()
        dialog = ProfileGuidesDialog(self.model.profile_guides(), columns, self)
        if qt_exec(dialog) == DIALOG_ACCEPTED and header.get("plan_id") == self.model.plan_id:
            values = dialog.settings()
            # Earlier editors replace profile_guides when saving their dialog.
            # Keep new display settings in their own sibling dictionary.
            extra = dict(self.model._display_settings().get("profile_bas_display") or {})
            extra.update({k: values.pop(k) for k in ("surface_class", "bas_target")})
            self.model.update_gen_params({"profile_guides": values, "profile_bas_display": extra}, reason="Profile display guides",
                                         stale=False, expected_header=header)

    def _refresh_depth_guides(self):
        from .profile_guides import BAS_DEPTHS, DEPTH_LABELS, DepthBand, prediction_runs, surface_class_runs

        settings = self.model.profile_guides()
        panels = {"ground": {}, "long": {}}
        notices = {"ground": [], "long": []}
        rows, columns, draft = [], [], False
        surface = settings.get("surface_class") or ""
        if surface or any((settings.get(key) or {}).get(panel) for key in BAS_DEPTHS for panel in panels):
            rows, columns, draft = self.bas_tab.profile_rows()
        keys = {c["key"] for c in columns}
        scope = self.model._scope_bounds()
        scope = scope if scope[1] > scope[0] else None
        ranges, issue = [], ""
        if surface:
            if surface in keys:
                ranges, issue = surface_class_runs(rows, surface, scope)
                if not ranges and not issue:
                    issue = "no classified intervals in scope"
            else:
                issue = "mapped column missing"
            for messages in notices.values():
                if draft:
                    messages.append("BAS draft")
                if issue:
                    messages.append(f"Seabed strip: {issue}")
        self.profile.set_surface_classes(ranges, self.model.ground_classes)
        for key in BAS_DEPTHS:
            mapping = settings.get(key) or {}
            visible = [panel for panel in panels if mapping.get(panel)]
            if not visible:
                continue
            if any(key_ not in keys for key_ in (mapping.get("value"), mapping.get("maximum")) if key_):
                runs, issue = [], "mapped column missing"
            else:
                runs, issue = prediction_runs(rows, mapping, scope)
                if not runs and not issue:
                    issue = "no values in the plan scope"
            for panel in visible:
                panels[panel][key] = runs
                if draft and "BAS draft" not in notices[panel]:
                    notices[panel].append("BAS draft")
                if issue:
                    notices[panel].append(f"{DEPTH_LABELS[key]} omitted: {issue}")
        if settings.get("target", {}).get("long"):
            panels["long"]["target"] = [(a, b, DepthBand(d, d)) for a, b, d in self.model.target_runs() if d is not None and d > 0]
        ground = self.ground_tab.plot
        previous_max = ground.guides.maximum
        ground.guides.set_runs(panels["ground"], notices=notices["ground"])
        if ground.guides.maximum != previous_max:
            ground._fit_depth()
        profile = self._guide_profile
        if profile is None and any(panels["long"].values()):
            notices["long"].append("A current bathymetry profile is required")
        self.profile.guides.set_runs(panels["long"] if profile else {}, profile, notices["long"])

    def _refresh_slope_limits(self):
        from .profile_guides import slope_runs
        settings = self.model.profile_guides()
        source = {"tool": "Tool configuration", "manual": "Manual"}.get(settings.get("slope_mode"), "")
        self.profile.set_slope_limits(slope_runs(settings, self.model.plan, self.model.sections, self.model.tools), source)

    def _refresh_profile(self) -> None:
        """Show the persisted plan profile; sample only when none exists.

        Sample-once contract: the stored samples are reused (and marked
        stale when route/bathymetry/scope/cross offset change) — nothing
        resamples without the user clicking Resample profile, except the
        automatic first build for a plan that has never been sampled.
        """
        plan = self.model.plan
        self._guide_profile = None
        self._guides_soon()
        self._cancel_profile_refresh(silent=True)
        self._profile_generation += 1
        self._refresh_cable_type_bar(self.cable_type_toggle.isChecked())
        if not plan or self.model.route is None:
            self._profile_scope_key = None
            self._lane_rpl_key = None
            self._lane_rpl_rows = []
            self._lane_rpl_issue = ""
            self.profile.clear()
            self.profile_status.setText(
                self.model.route_error or "Select a plan route to display its profile.")
            return
        self.profile.set_route_extent(self.model.route.start_kp_km, self.model.route.end_kp_km)
        params = self.model.gen_params()
        scope = params.scope
        if params.scope_end_kp > params.scope_start_kp:
            bounds = scope.start_km, scope.end_km
        else:
            # Preview the route until a scope is applied. Do not use the
            # generation engine's epsilon-sized placeholder as a viewport.
            bounds = self.model.route.start_kp_km, self.model.route.end_kp_km
        scope_key = self.model.plan_id, self.model.route_geometry_fingerprint(), bounds
        if self._profile_scope_key != scope_key:
            self.profile.set_scope(*bounds)
            self._profile_scope_key = scope_key
        # Replaced with the stored profile's actual resolution when it is
        # displayed. This fallback covers the empty/loading state.
        self.profile.set_slope_window_m(
            self.model.resolve_profile_step_m(params))
        self.profile.set_profile([])
        self.profile.set_slope_series([], [], [])
        self._refresh_profile_overlays()
        self._refresh_profile_events()
        self._refresh_profile_sections()
        config = self.model.depth_config()
        if not config.is_configured():
            self.profile_status.setText(
                "No manual bathymetry configured. Choose a raster or contour source on Inputs.")
            return
        if scope.length_km <= 0:
            self.profile_status.setText("Set a non-zero scope to display the bathymetry profile.")
            return
        stored = self.model.bathy_profile
        if stored is not None and stored.kps:
            self._display_stored_profile(
                stored, params, reasons=self.model.profile_stale_reasons())
            return
        self.profile_status.setText(
            "No stored bathymetry profile — configure and rebuild it on the "
            "Bathymetry Profile tab.")
        self.profile_tab.refresh()

    def _display_stored_profile(self, profile: profile_data.PlanProfile,
                                params: generation.GenParams,
                                stale: bool = False,
                                reasons: Optional[List[str]] = None) -> None:
        self.profile.set_profile(profile.samples())
        self.profile.set_slope_window_m(profile.step_m)
        self._set_slope_series(profile, params)
        date = (profile.sampled_utc or "")[:16].replace("T", " ")
        text = (f"Plan profile — {profile.sample_count:,} stations at "
                f"{profile.step_m:g} m")
        text += ", local slope at native resolution; full supported baselines"
        if profile.cross_offset_m > 0:
            text += f", cross ±{profile.cross_offset_m:g} m"
        if date:
            text += f", sampled {date} UTC"
        reasons = list(reasons or [])
        if stale and not reasons:
            reasons = ["the inputs changed since sampling"]
        self._guide_profile = None if reasons else profile
        self._guides_soon()
        if reasons:
            text = ("Out of date — " + "; ".join(reasons)
                    + ". Rebuild on the Bathymetry Profile tab. " + text)
        self.profile_status.setStyleSheet(ui_helpers.status_style("warn") if reasons else "")
        self.profile_status.setText(text)
        self.profile_tab.refresh()
        self._refresh_tab_badges()

    def _set_slope_series(self, profile: profile_data.PlanProfile,
                          params: generation.GenParams) -> None:
        # Local terrain slope follows the persisted bathymetry profile. Rules
        # with an explicit slope_window_m intentionally evaluate over that
        # requested vehicle footprint; Auto rules use this local series scale.
        half_km = 0.0  # automatic, respecting each native source
        long_series, cross_series, abs_series = profile.slope_series(
            half_km, params.direction)
        self.profile.set_slope_series(long_series, cross_series, abs_series,
                                      list(zip(profile.kps, profile.cross_max_deg)))

    def _show_planning_tab(self, page) -> None:
        self.workflow_tabs.setCurrentIndex(0)
        if self._pane_mode == "profiles":
            self._set_pane_mode("split")
        self.tabs.setCurrentWidget(page)

    def _toggle_profiles(self) -> None:
        self._set_pane_mode("split" if self._pane_mode == "tables" else "tables")

    def _toggle_profile_focus(self) -> None:
        self._set_pane_mode("split" if self._pane_mode == "profiles" else "profiles")

    def _set_pane_mode(self, mode) -> None:
        if self._pane_mode == "split" and all(self.splitter.sizes()):
            self._split_sizes = self.splitter.sizes()
        self._pane_mode = mode
        folded = mode == "tables"
        focused = mode == "profiles"
        self.tabs.setVisible(not focused)
        self.profile_scroll.setVisible(not folded)
        self.profile_pane.layout().activate()
        self.splitter.handle(1).setEnabled(not folded)
        self.splitter.setStretchFactor(1, 0 if folded else 1)
        self.profile_fold.setArrowType(Qt.ArrowType.RightArrow if folded else Qt.ArrowType.DownArrow)
        self.profile_fold.setToolTip("Show profiles" if folded else "Collapse profiles to give the planning table more room")
        self.profile_expand.setText("Restore split" if focused else "Expand")
        self.profile_expand.setToolTip("Show the planning table and profiles together" if focused
                                      else "Give profiles all the space in Planning")
        if folded:
            header_height = self.profile_header.sizeHint().height()
            self.splitter.setSizes([max(1, self.splitter.height() - self.splitter.handleWidth() - header_height),
                                    header_height])
        elif not focused:
            self.splitter.setSizes(self._split_sizes)

    def _save_dock_splitter_state(self, *_args) -> None:
        if self._pane_mode != "split" or not all(self.splitter.sizes()):
            return
        QSettings().setValue(
            "SubseaCableTools/BurialPlanner/dock_splitter_state",
            self.splitter.saveState())

    def _set_profile_layout(self, mode, remember=True):
        if mode not in ("bathy", "ground", "stacked", "slope"):
            mode = "bathy"
        for action, checked in ((self.bathy_toggle, mode in ("bathy", "stacked")),
                                (self.ground_toggle, mode in ("ground", "stacked")),
                                (self.slope_toggle, mode == "slope" or self.slope_toggle.isChecked())):
            previous = action.blockSignals(True)
            action.setChecked(checked)
            action.blockSignals(previous)
        self._apply_plot_selection(remember=remember)

    def _apply_plot_selection(self, _checked=False, *, remember=True):
        actions = (self.bathy_toggle, self.slope_toggle, self.ground_toggle)
        bathy, slope, ground = [a.isChecked() for a in actions]
        count = sum((bathy, slope, ground))
        if not count:
            self._set_profile_layout("bathy", remember)
            return
        for action in actions:
            action.setEnabled(not action.isChecked() or count > 1)
        self.ground_tab.place_plot(self.profile.ground_layout if ground else None)
        self.profile.set_detail_plots(bathy, slope, ground, self.ground_tab.plot.plot)
        self.profile_drag_toggle.setEnabled(bathy)
        self._style_view_button(bathy and self.profile_drag_toggle.isChecked())
        if remember:
            if bathy:
                mode = "stacked" if ground else "bathy"
            else:
                mode = "ground" if ground else "slope"
            QSettings().setValue("SubseaCableTools/BurialPlanner/profile_layout", mode)
            QSettings().setValue("SubseaCableTools/BurialPlanner/slope_panel_visible", slope)

    def _resample_profile(self) -> None:
        self._cancel_profile_refresh(silent=True)
        self._profile_generation += 1
        self._start_profile_sampling()

    def request_profile_resample(self) -> None:
        """Public workflow action used by the Bathymetry Profile tab."""
        self._resample_profile()

    def _start_profile_sampling(self) -> None:
        """One background sampling pass over the scope (+ one-step margin)."""
        if not self.model.plan or self.model.route is None:
            return
        if self._analysis_running():
            self.profile_status.setText(
                "Wait for the running analysis to finish (or stop it) "
                "before resampling the profile.")
            return
        self.model.invalidate_depth_cache()
        config = self.model.depth_config()
        if not config.is_configured():
            return
        params = self.model.gen_params()
        scope = params.scope
        generation_id = self._profile_generation
        # Step follows the data: manual override, else the smallest
        # configured raster cell size (finer stations only re-read the same
        # cells). Clamped to the analysis step and a ~500k-station ceiling.
        step_m = self.model.resolve_profile_step_m(params)
        margin_km = max(params.coarse_step_m, 1.0) / 1000.0
        start_kp = max(self.model.route.start_kp_km, scope.start_km - margin_km)
        end_kp = min(self.model.route.end_kp_km,
                     scope.end_km + margin_km)

        # Identity captured before sampling starts: if a bathymetry file is
        # replaced on disk mid-run (no model signal fires), the stored
        # profile must not claim currency against data its samples never
        # came from.
        self._profile_identity = self.model.profile_identity()
        # DepthSnapshot only clones providers/feature sources here.  Contour
        # iteration, indexing and all route sampling happen inside QgsTask.
        snapshot = analysis_task.DepthSnapshot(config, QgsProject.instance())
        task = analysis_task.ProfileSamplingTask(
            self.model.route, snapshot, start_kp, end_kp, step_m,
            lambda finished, token=generation_id: self._profile_finished(finished, token),
            distance=self.model.distance,
            cross_offset_m=self.model.resolve_cross_offset_m(params))
        self._profile_task = task
        task.progressMessage.connect(
            lambda message, active=task: self._profile_message(active, message))
        task.progressChanged.connect(
            lambda pct, active=task: self._profile_progress_changed(active, pct))
        self.profile_progress.setValue(0)
        self.profile_progress.setVisible(True)
        self.profile_cancel.setVisible(True)
        self.profile_status.setStyleSheet("")
        self.profile_status.setText("Sampling plan profile…")
        self.profile_tab.set_runtime_status("Sampling plan profile…")
        QgsApplication.taskManager().addTask(task)

    def _profile_message(self, task: analysis_task.ProfileSamplingTask,
                         message: str) -> None:
        if self._profile_task is task:
            self.profile_status.setText(message)
            self.profile_tab.set_runtime_status(message)

    def _profile_progress_changed(self, task: analysis_task.ProfileSamplingTask,
                                  pct: float) -> None:
        if self._profile_task is task:
            self.profile_progress.setValue(int(pct))

    def _cancel_profile_refresh(self, _checked=False, silent: bool = False) -> None:
        task = self._profile_task
        if task is not None:
            task.cancel()
            self._profile_task = None
            if not silent:
                self.profile_status.setText("Profile refresh stopping…")
                self.profile_tab.set_runtime_status("Profile refresh stopping…")
        self.profile_progress.setVisible(False)
        self.profile_cancel.setVisible(False)

    def _profile_finished(self, task: analysis_task.ProfileSamplingTask,
                          generation_id: int) -> None:
        if generation_id != self._profile_generation:
            return  # superseded by a newer refresh, or discarded on close
        self.profile_progress.setVisible(False)
        self.profile_cancel.setVisible(False)
        if self._profile_task is not task:
            # Stopped by the user: samples finished before the stop took
            # effect are not wanted either — the stored profile stays.
            self.profile_status.setText(
                "Profile sampling cancelled — stored samples unchanged.")
            self.profile_tab.refresh()
            return
        self._profile_task = None
        if task.cancelled:
            self.profile_status.setText(
                "Profile sampling cancelled — stored samples unchanged.")
            self.profile_tab.refresh()
            return
        if task.error:
            self.profile_status.setText(f"Profile sampling failed: {task.error}")
            self.profile_tab.set_runtime_status(
                f"Profile sampling failed: {task.error}")
            return
        if not task.series:
            # Nothing sampled — do not overwrite any stored profile with an
            # empty one; the user fixes the bathymetry config and resamples.
            self.profile_status.setText(
                "Bathymetry sources have no coverage within the selected "
                "scope. Check the bathymetry configuration on Inputs, then "
                "rebuild on Bathymetry Profile.")
            self.profile_tab.refresh()
            return
        params = self.model.gen_params()
        identity = getattr(self, "_profile_identity", None) or \
            self.model.profile_identity()
        if identity["route_geom_fingerprint"] != self.model.route_geometry_fingerprint():
            self.profile_status.setText("The route changed during sampling. Rebuild the profile for the current route.")
            self.profile_tab.set_runtime_status(self.profile_status.text())
            return
        profile = profile_data.PlanProfile(
            step_m=task.step_m,
            cross_offset_m=task.cross_offset_m,
            scope_start_kp=params.scope.start_km,
            scope_end_kp=params.scope.end_km,
            route_fingerprint=identity["route_fingerprint"],
            depth_fingerprint=identity["depth_fingerprint"],
            route_geom_fingerprint=identity["route_geom_fingerprint"],
            depth_layers=identity["depth_layers"],
            depth_signature=identity["depth_signature"],
            depth_layer_names=identity["depth_layer_names"],
            kp_path=identity.get("kp_path", ""),
            sampled_utc=schema.utc_now_iso(),
            kps=task.kps, depths=task.depths,
            source_ids=task.source_ids, cell_sizes_m=task.cell_sizes_m, cross_max_deg=task.cross_max_deg,
            port_depths=task.port_depths, stbd_depths=task.stbd_depths)
        if not self.model.save_profile(profile):
            message = "Profile sampling finished, but saving failed — stored profile unchanged."
            self.profile_status.setText(message)
            self.profile_tab.set_runtime_status(message)
            return
        self.model.invalidate_depth_cache()
        self._display_stored_profile(
            profile, params, reasons=self.model.profile_stale_reasons())

    def _refresh_profile_overlays(self) -> None:
        self.profile.set_overlays(self.model.display_context(),
                                  self._rule_names())
        self.profile.set_hazards(self.model.hazards, self.model.risk_scale())

    def _rule_names(self) -> Dict[str, str]:
        return {str(r.get("rule_id")): (r.get("name") or "criterion")
                for r in self.model.rules}

    def _refresh_profile_events(self) -> None:
        self._refresh_rpl_lane()
        self.profile.set_events(
            self.model.events, self.model.label_method,
            editable=self.profile_drag_toggle.isChecked(),
            labels=self.model.event_labels())

    def _sync_lane_filters(self):
        for key, action in self._plan_lane_filters.items():
            action.setChecked(self.profile.overlay_visible(key))
        has_rpl = self.model.route is not None and bool(self.model.resolved_rpl_id)
        notice = self._lane_rpl_issue if has_rpl else "RPL events require a registered plan route."
        self._rpl_notice.setText(notice)
        self._rpl_notice.setVisible(bool(notice))
        self._rpl_review.setEnabled(has_rpl)
        for action in self._rpl_filters.values():
            action.setEnabled(has_rpl)

    def _refresh_cable_type_bar(self, checked):
        ranges = self.model.cable_type_ranges
        self.cable_type_toggle.setEnabled(bool(ranges))
        self.cable_type_toggle.setToolTip(
            "Show the route's cable types by KP. Hover for the range or click to go to that KP."
            if ranges else "Available when the plan's registered RPL has cable types on its legs.")
        layer = None
        store = self.model.workbench_store
        if checked and ranges and store is not None and self.model.resolved_rpl_id and not self._suspended:
            try:
                rpl = store.get_rpl(self.model.resolved_rpl_id) or {}
                if store.gpkg_path and rpl.get("lines_layer"):
                    layer = wb_project_layers.find_layer(QgsProject.instance(), store.gpkg_path, rpl["lines_layer"])
            except Exception:
                log_exception("Burial Planner: could not read the route layer style")
        self._watch_cable_style(layer)
        self._draw_cable_type_bar()

    def _watch_cable_style(self, layer):
        previous = self._cable_style_layer
        if previous is layer:
            return
        if previous is not None and not _sip_isdeleted(previous):
            previous.styleChanged.disconnect(self._draw_cable_type_bar)
        self._cable_style_layer = layer
        if layer is not None:
            layer.styleChanged.connect(self._draw_cable_type_bar)

    def _draw_cable_type_bar(self):
        from ..workbench.layer_style import layer_cable_type_colours
        ranges = self.model.cable_type_ranges if self.cable_type_toggle.isChecked() else []
        layer = self._cable_style_layer
        colours = layer_cable_type_colours(layer) if layer is not None and not _sip_isdeleted(layer) else {}
        self.profile.set_cable_type_ranges(ranges, colours)

    def _edit_cable_type_colours(self):
        from ..workbench.cable_type_dialog import edit_cable_type_colours
        edit_cable_type_colours(self.model.workbench_store, self)

    def _event_choices(self):
        by_revision = self.model._display_settings().get("rpl_event_display") if self.model.plan else None
        return by_revision if isinstance(by_revision, dict) else {}

    def _event_groups(self):
        return {key for key, action in self._rpl_filters.items() if action.isChecked()}

    def invalidate_rpl_lane(self, *_args):
        self._lane_rpl_key = None
        if self.model.workbench_store is not None:
            self.model.workbench_store.clear_cache()
        self._refresh_rpl_lane()

    def _review_rpl_events(self):
        from .profile_panels import read_rpl_lane_events
        from .rpl_event_review import EventReviewDialog

        revision = self.model.resolved_rpl_id
        if not (self.model.plan and self.model.route is not None and revision):
            return
        header = dict(self.model.plan)
        by_revision = dict(self._event_choices())
        config = by_revision.get(revision) or {}
        try:
            self.model.workbench_store.clear_cache()
            rows = read_rpl_lane_events(self.model)
            dialog = EventReviewDialog(self.model, rows, self._event_groups(), config, self)
        except Exception as exc:
            log_exception("Burial Planner: could not review the plan RPL")
            QMessageBox.warning(self, "Review RPL events", str(exc))
            return
        if qt_exec(dialog) != DIALOG_ACCEPTED or self.model.plan_id != header["plan_id"] or self.model.resolved_rpl_id != revision:
            return
        chosen = dialog.choices()
        if chosen != {"fit_id": config.get("fit_id") or "", "overrides": config.get("overrides") or {}}:
            by_revision[revision] = dict(config, **chosen)
            if not self.model.update_gen_params({"rpl_event_display": by_revision}, reason="Profile RPL event choices",
                                                stale=False, expected_header=header):
                return
        self._lane_rpl_key = None
        if self.event_lane_toggle.isChecked():
            self._refresh_rpl_lane()
        else:
            self.event_lane_toggle.setChecked(True)

    def _refresh_rpl_lane(self, *_args):
        selected = self._event_groups()
        config = self._event_choices().get(self.model.resolved_rpl_id) or {}
        overrides = config.get("overrides") or {}
        fit_id = config.get("fit_id") or ""
        if not (self.event_lane_toggle.isChecked() and (selected or any(overrides.values()))
                and self.model.route is not None and self.model.resolved_rpl_id):
            self._lane_rpl_key = None
            self._lane_rpl_rows = []
            self._lane_rpl_issue = ""
            self.profile.set_rpl_lane_events([])
            return
        key = (self.model.route, self.model.resolved_rpl_id, fit_id)
        if key != self._lane_rpl_key:
            from .profile_panels import read_rpl_lane_events
            try:
                self._lane_rpl_rows = read_rpl_lane_events(self.model)
                self._lane_rpl_issue = ""
            except Exception:
                log_exception("Burial Planner: could not display the plan RPL events")
                self._lane_rpl_rows = []
                self._lane_rpl_issue = "Could not read events from this RPL."
            if fit_id:
                from .rpl_lane import read_fit_bodies
                try:
                    fitted, warning = read_fit_bodies(self.model, fit_id)
                    self._lane_rpl_rows.extend(fitted)
                    self._lane_rpl_issue = " ".join(filter(None, (self._lane_rpl_issue, warning)))
                except Exception:
                    log_exception("Burial Planner: could not display the selected assembly fit")
                    self._lane_rpl_issue = "Assembly fit unavailable. Review RPL events and bodies to choose a source."
            if not self._lane_rpl_issue and not any(r.event for r in self._lane_rpl_rows):
                self._lane_rpl_issue = "No located events. Open Review RPL events and bodies to inspect the source."
            self._lane_rpl_key = key
        self.profile.set_rpl_lane_events([r.event for r in self._lane_rpl_rows if r.shown(overrides, selected, fit_id)])

    def _refresh_profile_sections(self) -> None:
        self.profile.set_sections(self.model.sections)

    def _profile_drag_toggled(self, enabled: bool) -> None:
        QSettings().setValue(
            "SubseaCableTools/BurialPlanner/profile_drag_enabled", bool(enabled))
        self._style_view_button(enabled)
        self._refresh_profile_events()

    def _style_view_button(self, drag_enabled: bool) -> None:
        """Amber View button = event dragging is live (edit mode warning)."""
        self.view_button.setStyleSheet(
            f"color: {ui_helpers.color('warn')}; font-weight: 600;"
            if drag_enabled else "")

    def _goto_kp_entered(self) -> None:
        text = (self.goto_kp_edit.text() or "").lower().replace("kp", "")
        text = text.replace(",", ".").strip()
        try:
            kp = float(text)
        except ValueError:
            return
        self.goto_kp(kp)

    def _export_profile_image(self) -> None:
        """Save the profile pane (as displayed) to a PNG file."""
        pixmap = self.profile.grab()
        if pixmap.isNull():
            QMessageBox.warning(self, "Burial Planner",
                                "The profile pane could not be captured.")
            return
        name = schema.sanitize_slug(
            (self.model.plan.get("name") or "profile")) + "_profile.png"
        path, _filter = QFileDialog.getSaveFileName(
            self, "Export profile image", name, "PNG (*.png)")
        if not path:
            return
        if not pixmap.save(path, "PNG"):
            QMessageBox.warning(self, "Burial Planner",
                                f"Could not write the image:\n{path}")

    def _on_profile_event_moved(self, event_id: str, new_kp: float) -> None:
        # Same confirmation as table KP edits: the dialog shows the exact
        # (editable) KP plus an optional reason; Cancel snaps the line back.
        if not self.builder_tab.confirm_move_event(event_id,
                                                   round(new_kp, 3)):
            self.profile.revert_event_line(event_id)

    def _on_profile_double_clicked(self, kp: float) -> None:
        """Double-click on the profile primes the Plan Builder add-event KP."""
        if not self.model.plan:
            return
        self.builder_tab.set_add_kp(kp)
        self._show_planning_tab(self.builder_tab)
        self.goto_kp(kp)

    # -- KP picking -----------------------------------------------------------
    def pick_kp_on_map(self, callback, prompt: str = "",
                       on_finished=None) -> bool:
        """One-shot map tool: snap a canvas click to the route, deliver its KP.

        Restores the previously active map tool on pick, right-click or Esc.
        ``on_finished`` (if given) runs when the pick ends for any reason —
        picked, cancelled or the user switching tools — after the previous
        map tool is restored (modal callers re-show themselves with it).
        """
        if self.canvas is None:
            return False
        if self.model.route is None:
            QMessageBox.warning(self, "Burial Planner",
                                self.model.route_error
                                or "Set the plan's route on the Inputs tab first.")
            return False
        from .kp_pick_tool import KpPickTool

        previous = self.canvas.mapTool()

        def restore() -> None:
            self._pick_tool = None
            try:
                if self.canvas.mapTool() is tool:
                    if previous is not None:
                        self.canvas.setMapTool(previous)
                    else:
                        self.canvas.unsetMapTool(tool)
            except (AttributeError, RuntimeError):
                pass
            if on_finished is not None:
                try:
                    on_finished()
                except Exception:
                    log_exception("Burial Planner: map-pick completion "
                                  "callback failed")

        tool = KpPickTool(self.canvas, self.model.route, callback, restore)
        self._pick_tool = tool
        self.canvas.setMapTool(tool)
        if prompt and self.iface is not None:
            try:
                from ..qgis_compat import MESSAGE_INFO

                self.iface.messageBar().pushMessage(
                    "Burial Planner", prompt, MESSAGE_INFO, 4)
            except Exception:
                log_exception("Burial Planner: pick prompt not shown",
                              level=logging.DEBUG)
        return True

    def pick_route_offset_on_map(self, callback, prompt: str = "",
                                 on_finished=None) -> bool:
        """Multi-shot map tool delivering (KP, signed DCC) per click.

        Used by Installation Paths to place path adjustments: each click
        reports the nearest route KP and the click's cross-course offset
        (positive = port of travel). Right-click or Esc ends the picking
        and restores the previously active map tool.
        """
        if self.canvas is None:
            return False
        if self.model.route is None:
            QMessageBox.warning(self, "Burial Planner",
                                self.model.route_error
                                or "Set the plan's route on the Inputs tab first.")
            return False
        from .kp_pick_tool import RouteOffsetPickTool

        previous = self.canvas.mapTool()

        def restore() -> None:
            self._pick_tool = None
            try:
                if self.canvas.mapTool() is tool:
                    if previous is not None:
                        self.canvas.setMapTool(previous)
                    else:
                        self.canvas.unsetMapTool(tool)
            except (AttributeError, RuntimeError):
                pass
            if on_finished is not None:
                try:
                    on_finished()
                except Exception:
                    log_exception("Burial Planner: map-pick completion "
                                  "callback failed")

        tool = RouteOffsetPickTool(self.canvas, self.model.route, callback,
                                   direction=self.model.direction,
                                   on_finished=restore)
        self._pick_tool = tool
        self.canvas.setMapTool(tool)
        if prompt and self.iface is not None:
            try:
                from ..qgis_compat import MESSAGE_INFO

                self.iface.messageBar().pushMessage(
                    "Burial Planner", prompt, MESSAGE_INFO, 6)
            except Exception:
                log_exception("Burial Planner: pick prompt not shown",
                              level=logging.DEBUG)
        return True

    # -- map sync -------------------------------------------------------------
    def _canvas_transform(self):
        """WGS84 → canvas transform, cached per destination CRS.

        Rebuilding a QgsCoordinateTransform on every hover was a hidden
        PROJ lookup per mouse move.
        """
        from qgis.core import QgsCoordinateReferenceSystem

        dest = self.canvas.mapSettings().destinationCrs()
        cached = getattr(self, "_canvas_transform_cache", None)
        if cached is not None and cached[0] == dest.authid():
            return cached[1]
        transform = QgsCoordinateTransform(
            QgsCoordinateReferenceSystem("EPSG:4326"), dest,
            QgsProject.instance())
        self._canvas_transform_cache = (dest.authid(), transform)
        return transform

    def _canvas_point(self, kp: float):
        if self.model.route is None or self.canvas is None:
            return None
        point = self.model.route.point_at_kp(kp, clamp=True)
        if point is None:
            return None
        try:
            return self._canvas_transform().transform(point)
        except QgsCsException:
            log_exception("Burial Planner: KP marker transform failed",
                          level=logging.DEBUG)
            return point

    def _ensure_marker(self):
        if self._marker is None or _sip_isdeleted(self._marker):
            self._marker = QgsVertexMarker(self.canvas)
            self._marker.setColor(Qt.GlobalColor.blue)
            self._marker.setIconSize(12)
            self._marker.setIconType(QgsVertexMarker.ICON_CROSS)
            self._marker.setPenWidth(2)
        return self._marker

    def sync_hover_kp(self, kp: float, *, sync_ground: bool = True) -> None:
        """Synchronise KP cursors without panning or re-emitting hover signals."""
        self.profile.focus_kp(kp)
        self._on_profile_hover(kp, sync_ground=sync_ground)

    def _on_profile_hover(self, kp: float, *, sync_ground: bool = True) -> None:
        if self._suspended or self._shutting_down:
            return  # a queued hover may arrive just after closing the dock
        self.rules_tab.overview.set_hover_kp(kp)
        self.rules_tab._fire_hover.set_hover_kp(kp)
        self.risk_tab._fire_hover.set_hover_kp(kp)
        self.risk_tab.overview.set_hover_kp(kp)
        try:
            if sync_ground:
                self.ground_tab.sync_kp(kp)
        except Exception:
            log_exception("Burial Planner: ground plot hover sync failed",
                          level=logging.DEBUG)
        point = self._canvas_point(kp)
        if point is None:
            return
        marker = self._ensure_marker()
        marker.setCenter(point)
        marker.show()
        self._update_footprint(kp)

    def highlight_kp(self, kp: float) -> None:
        point = self._canvas_point(kp)
        if point is None:
            return
        marker = self._ensure_marker()
        marker.setCenter(point)
        marker.show()
        self._update_footprint(kp)

    def flash_point(self, lon: float, lat: float) -> None:
        """Ring a CPT (or any WGS84 position) on the map; pan to it when it
        is outside the view."""
        if self.canvas is None:
            return
        try:
            point = self._canvas_transform().transform(QgsPointXY(float(lon), float(lat)))
        except (QgsCsException, TypeError, ValueError):
            log_exception("Burial Planner: CPT marker transform failed", level=logging.DEBUG)
            return
        if self._cpt_marker is None or _sip_isdeleted(self._cpt_marker):
            self._cpt_marker = QgsVertexMarker(self.canvas)
            self._cpt_marker.setColor(QColor("#7a1f5c"))
            self._cpt_marker.setIconSize(18)
            self._cpt_marker.setIconType(QgsVertexMarker.ICON_CIRCLE)
            self._cpt_marker.setPenWidth(3)
        self._cpt_marker.setCenter(point)
        self._cpt_marker.show()
        if not self.canvas.extent().contains(point):
            self.canvas.setCenter(point)
            self.canvas.refresh()

    # -- tool footprint overlay ----------------------------------------------
    def _footprint_toggled(self, checked: bool) -> None:
        QSettings().setValue(
            "SubseaCableTools/BurialPlanner/tool_footprint_visible",
            bool(checked))
        if not checked:
            self._hide_footprint()

    @staticmethod
    def _hide_band(band) -> None:
        if band is not None and not _sip_isdeleted(band):
            try:
                band.hide()
            except (AttributeError, RuntimeError):
                pass

    def _hide_footprint(self) -> None:
        self._hide_band(self._footprint_band)
        self._hide_band(self._vessel_band)

    def _clear_footprint_cache(self) -> None:
        self._footprint_cache = {}
        self._path_points_cache = {}
        self._path_snap_cache = {}
        self._vessel_outline_cache = {}
        self._hide_footprint()

    def _ensure_outline_band(self, attr: str, geom_type, color: QColor):
        band = getattr(self, attr)
        if band is None or _sip_isdeleted(band) \
                or getattr(band, "_bp_geom_type", None) != geom_type:
            if band is not None:
                _remove_canvas_item(band)
            band = QgsRubberBand(self.canvas, geom_type)
            band.setStrokeColor(color)
            band.setFillColor(QColor(color.red(), color.green(),
                                     color.blue(), 60))
            band.setWidth(2)
            band._bp_geom_type = geom_type
            setattr(self, attr, band)
        return band

    def _ensure_footprint_band(self, geom_type):
        return self._ensure_outline_band("_footprint_band", geom_type,
                                         QColor(31, 119, 180))

    def _path_display_parts(self):
        """Paired tool and tow tracks with their saved deployment limits."""
        result = self.model.path_result or {}
        path_id = str(result.get("path_id") or "")
        if not path_id or not result.get("tool_path_wkt"):
            return []
        cached = self._path_points_cache.get(path_id)
        if cached is None:
            cached = []
            tool_lines = path_data.lines_from_wkt(result["tool_path_wkt"])
            barge_lines = path_data.lines_from_wkt(result.get("barge_track_wkt"))
            runs = path_data.parse_json_field(result, "summary_json", {}).get("plough_runs") or []
            for index, line in enumerate(tool_lines):
                points = path_data.parse_linestring_wkt(line)
                barge = (path_data.parse_linestring_wkt(barge_lines[index])
                         if index < len(barge_lines) else [])
                limits = None
                reverse = False
                if index < len(runs):
                    down, up = runs[index]["pldn_kp"], runs[index]["plup_kp"]
                    limits = (min(down, up), max(down, up))
                    reverse = (up - down) * self.model.direction < 0
                elif len(points) >= 2 and self.model.route is not None:
                    start = self.model.route.kp_at_point(QgsPointXY(*points[0]))
                    end = self.model.route.kp_at_point(QgsPointXY(*points[-1]))
                    reverse = (start is not None and end is not None
                               and (end.kp_km - start.kp_km) * self.model.direction < 0)
                if reverse:
                    points.reverse()
                    barge.reverse()
                cached.append((limits, points, barge))
            self._path_points_cache = {path_id: cached}
            self._path_snap_cache.clear()
        return cached

    def _path_display_points(self, kp=None):
        for limits, points, barge in self._path_display_parts():
            if limits is None or (kp is not None and limits[0] - 1e-9 <= kp <= limits[1] + 1e-9):
                return points, barge
        return [], []

    def _place_body_outline(self, outline, pose, dest_crs):
        try:
            geom, _heading = footprint.place_outline_at(
                outline, *pose, target_crs=dest_crs)
        except Exception:
            log_exception("Burial Planner: outline placement failed",
                          level=logging.DEBUG)
            return None
        return None if geom is None or geom.isEmpty() else geom

    def _update_footprint(self, kp: float) -> None:
        """Draw the effective tool (and towing vessel) outline at kp.

        A saved installation path takes precedence: the tool outline rides
        the generated tool path and the vessel outline rides the barge track
        at the matching tow point.  Without a path the tool outline falls
        back to the RPL, as before.
        """
        if not self.footprint_toggle.isChecked() or self.canvas is None \
                or self.model.route is None:
            return
        tool_points, barge_points = self._path_display_points(kp)
        if not tool_points and self._path_display_parts():
            self._hide_footprint()
            return
        tool_pose = barge_pose = None
        if tool_points:
            anchor = self.model.route.point_at_kp(kp, clamp=True)
            snap = self._snap_to_tool_path(anchor, tool_points) if anchor is not None else None
            if snap is not None:
                tool_pose = self._segment_pose(tool_points, *snap)
                if snap[0] + 1 < len(barge_points):
                    barge_pose = self._segment_pose(barge_points, *snap)
        self._draw_outlines(kp, tool_pose, barge_pose)

    def _draw_outlines(self, kp, tool_pose, barge_pose) -> None:
        """Draw the tool (and vessel) outline bands at the given poses.

        ``tool_pose``/``barge_pose`` are WGS84 ``(anchor, before, after)``
        triplets or ``None``; without a tool pose the tool outline falls
        back to the RPL at ``kp``.  Shared by the profile-hover overlay and
        the follow-cursor overlay.
        """
        if self.canvas is None:
            return
        from ..qgis_compat import GEOMETRY_LINE, GEOMETRY_POLYGON

        dest_crs = self.canvas.mapSettings().destinationCrs()
        tool = None
        if kp is not None:
            tool = tools_mod.tool_at_kp(self.model.sections, self.model.plan,
                                        self.model.tools, kp)
        tool_id = str((tool or {}).get("tool_id") or "")
        wkt = str((tool or {}).get("footprint_wkt") or "")
        tool_shown = False
        if tool_id and wkt:
            outline = self._footprint_cache.get(tool_id)
            if outline is None:
                outline = QgsGeometry.fromWkt(wkt)
                self._footprint_cache[tool_id] = outline
            if outline is not None and not outline.isNull() \
                    and not outline.isEmpty():
                geom = None
                if tool_pose is not None:
                    geom = self._place_body_outline(outline, tool_pose,
                                                    dest_crs)
                if geom is None and kp is not None \
                        and self.model.route is not None:
                    try:
                        geom, _heading = footprint.place_outline(
                            outline, self.model.route, kp,
                            heading_offset_deg=180.0 if self.model.direction < 0 else 0.0,
                            target_crs=dest_crs)
                    except Exception:
                        log_exception("Burial Planner: tool outline "
                                      "placement failed", level=logging.DEBUG)
                        geom = None
                if geom is not None and not geom.isEmpty():
                    geom_type = (GEOMETRY_LINE
                                 if outline.type() == GEOMETRY_LINE
                                 else GEOMETRY_POLYGON)
                    band = self._ensure_footprint_band(geom_type)
                    band.setToGeometry(geom, None)
                    band.show()
                    tool_shown = True
        if not tool_shown:
            self._hide_band(self._footprint_band)

        vessel_shown = False
        if barge_pose is not None:
            vessel = self.model.vessel(str(
                self.model.path_config().get("vessel_id") or ""))
            vessel_id = str((vessel or {}).get("vessel_id") or "")
            vessel_wkt = str((vessel or {}).get("footprint_wkt") or "")
            if vessel_id and vessel_wkt:
                outline = self._vessel_outline_cache.get(vessel_id)
                if outline is None:
                    outline = QgsGeometry.fromWkt(vessel_wkt)
                    self._vessel_outline_cache[vessel_id] = outline
                if outline is not None and not outline.isNull() \
                        and not outline.isEmpty():
                    geom = self._place_body_outline(outline, barge_pose,
                                                    dest_crs)
                    if geom is not None:
                        geom_type = (GEOMETRY_LINE
                                     if outline.type() == GEOMETRY_LINE
                                     else GEOMETRY_POLYGON)
                        band = self._ensure_outline_band(
                            "_vessel_band", geom_type, QColor(122, 61, 184))
                        band.setToGeometry(geom, None)
                        band.show()
                        vessel_shown = True
        if not vessel_shown:
            self._hide_band(self._vessel_band)

    # -- follow-cursor outline overlay ----------------------------------------
    def _cursor_outline_toggled(self, checked: bool) -> None:
        """Attach/detach the passive canvas mouse watcher.

        An event filter on the canvas viewport (never a map tool) so the
        user's active tool — pan, identify, a pick tool — keeps working.
        Nothing is installed while the toggle is off.
        """
        self._cursor_outline_enabled = bool(checked)
        if self.canvas is None:
            return
        viewport = self.canvas.viewport()
        if checked:
            if viewport is not None:
                viewport.installEventFilter(self)
        else:
            if viewport is not None:
                try:
                    viewport.removeEventFilter(self)
                except (AttributeError, RuntimeError):
                    pass
            if self._cursor_outline_timer is not None:
                self._cursor_outline_timer.stop()
            self._cursor_outline_pos = None
            self._hide_footprint()

    def eventFilter(self, obj, event):
        if self._cursor_outline_enabled and self.canvas is not None \
                and not _sip_isdeleted(self.canvas) \
                and obj is self.canvas.viewport():
            try:
                etype = event.type()
                if etype == _EVENT_MOUSE_MOVE:
                    self._cursor_outline_pos = _mouse_event_pos(event)
                    timer = self._cursor_outline_timer
                    if timer is None:
                        timer = QTimer(self)
                        timer.setSingleShot(True)
                        timer.setInterval(30)  # coalesce like profile hover
                        timer.timeout.connect(self._cursor_outline_tick)
                        self._cursor_outline_timer = timer
                    if not timer.isActive():
                        timer.start()
                elif etype == _EVENT_LEAVE:
                    self._cursor_outline_pos = None
                    self._hide_footprint()
            except (AttributeError, RuntimeError):
                pass
        return super().eventFilter(obj, event)

    def _canvas_to_wgs84(self, map_point):
        """Canvas-CRS point → WGS84, cached per destination CRS."""
        from qgis.core import QgsCoordinateReferenceSystem

        dest = self.canvas.mapSettings().destinationCrs()
        if dest.authid() == "EPSG:4326":
            return QgsPointXY(map_point)
        cached = getattr(self, "_canvas_inverse_cache", None)
        if cached is None or cached[0] != dest.authid():
            transform = QgsCoordinateTransform(
                dest, QgsCoordinateReferenceSystem("EPSG:4326"),
                QgsProject.instance())
            cached = (dest.authid(), transform)
            self._canvas_inverse_cache = cached
        try:
            return cached[1].transform(map_point)
        except QgsCsException:
            return None  # cursor outside the CRS's valid area

    def _snap_to_tool_path(self, wgs_point, points):
        """Nearest tool-path segment: ``(index, fraction)`` or ``None``.

        Snapping runs on a longitude-compressed copy of the path held in a
        ``QgsGeometry`` so ``closestSegmentWithContext`` (C++) does the
        per-mouse-move work independently for each deployment.
        """
        if len(points) < 2:
            return None
        result = self.model.path_result or {}
        path_id = str(result.get("path_id") or "")
        key = (path_id, id(points))
        entry = self._path_snap_cache.get(key) if path_id else None
        if entry is None:
            mean_lat = sum(p[1] for p in points) / len(points)
            scale = max(0.05, math.cos(math.radians(min(89.0,
                                                        abs(mean_lat)))))
            geom = QgsGeometry.fromPolylineXY(
                [QgsPointXY(p[0] * scale, p[1]) for p in points])
            entry = (scale, geom)
            if path_id:
                self._path_snap_cache[key] = entry
        scale, geom = entry
        probe = QgsPointXY(float(wgs_point.x()) * scale,
                           float(wgs_point.y()))
        try:
            sqr_dist, min_point, after_vertex, _side = \
                geom.closestSegmentWithContext(probe)
        except (TypeError, ValueError):
            log_exception("Burial Planner: tool-path snap failed",
                          level=logging.DEBUG)
            return None
        if sqr_dist < 0 or after_vertex <= 0:
            return None
        index = min(int(after_vertex) - 1, len(points) - 2)
        ax, ay = points[index][0] * scale, points[index][1]
        bx, by = points[index + 1][0] * scale, points[index + 1][1]
        span = math.hypot(bx - ax, by - ay)
        fraction = 0.0 if span <= 0.0 else min(1.0, max(0.0, math.hypot(
            float(min_point.x()) - ax, float(min_point.y()) - ay) / span))
        return index, fraction

    @staticmethod
    def _segment_pose(points, index: int, fraction: float):
        """WGS84 ``(anchor, before, after)`` interpolated along a segment."""
        a, b = points[index], points[index + 1]
        anchor = QgsPointXY(a[0] + fraction * (b[0] - a[0]),
                            a[1] + fraction * (b[1] - a[1]))
        return anchor, QgsPointXY(a[0], a[1]), QgsPointXY(b[0], b[1])

    def _cursor_outline_tick(self) -> None:
        if not self._cursor_outline_enabled or self.canvas is None \
                or _sip_isdeleted(self.canvas):
            return
        pos = self._cursor_outline_pos
        if pos is None:
            return
        try:
            map_point = self.canvas.getCoordinateTransform() \
                .toMapCoordinates(pos.x(), pos.y())
        except (AttributeError, RuntimeError):
            return
        wgs = self._canvas_to_wgs84(map_point)
        if wgs is None:
            return
        parts = self._path_display_parts()
        cursor_kp = None
        if parts and parts[0][0] is not None:
            hit = self.model.route.kp_at_point(wgs) if self.model.route is not None else None
            cursor_kp = hit.kp_km if hit is not None else None
        tool_points, barge_points = self._path_display_points(cursor_kp)
        if parts and not tool_points:
            self._hide_footprint()
            return
        tool_pose = barge_pose = kp = None
        snap = self._snap_to_tool_path(wgs, tool_points)
        if snap is not None:
            index, fraction = snap
            tool_pose = self._segment_pose(tool_points, index, fraction)
            if index + 1 < len(barge_points):
                barge_pose = self._segment_pose(barge_points, index,
                                                fraction)
            probe = tool_pose[0]
        else:
            probe = wgs
        if self.model.route is not None:
            try:
                hit = self.model.route.kp_at_point(probe)
                if hit is not None and hit.snapped_xy is not None \
                        and math.isfinite(hit.dcc_m):
                    kp = float(hit.kp_km)
            except Exception:
                log_exception("Burial Planner: cursor KP lookup failed",
                              level=logging.DEBUG)
                kp = None
        if tool_pose is None and kp is None:
            self._hide_footprint()
            return
        self._draw_outlines(kp, tool_pose, barge_pose)

    def highlight_range(self, start_kp: float, end_kp: float):
        if self.canvas is None or self.model.route is None:
            return None
        try:
            key = (round(float(start_kp), 9), round(float(end_kp), 9),
                   self.canvas.mapSettings().destinationCrs().authid(),
                   id(self.model.route),
                   round(float(self.model.route.total_length_m), 6))
        except (TypeError, ValueError, AttributeError, RuntimeError):
            return None
        cached = self._highlight_cache
        if cached is not None and cached[0] == key:
            geom = cached[1]
        else:
            geom = self.model.route.extract_segment(start_kp, end_kp)
            if geom is None or geom.isEmpty():
                return None
            try:
                from qgis.core import QgsCoordinateReferenceSystem

                transform = QgsCoordinateTransform(
                    QgsCoordinateReferenceSystem("EPSG:4326"),
                    self.canvas.mapSettings().destinationCrs(),
                    QgsProject.instance())
                geom = type(geom)(geom)
                geom.transform(transform)
            except QgsCsException:
                log_exception("Burial Planner: range highlight transform "
                              "failed", level=logging.DEBUG)
            self._highlight_cache = (key, geom)
        if self._band is None or _sip_isdeleted(self._band):
            self._band = QgsRubberBand(self.canvas, GEOMETRY_LINE)
            self._band.setColor(Qt.GlobalColor.yellow)
            self._band.setWidth(3)
        self._band.setToGeometry(geom, None)
        self._band.show()
        return geom

    def highlight_ranges(self, ranges) -> None:
        """Highlight several KP ranges at once (multi-row table selection).

        One rubber band holding a multi-part line: each range is sliced
        with the indexed ``extract_segment`` and the parts are transformed
        to the canvas CRS in a single pass. Passing an empty list clears.
        """
        cleaned = []
        for entry in ranges or ():
            try:
                start, end = float(entry[0]), float(entry[1])
            except (TypeError, ValueError, IndexError):
                continue
            if math.isfinite(start) and math.isfinite(end)                     and abs(end - start) >= 1e-6:
                cleaned.append((start, end))
        if not cleaned:
            self._hide_band(self._band)
            return
        if len(cleaned) == 1:
            self.highlight_range(*cleaned[0])
            return
        if self.canvas is None or self.model.route is None:
            return
        parts = []
        for start, end in cleaned:
            geom = self.model.route.extract_segment(start, end)
            if geom is not None and not geom.isEmpty():
                parts.append(geom)
        if not parts:
            self._hide_band(self._band)
            return
        try:
            geom = QgsGeometry.collectGeometry(parts)
        except (TypeError, ValueError):
            log_exception("Burial Planner: multi-range highlight fell back "
                          "to the first range", level=logging.DEBUG)
            geom = parts[0]
        try:
            from qgis.core import QgsCoordinateReferenceSystem

            transform = QgsCoordinateTransform(
                QgsCoordinateReferenceSystem("EPSG:4326"),
                self.canvas.mapSettings().destinationCrs(),
                QgsProject.instance())
            geom.transform(transform)
        except QgsCsException:
            log_exception("Burial Planner: range highlight transform failed",
                          level=logging.DEBUG)
        if self._band is None or _sip_isdeleted(self._band):
            self._band = QgsRubberBand(self.canvas, GEOMETRY_LINE)
            self._band.setColor(Qt.GlobalColor.yellow)
            self._band.setWidth(3)
        self._band.setToGeometry(geom, None)
        self._band.show()

    def set_exclusion_preview(self, spans) -> None:
        """Draw KP ranges as temporary highlight bands over the route.

        ``spans``: list of ``(start_kp, end_kp, QColor)``. Bands are canvas
        artefacts only (never saved); pass an empty list to clear. Used by
        the Exclusions tab to preview Exclusion Areas before a plan is built.
        """
        self.clear_exclusion_preview()
        if not spans or self.canvas is None or self.model.route is None:
            return
        try:
            from qgis.core import QgsCoordinateReferenceSystem

            transform = QgsCoordinateTransform(
                QgsCoordinateReferenceSystem("EPSG:4326"),
                self.canvas.mapSettings().destinationCrs(),
                QgsProject.instance())
        except QgsCsException:
            transform = None
        for start_kp, end_kp, color in spans:
            geom = self.model.route.extract_segment(float(start_kp),
                                                    float(end_kp))
            if geom is None or geom.isEmpty():
                continue
            if transform is not None:
                try:
                    geom = type(geom)(geom)
                    geom.transform(transform)
                except QgsCsException:
                    log_exception("Burial Planner: exclusion preview "
                                  "transform failed", level=logging.DEBUG)
            band = QgsRubberBand(self.canvas, GEOMETRY_LINE)
            band.setColor(color)
            band.setWidth(6)
            band.setToGeometry(geom, None)
            band.show()
            self._exclusion_bands.append(band)

    def clear_exclusion_preview(self) -> None:
        bands = self._exclusion_bands
        self._exclusion_bands = []
        for band in bands:
            _remove_canvas_item(band)

    def goto_kp(self, kp: float) -> None:
        point = self._canvas_point(kp)
        if point is None or self.canvas is None:
            return
        self.highlight_kp(kp)
        self.profile.focus_kp(kp)
        self.canvas.setCenter(point)
        self.canvas.refresh()

    def goto_range(self, start_kp: float, end_kp: float) -> None:
        """Zoom both map and profile to a selected plan section."""
        try:
            start_kp = float(start_kp)
            end_kp = float(end_kp)
        except (TypeError, ValueError):
            return
        if not (math.isfinite(start_kp) and math.isfinite(end_kp)):
            return
        if abs(end_kp - start_kp) < 1e-6:  # < 1 mm: a zero-length row
            # No slice to frame (a degenerate section from an older plan
            # or a rounding sliver); centre on the KP at a sane scale.
            self.goto_kp(start_kp)
            return
        geom = self.highlight_range(start_kp, end_kp)
        self.profile.focus_range(start_kp, end_kp)
        if geom is None or self.canvas is None:
            return
        self._zoom_to_geometry(geom, 0.12)

    def _zoom_to_geometry(self, geom, pad_fraction: float) -> None:
        """Frame a canvas-CRS geometry with a sane minimum extent.

        A sliver section (a few metres of route) or a straight north-south
        run gives a bounding box with a zero dimension; QGIS handles a zero
        width badly (extreme scales), so the extent never shrinks below
        ~40 px of the current view or 5 map units.
        """
        extent = geom.boundingBox()
        if extent.isNull():
            return
        size = max(extent.width(), extent.height())
        if not all(math.isfinite(v) for v in (
                size, extent.xMinimum(), extent.yMinimum())):
            return
        # Floor on the framed size: 40 px at the current scale, but never
        # below ~50 m of ground — once the canvas is already at a
        # pathological scale (a zero-length section zoomed before this
        # guard existed reads "0.2 mm" on the scale bar) the pixel-based
        # floor would keep it there.
        min_size = self._min_frame_size()
        if size < min_size:
            grow = (min_size - size) / 2.0
            extent.grow(grow)
            size = min_size
        extent.grow(size * pad_fraction)
        self.canvas.setExtent(extent)
        self.canvas.refresh()

    def _min_frame_size(self) -> float:
        floor = 50.0  # metres
        try:
            crs = self.canvas.mapSettings().destinationCrs()
            if crs.isGeographic():
                floor = 50.0 / 111320.0  # degrees at the equator
            else:
                from qgis.core import QgsUnitTypes

                factor = QgsUnitTypes.fromUnitToUnitFactor(
                    DISTANCE_METERS, crs.mapUnits())
                if factor and math.isfinite(factor) and factor > 0:
                    floor = 50.0 * factor
        except (AttributeError, RuntimeError, TypeError):
            log_exception("Burial Planner: map-unit floor unavailable",
                          level=logging.DEBUG)
        try:
            pixel_based = float(self.canvas.mapUnitsPerPixel()) * 40.0
        except (AttributeError, RuntimeError):
            pixel_based = 0.0
        if not math.isfinite(pixel_based):
            pixel_based = 0.0
        return max(pixel_based, floor, 1e-9)

    def show_plan_scope(self) -> None:
        if not self.model.plan:
            return
        scope = self.model.gen_params().scope
        self.profile.reset_scope_view()
        geom = self.highlight_range(scope.start_km, scope.end_km)
        if geom is not None and self.canvas is not None:
            self._zoom_to_geometry(geom, 0.05)

    # -- window management ----------------------------------------------------
    def apply_saved_window_mode(self) -> None:
        """Open as a floating window by default.

        The dock honours the user's last choice: re-docking it and closing
        makes the next open docked again; floating (the default) restores
        the saved monitor/size via ``_top_level_changed``.
        """
        if bool(QSettings().value(_FLOATING_MODE_KEY, True, type=bool)) \
                and not self.isFloating():
            self.setFloating(True)

    def _top_level_changed(self, floating: bool) -> None:
        if floating:
            self.setWindowFlags(WINDOW_TYPE_WINDOW | WINDOW_HINT_CUSTOMIZE
                                | WINDOW_HINT_TITLE | WINDOW_HINT_MIN_MAX
                                | WINDOW_HINT_CLOSE)
            self.show()
            # Reopen on the same monitor at the same size (second-screen
            # workflows keep their window placement across sessions).
            geometry = QSettings().value(_FLOATING_GEOMETRY_KEY)
            if geometry is not None:
                try:
                    self.restoreGeometry(geometry)
                except TypeError:
                    log_exception("Burial Planner: saved window geometry "
                                  "ignored", level=logging.DEBUG)
            else:
                self.resize(1100, 750)

    def _save_window_state(self) -> None:
        try:
            settings = QSettings()
            settings.setValue(_FLOATING_MODE_KEY, self.isFloating())
            if self.isFloating():
                settings.setValue(_FLOATING_GEOMETRY_KEY, self.saveGeometry())
        except RuntimeError:  # window already deleted
            log_exception("Burial Planner: window state not saved",
                          level=logging.DEBUG)

    def _schedule_layers_check(self, *_args) -> None:
        self._layers_timer.start()  # coalesce a project load's burst

    def _project_layers_changed(self) -> None:
        """Layers were added or removed: bathymetry may have been relinked
        or gone missing, and registered inputs may resolve differently."""
        if not self.model.plan:
            return
        self.model.invalidate_depth_cache()
        self.model.inputsChanged.emit()  # inputs table + profile + badges

    def _project_reloaded(self, *_args) -> None:
        """The project was (re)opened with this dock open: reopen the
        project's plan file and reload the plan against the new layers."""
        if self._shutting_down or self._suspended:
            return
        plan_id = self.model.plan_id
        self.model.invalidate_depth_cache()
        self.refresh()
        if plan_id and plan_id == self.model.plan_id:
            # Same plan file and plan: reload so route, bathymetry and
            # inputs resolve against the freshly loaded layers.
            self.model.workbench_store = self.workbench_store(self.model.plan)
            self.model.load_plan(plan_id)

    def _project_created(self, *_args) -> None:
        """Project > New with this dock open: resolve the new project's plan
        file (opening a project is handled by ``readProject``)."""
        if self._shutting_down or self._suspended:
            return  # resolved on the next show
        self.refresh()

    def refresh(self) -> None:
        """Re-resolve the current project's plan file (every show, and once
        a newly opened or created project is ready).

        A project that has never used the Burial Planner (no saved plan
        file, no layers from one) only gets its plans listed: no file is
        created, no plan opened, no layer added and no project entry
        written until the user acts (picks or creates a plan, or chooses a
        plan file).
        """
        self._refresh_pending = False
        saved_path = project_gpkg_path()
        path = saved_path or default_project_gpkg_path()
        if not (self.store_ready
                and _path_key(path) == _path_key(self.store.gpkg_path)):
            # Close the plan first: a pending debounced layer write lands in
            # the file it belongs to, and the Workbench is never resolved
            # with the previous project's plan as the hint.
            if self.model.plan:
                self.model.close_plan()
            self._remove_canvas_items()
            self._close_store()
            store, error_path, error = self._open_project_store(saved_path,
                                                                path)
            if store is not None:
                self._attach_store(store)
            else:
                self._detach_store(error_path)
                if error and os.path.isfile(error_path) and _path_key(error_path) != self._store_error_path:
                    QMessageBox.warning(
                        self, "Burial Planner",
                        error if self._store_version_error else
                        "Could not reopen the saved plan file. Use Plan file "
                        f"→ Open existing plans to locate it.\n\n{error}")
                self._store_error_path = _path_key(error_path) if error else ""
        # The Workbench may have been created or changed after this dock
        # opened. Always refresh the read-only route/revision handle.
        self.model.workbench_store = self.workbench_store()
        select_id = self.model.plan_id
        resume, self._resume_selection = self._resume_selection, None
        if resume is not None and self.store_ready \
                and resume[0] == _path_key(self.store.gpkg_path):
            select_id = select_id or resume[1]
        self.refresh_plans(select_id,
                           auto_select=self._project_uses_planner())
        # The project's burial data file, if it names one (nothing is created).
        self.acquired.follow_project()

    def _open_project_store(self, saved_path: Optional[str], path: str):
        """``(store, error_path, error)`` for the current project.

        ``store`` is None when nothing could be opened: ``error`` explains a
        saved plan file that failed; an empty ``error`` means the project
        has no plan file yet (one is created on the first New plan).
        """
        if not saved_path:
            try:
                present = BurialStore(path).exists()  # read-only probe
            except Exception:
                log_exception("Burial Planner: default plan file not "
                              f"readable: {path}", level=logging.DEBUG)
                present = False
            if not present:
                return None, "", ""
        store, path, error = self._open_store_with_recovery(
            path, create_if_missing=False)
        if error:
            # A default file that is not a usable registry is left alone:
            # this project never named it.
            return (None, path, error) if saved_path else (None, "", "")
        return store, path, ""

    def _attach_store(self, store: BurialStore) -> None:
        """Make ``store`` this dock's (and the model's) plan file."""
        from ..project_storage import repair_project_layers, stored_project_path
        project = QgsProject.instance()
        repair_project_layers(project, stored_project_path(project, "burial_gpkg"), store.gpkg_path)
        self.store = store
        self.store_ready = True
        self._store_error_path = ""
        self.model.store = store
        # The registries are per GeoPackage.
        self.model.refresh_tools()
        self.model.refresh_layback_profiles()
        self.model.refresh_ground_classes()
        self._apply_store_state()

    def _detach_store(self, display_path: str = "") -> None:
        """No plan file open: an inert stand-in that reads nothing and
        refuses writes, so nothing can reach the previous project's file."""
        self.store = DetachedStore(display_path)
        self.store_ready = False
        self.model.store = self.store
        self.model.workbench_store = None
        if self.model.plan:
            # After the swap: the views it refreshes see no plan file (and
            # resolve no Workbench) instead of the one being left.
            self.model.close_plan()
        self.model.refresh_tools()
        self.model.refresh_layback_profiles()
        self.model.refresh_ground_classes()
        self._apply_store_state()

    def _apply_store_state(self) -> None:
        """The workflow is disabled while no plan file is open; the plan
        strip stays usable (New plan, Plan file…)."""
        self.workflow_tabs.setEnabled(bool(self.store_ready))

    def _create_project_store(self) -> bool:
        """Ask for the first plan file; subsequent plans use the open file."""
        return bool(self._new_gpkg())

    def _project_uses_planner(self) -> bool:
        """Whether the current project already works with the Burial
        Planner: it names a plan file, or holds layers from this dock's."""
        if project_gpkg_path():
            return True
        return bool(self.store_ready) and map_layers.project_has_store_layers(
            QgsProject.instance(), self.store.gpkg_path)

    def _adopt_project(self) -> None:
        """The user started working with the open plan file in this
        project: from now on the project uses the Burial Planner."""
        if self.store_ready and not project_gpkg_path():
            set_project_gpkg_path(self.store.gpkg_path)

    def _leave_project(self, *_args) -> None:
        """``aboutToBeCleared``: the project is being closed — New, Close,
        or the start of opening another project — while its layers still
        exist. Everything tied to it goes now: background runs, the pick
        tool, map graphics, pending writes (into its own plan file), the
        plan file handle and the open plan.

        Nothing is added to the project, opened, created or written as a
        project entry here: a read may follow, and the next project's plan
        file is resolved once that project is ready (``readProject``,
        ``newProjectCreated``, or the next show). After a Close the dock
        stays inert. Runs while the window is closed too.
        """
        if self._shutting_down:
            return
        if self.store_ready and self.model.plan_id:
            self._resume_selection = (_path_key(self.store.gpkg_path),
                                      self.model.plan_id)
        self._refresh_pending = False
        try:
            self._layers_timer.stop()
        except (AttributeError, RuntimeError):
            pass
        self._stop_background_work("when the project closed")
        self._release_pick_tool()
        self._remove_canvas_items()
        try:
            # Debounced edits are written to the plan file they belong to;
            # no layer is added to the project being cleared.
            self.model.flush_layer_refresh(ensure=False)
        except Exception:
            log_exception("Burial Planner: pending plan-layer refresh failed")
        self._close_store()
        self._detach_store()  # also closes the plan
        self.acquired.leave_project()
        self._highlight_cache = None
        self._canvas_transform_cache = None
        self._canvas_inverse_cache = None
        self.refresh_plans()  # empty selector

    # -- lifecycle -------------------------------------------------------------
    # Closing the window (X, or unticking it under View > Panels) only hides
    # a QDockWidget, and the plugin re-shows the same instance, so a close
    # suspends: background work stops, project hooks and the stall watchdog
    # are released, and resume() re-arms them on the next show. Plugin
    # unload calls shutdown(): the same teardown, for good. The lifecycle
    # hooks (project closed / created) stay connected until shutdown.
    def _install_lifecycle_hooks(self) -> None:
        """Follow project New / Close / Open even while the window is closed
        (idempotent)."""
        if self._lifecycle_hooks:
            return
        pairs = [*project_teardown_slots(QgsProject.instance(), self._leave_project)]
        created = getattr(self.iface, "newProjectCreated", None)
        if created is not None:
            pairs.append((created, self._project_created))
        for signal, slot in pairs:
            try:
                signal.connect(slot)
                self._lifecycle_hooks.append((signal, slot))
            except (AttributeError, TypeError, RuntimeError):
                log_exception("Burial Planner: cannot follow project switches")

    def _remove_lifecycle_hooks(self) -> None:
        hooks, self._lifecycle_hooks = self._lifecycle_hooks, []
        for signal, slot in hooks:
            try:
                signal.disconnect(slot)
            except (TypeError, RuntimeError):
                pass  # already disconnected, or the sender is gone

    def _install_project_hooks(self) -> None:
        """Follow project (re)loads and layer changes (idempotent)."""
        if self._project_hooks:
            return
        from ..workbench.cable_type_dialog import palette_updates
        project = QgsProject.instance()
        for signal, slot in ((palette_updates.changed, self._draw_cable_type_bar),
                             (project.readProject, self._project_reloaded),
                             (project.layersAdded, self._schedule_layers_check),
                             (project.layersRemoved, self._schedule_layers_check)):
            try:
                signal.connect(slot)
                self._project_hooks.append((signal, slot))
            except (AttributeError, TypeError, RuntimeError):
                log_exception("Burial Planner: cannot follow project changes")

    def _remove_project_hooks(self) -> None:
        self._watch_cable_style(None)
        hooks, self._project_hooks = self._project_hooks, []
        for signal, slot in hooks:
            try:
                signal.disconnect(slot)
            except (TypeError, RuntimeError):
                pass  # already disconnected, or the project is gone

    def _arm_watchdog(self) -> None:
        if self._watchdog.start():
            log_info(
                "Burial Planner: stall watchdog armed — if QGIS stops "
                f"responding for more than {self._watchdog.threshold_s:g} s "
                "while the Burial Planner is open, all thread stacks are "
                f"written to {self._watchdog.log_path}")
        else:
            log_warning("Burial Planner: stall watchdog unavailable "
                        f"({self._watchdog.error})")

    def _close_store(self) -> None:
        """Checkpoint the WAL and release the SQL handle (file unlocked)."""
        try:
            self.store.close()
        except Exception:
            # Committed data stays valid in the -wal sidecar.
            log_exception("Burial Planner: closing the plan file failed")

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self.resume()

    def closeEvent(self, event) -> None:
        self.suspend()  # saves the window state first
        super().closeEvent(event)

    def suspend(self) -> None:
        """The window closed: stop background work, keep the dock for
        reuse. Never deletes data or registry rows."""
        if self._shutting_down or self._suspended:
            return
        self._suspended = True
        self._stop_activity()

    def resume(self) -> None:
        """Re-arm what ``suspend`` stopped (idempotent; on every show).

        Another project may have been opened while the window was closed:
        the plan file is re-resolved once the event loop is back, unless
        the plugin's own ``refresh()`` after ``show()`` did it first.
        """
        if self._shutting_down or not self._suspended:
            return
        self._suspended = False
        self._install_project_hooks()
        self._arm_watchdog()
        self._refresh_pending = True
        self._refresh_soon()

    def _refresh_if_pending(self) -> None:
        if self._refresh_pending and not (self._shutting_down
                                          or self._suspended):
            self.refresh()

    def shutdown(self) -> None:
        """Final teardown on plugin unload (the dock is deleted next).

        Transient artefacts only — never deletes data or registry rows.
        """
        self._shutting_down = True
        self._suspended = True
        self._remove_lifecycle_hooks()
        self._stop_activity()

    def _stop_activity(self) -> None:
        """Everything a closed or unloading dock must not keep running."""
        self._remove_project_hooks()
        self._refresh_pending = False
        try:
            self._layers_timer.stop()
        except (AttributeError, RuntimeError):
            pass
        self._save_window_state()  # unload may bypass closeEvent
        try:
            self._watchdog.stop()
        except (AttributeError, RuntimeError):
            pass
        self._stop_background_work("when the window closed")
        try:
            # A debounced map-layer write must not fire after an unload.
            self.model.flush_layer_refresh()
        except Exception:
            log_exception("Burial Planner: pending plan-layer refresh failed")
        self.model._clear_analysis_watchers()
        self._close_store()  # checkpoint WAL + release the SQL handle
        try:
            # Reopened from the project on the next show (refresh).
            self.acquired.leave_project()
            self.assessment_tab.shutdown()
            self.reporting_tab.shutdown()
        except (AttributeError, RuntimeError):
            pass
        self._release_pick_tool()
        # Follow-cursor overlay: detach the viewport watcher and stop the
        # coalescing timer before the canvas items are removed. The toggle
        # is unticked too (off by default each session), so a reopened
        # window's menu matches the detached watcher.
        self._cursor_outline_enabled = False
        self._cursor_outline_pos = None
        try:
            blocked = self.cursor_outline_toggle.blockSignals(True)
            self.cursor_outline_toggle.setChecked(False)
            self.cursor_outline_toggle.blockSignals(blocked)
        except (AttributeError, RuntimeError):
            pass
        if self._cursor_outline_timer is not None:
            try:
                self._cursor_outline_timer.stop()
            except (AttributeError, RuntimeError):
                pass
            self._cursor_outline_timer = None
        if self.canvas is not None and not _sip_isdeleted(self.canvas):
            try:
                self.canvas.viewport().removeEventFilter(self)
            except (AttributeError, RuntimeError):
                pass
        self._remove_canvas_items()

    def _stop_background_work(self, reason: str) -> None:
        """Cancel and forget every background run (window closed, project
        closed, unload); their late callbacks are ignored."""
        try:
            self.acquired.cancel()
        except (AttributeError, RuntimeError):
            pass
        self._discard_analysis(
            f"Stopped {reason} — completed rules stay cached; run again to "
            "resume.")
        try:
            self.paths_tab.shutdown(reason)
        except (AttributeError, RuntimeError):
            pass
        if self._profile_task is not None:
            try:
                self._cancel_profile_refresh(silent=True)
                # Drop its late callback: nothing is saved from it.
                self._profile_generation += 1
                message = (f"Profile sampling stopped {reason} — stored "
                           "samples unchanged.")
                self.profile_status.setText(message)
                self.profile_tab.set_runtime_status(message)
            except (AttributeError, RuntimeError):
                pass
        try:
            self.risk_tab.shutdown()
        except (AttributeError, RuntimeError):
            pass

    def _release_pick_tool(self) -> None:
        """Unset a map pick still waiting for a click (it holds the route)."""
        pick_tool = self._pick_tool
        self._pick_tool = None
        if pick_tool is not None and self.canvas is not None:
            try:
                self.canvas.unsetMapTool(pick_tool)
            except (AttributeError, RuntimeError):
                pass

    def _remove_canvas_items(self) -> None:
        """Take every map graphic of this dock off the canvas; they are
        recreated on demand. QGIS keeps plugin canvas items across a
        project change, so they must go with the plan they belong to."""
        items = (self._marker, self._cpt_marker, self._band, self._footprint_band,
                 self._vessel_band) + tuple(self._exclusion_bands)
        self._marker = None
        self._cpt_marker = None
        self._band = None
        self._footprint_band = None
        self._vessel_band = None
        self._exclusion_bands = []
        for item in items:
            _remove_canvas_item(item)
