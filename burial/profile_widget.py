# -*- coding: utf-8 -*-
"""Longitudinal profile pane for the Burial Planner (vendored pyqtgraph).

Depth vs KP over the plan scope with the plan always in view: combined
Exclusion Area shading (red), screening annotations (amber), Constraint
Influence Zones (blue tint), Insufficient Information (grey), section strip
colouring via region items, Risk Profile hazards (full-height bands or a
top strip, chosen in the Overlays menu), and event markers (draggable in
edit mode). The *Overlays* menu shows/hides each overlay
(persisted) and filters Insufficient Information by the criterion that
could not be evaluated — e.g. hide the no-data ranges of a cross-slope
criterion on flat contour-only seabed while keeping the others.
Crosshair readout shows KP (3 dp), depth and longitudinal slope; hover and
click are re-emitted so the dock can sync the map canvas.

Signals:
    kpHovered(float)          crosshair moved to this KP
    kpClicked(float)          user clicked the profile at this KP
    eventMoveRequested(str, float)  drag finished: event_id, proposed KP
"""

from __future__ import annotations

import math
from bisect import bisect_left, bisect_right
from typing import Dict, List, Optional, Tuple

import pyqtgraph as pg

import json

from qgis.PyQt.QtCore import QRectF, QSettings, Qt, pyqtSignal
from qgis.PyQt.QtGui import QColor, QIcon, QPixmap
from qgis.PyQt.QtGui import QKeySequence
from qgis.PyQt.QtWidgets import (
    QCheckBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QTableWidgetItem,
    QToolButton,
    QToolTip,
    QVBoxLayout,
    QWidget,
)
from ..table_widgets import ResizableTableWidget as QTableWidget

try:
    from qgis.PyQt.QtGui import QShortcut
except ImportError:  # pragma: no cover - Qt5
    from qgis.PyQt.QtWidgets import QShortcut

from ..maptools.profile_measurements import measurement
from ..qgis_compat import (
    EDIT_TRIGGER_NONE,
    HEADER_RESIZE_MODE_STRETCH,
    QAction,
    SELECTION_BEHAVIOR_SELECT_ROWS,
    SELECTION_MODE_SINGLE,
    TOOLBUTTON_POPUP_MODE_INSTANT,
)
from ..workbench import rules_engine as eng
from ..workbench.rules_engine import Interval
from ..slope_utils import interpolate_covered, is_finite
from . import ui_helpers
from . import events as ev
from . import generation, schema
from .risk_scale import DEFAULT_SCALE
from .profile_guides import plot_band
from .profile_guides_ui import DepthGuides

_PEN_STYLE = getattr(Qt, "PenStyle", Qt)
_FRAME_VLINE = getattr(QFrame, "Shape", QFrame).VLine
_FRAME_SUNKEN = getattr(QFrame, "Shadow", QFrame).Sunken
_ITEM_FLAG = getattr(Qt, "ItemFlag", Qt)
_SHORTCUT_CONTEXT = getattr(getattr(Qt, "ShortcutContext", Qt),
                            "WidgetWithChildrenShortcut")
_MEASURE_COLOR = "#c2185b"
_MEASURE_TEXT_COLOR = "#8e1243"
_MEASURE_COLUMNS = ["#", "Length (m)", "X (m)", "Y (m)", "Angle (\u00b0)",
                    "Along seabed (m)"]
_VERTICAL = getattr(Qt, "Orientation", Qt).Vertical
_MOUSE_LEFT = getattr(Qt, "MouseButton", Qt).LeftButton

# One fixed left-axis width for both plots: x-linking alone still leaves the
# plot areas offset when the depth and slope tick labels need different
# widths, which breaks the visual KP alignment between the panels.
_LEFT_AXIS_WIDTH = 62

_SETTINGS_ROOT = "SubseaCableTools/BurialPlanner"

# True-scale view: KP is in km and depth in m, so one x unit must span
# 1000 y units for 1:1 (pyqtgraph's aspect ratio is x-scale / y-scale).
_TRUE_SCALE_RATIO = 1000.0

_REGION_STYLES = {
    "excluded": (QColor(214, 39, 40, 60), QColor(214, 39, 40, 110)),
    "screening": (QColor(255, 140, 0, 45), QColor(255, 140, 0, 90)),
    "influence": (QColor(31, 119, 180, 35), QColor(31, 119, 180, 80)),
    "insufficient": (QColor(120, 120, 120, 55), QColor(120, 120, 120, 100)),
}

# Overlay keys shown/hidden from the Overlays menu (persisted per user).
_OVERLAY_LABELS = (
    ("excluded", "Exclusion Areas", "#d62728"),
    ("screening", "Screening flags", "#ff8c00"),
    ("influence", "Constraint Influence Zones", "#1f77b4"),
    ("insufficient", "Insufficient Information", "#787878"),
    ("hazards", "Risk Profile hazards", "#8e44ad"),
    ("sections", "Plan outcome (section strip)", "#1b7f3b"),
    ("cpts", "CPT locations", "#7a1f5c"),
    ("events", "Planned burial events (PLDN / PLUP)", "#1b7f3b"),
)
# Key for Insufficient Information no criterion claims (e.g. contexts
# stored before per-criterion no-data was recorded).
_II_OTHER = "__other__"
_HAZARD_STRIP_PX = 8
_HAZARD_ALPHA = 200
# Hazard display: full-height bands through the plot (like Exclusion
# Areas, the default) or a thin strip under the outcome strip.
HAZARD_STYLE_FULL = "full"
HAZARD_STYLE_STRIP = "strip"
_HAZARD_STYLES = (
    (HAZARD_STYLE_FULL, "Full-height bands",
     "Shade each hazard's KP range through the whole plot height, like the "
     "Exclusion Areas."),
    (HAZARD_STYLE_STRIP, "Strip along the top",
     "A thin coloured strip under the plan outcome strip — keeps dense "
     "hazard picks off the bathymetry."),
)
_HAZARD_FULL_ALPHA = 70

_SLOPE_TIPS = {
    "long": "Longitudinal: pitch along the route, signed (+ = up-slope with "
            "increasing KP). Use for up/down-slope limits.",
    "cross": "Cross tilt: average side-to-side tilt between the port and "
             "starboard samples (± the cross offset), signed (+ = deeper to "
             "starboard of travel). Use for vehicle roll; a symmetric trench "
             "reads ~0.",
    "cross_max": "Max local cross: steepest local side slope between the "
                 "port and starboard samples. Equals |cross tilt| unless the "
                 "cross offset spans several cells (set the vehicle "
                 "half-track). Use to catch a steep wall inside the track.",
    "abs": "Absolute: combined gradient magnitude of longitudinal and cross "
           "slope — 'maximum slope in any direction'. Blank where cross "
           "slope has no data.",
}

# Plan-outcome strip along the top of the plot; colours match the map
# symbology in map_layers._SECTION_STYLES.
_STRIP_HEIGHT_PX = 12
_STRIP_STYLES = {
    schema.SECTION_BURIAL: (QColor(27, 127, 59, 170), "Burial"),
    schema.SECTION_SKIP: (QColor(214, 39, 40, 140), "Skip"),
    schema.SECTION_INSUFFICIENT: (QColor(158, 158, 158, 140),
                                  "Insufficient Information"),
}


def _event_color(status):
    if status == schema.EVENT_STATUS_CONFLICT:
        return QColor("#d62728")
    if status == schema.EVENT_STATUS_CONFIRMED:
        return QColor("#0e4d22")
    return QColor("#1b7f3b")


def _intersect(a: List[Interval], b: List[Interval]) -> List[Interval]:
    """Intersection of two interval sets."""
    if not a or not b:
        return []
    return eng.intersect_intervals(list(a), list(b))


class RangeBandItem(pg.GraphicsObject):
    """Every KP range of one kind, painted in a single item.

    One ``LinearRegionItem`` per range meant thousands of graphics items on
    plans with many slivers (edge-of-bathymetry Insufficient Information
    ranges, one strip rectangle per section): every zoom re-laid-out each of
    them and the auto-range walked them all. This item keeps the ranges as
    plain tuples, paints only those inside the visible KP window, and
    contributes nothing to auto-range (as the region items did on the y
    axis). ``labels_at(kp)`` replaces the per-region tooltips — the profile
    readout lists the ranges under the crosshair.
    """

    def __init__(self, brush=None, pen=None, min_px: float = 0.0):
        super().__init__()
        self._ranges: List[Tuple[float, float, str, object]] = []
        self._starts: List[float] = []
        self._max_len = 0.0
        self._brush = pg.mkBrush(brush) if brush is not None else None
        self._pen = pg.mkPen(pen) if pen is not None else None
        self._xmin = 0.0
        self._xmax = 0.0
        # Ranges narrower than this many pixels are drawn (and hit-tested)
        # at this width — point hazards stay visible at route scale
        # without claiming a fixed ground extent when zoomed in.
        self._min_px = float(min_px)

    def set_ranges(self, ranges) -> None:
        """``ranges``: iterable of ``(start, end, label[, brush])``."""
        cleaned = []
        for entry in ranges or []:
            try:
                start = float(entry[0])
                end = float(entry[1])
            except (TypeError, ValueError, IndexError):
                continue
            if not (math.isfinite(start) and math.isfinite(end)):
                continue
            lo, hi = (start, end) if start <= end else (end, start)
            label = entry[2] if len(entry) > 2 else ""
            brush = (pg.mkBrush(entry[3])
                     if len(entry) > 3 and entry[3] is not None else None)
            cleaned.append((lo, hi, label, brush))
        cleaned.sort(key=lambda r: (r[0], r[1]))
        self._ranges = cleaned
        self._starts = [r[0] for r in cleaned]
        self._max_len = max((r[1] - r[0] for r in cleaned), default=0.0)
        self._xmin = cleaned[0][0] if cleaned else 0.0
        self._xmax = max((r[1] for r in cleaned), default=0.0)
        self.prepareGeometryChange()
        self.update()

    def ranges(self):
        return [(lo, hi, label) for lo, hi, label, _b in self._ranges]

    def _visible(self, lo: float, hi: float):
        """Ranges overlapping [lo, hi] (sorted by start; bounded scan)."""
        import bisect

        first = bisect.bisect_left(self._starts, lo - self._max_len)
        for index in range(first, len(self._ranges)):
            start, end, label, brush = self._ranges[index]
            if start > hi:
                break
            if end >= lo:
                yield start, end, label, brush

    def _min_width(self) -> float:
        if self._min_px <= 0:
            return 0.0
        try:
            px = self.pixelWidth()
        except Exception:
            px = 0.0
        return self._min_px * px if px and math.isfinite(px) else 0.0

    def labels_at(self, kp: float) -> List[str]:
        pad = self._min_width() / 2.0
        return [label for _s, _e, label, _b in self._visible(kp - pad, kp + pad)
                if label]

    def boundingRect(self):
        if not self._ranges:
            return QRectF()
        view = self.viewRect()
        if view is None:
            return QRectF()
        rect = QRectF(view)
        rect.setLeft(self._xmin)
        rect.setRight(self._xmax)
        return rect

    def dataBounds(self, axis, frac=1.0, orthoRange=None):
        return None  # never drives auto-range (matches the y behaviour before)

    def viewRangeChanged(self) -> None:
        self.prepareGeometryChange()
        self.update()

    def paint(self, painter, *_args) -> None:
        if not self._ranges:
            return
        view = self.viewRect()
        if view is None:
            return
        top, height = view.top(), view.height()
        painter.setPen(self._pen if self._pen is not None
                       else pg.mkPen(None))
        default_brush = (self._brush if self._brush is not None
                         else pg.mkBrush(None))
        min_width = self._min_width()
        pad = min_width / 2.0
        for start, end, _label, brush in self._visible(view.left() - pad,
                                                       view.right() + pad):
            painter.setBrush(brush if brush is not None else default_brush)
            width = end - start
            if width < min_width:
                start = (start + end) / 2.0 - pad
                width = min_width
            painter.drawRect(QRectF(start, top, width, height))


class EventMarkerItem(pg.GraphicsObject):
    """Read-only event markers (line + label) painted from one item.

    An ``InfiniteLine`` with an ``InfLineLabel`` per event cost ~1.3 ms each
    to build, on every event edit and plan load; a few hundred events made
    each refresh a visible stall. This item keeps ``(kp, pen, label,
    row)`` tuples, paints the lines inside the visible KP window and draws
    labels in device space (unscaled text) only while few enough events are
    visible for the labels to be readable. Draggable lines are still used
    in edit mode, where the user explicitly opts into per-event handles.
    """

    LABEL_LIMIT = 60  # labels are drawn only when at most this many are visible

    def __init__(self):
        super().__init__()
        self._events: List[Tuple[float, object, str, int]] = []
        self._kps: List[float] = []
        self._font = None

    def set_events(self, events) -> None:
        """``events``: iterable of ``(kp, pen, label, row)``; row 0/1 stacks
        labels so a start and an end at nearby KPs do not overprint."""
        cleaned = []
        for kp, pen, label, row in events or ():
            try:
                kp = float(kp)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(kp):
                continue
            cleaned.append((kp, pen, str(label or ""), int(row or 0)))
        cleaned.sort(key=lambda e: e[0])
        self._events = cleaned
        self._kps = [e[0] for e in cleaned]
        self.prepareGeometryChange()
        self.update()

    def count(self) -> int:
        return len(self._events)

    def _visible(self, lo: float, hi: float):
        import bisect

        first = bisect.bisect_left(self._kps, lo)
        for index in range(first, len(self._events)):
            entry = self._events[index]
            if entry[0] > hi:
                break
            yield entry

    def boundingRect(self):
        if not self._events:
            return QRectF()
        view = self.viewRect()
        if view is None:
            return QRectF()
        rect = QRectF(view)
        rect.setLeft(self._kps[0])
        rect.setRight(self._kps[-1])
        return rect

    def dataBounds(self, axis, frac=1.0, orthoRange=None):
        return None

    def viewRangeChanged(self) -> None:
        self.prepareGeometryChange()
        self.update()

    def paint(self, painter, *_args) -> None:
        if not self._events:
            return
        view = self.viewRect()
        if view is None:
            return
        from qgis.PyQt.QtCore import QPointF

        top, bottom = view.top(), view.bottom()
        visible = list(self._visible(view.left(), view.right()))
        for kp, pen, _label, _row in visible:
            painter.setPen(pen)
            painter.drawLine(QPointF(kp, top), QPointF(kp, bottom))
        if not visible or len(visible) > self.LABEL_LIMIT:
            return
        # Labels in device space so text is never scaled by the view.
        transform = painter.transform()
        device_top = min(transform.map(QPointF(view.left(), top)).y(),
                         transform.map(QPointF(view.left(), bottom)).y())
        painter.save()
        try:
            painter.resetTransform()
            if self._font is None:
                self._font = painter.font()
                self._font.setPointSizeF(max(7.0, self._font.pointSizeF() - 1))
            painter.setFont(self._font)
            line_h = painter.fontMetrics().height()
            for kp, pen, label, row in visible:
                if not label:
                    continue
                x = transform.map(QPointF(kp, top)).x()
                y = device_top + 4 + line_h * (row + 1)
                painter.setPen(pen.color())
                painter.drawText(QPointF(x + 3, y), label)
        finally:
            painter.restore()


class _ProfileSplitter(QSplitter):
    def minimumSizeHint(self):
        size = super().minimumSizeHint()
        visible = sum(not self.widget(i).isHidden() for i in range(self.count()))
        # In a scrolled dock Qt otherwise sizes every visible plot at its
        # hard minimum, leaving even a visible splitter handle unable to move.
        if visible > 1:
            size.setHeight(size.height() + visible * 3 * self.fontMetrics().lineSpacing())
        return size


class BurialProfileWidget(QWidget):
    kpHovered = pyqtSignal(float)
    kpClicked = pyqtSignal(float)
    cptClicked = pyqtSignal(str)
    kpDoubleClicked = pyqtSignal(float)
    eventMoveRequested = pyqtSignal(str, float)

    def __init__(self, parent=None):
        super().__init__(parent)
        from ..kp_axis_item import KPAxisItem
        kp_axis = KPAxisItem()
        kp_axis.set_linear()
        self.plot = pg.PlotWidget(axisItems={"bottom": kp_axis})
        self.plot.setBackground("w")
        # Right-click context menu: view-all, axis options, export (CSV/PNG/
        # SVG). kpClicked is emitted for left clicks only, so the menu and
        # the map sync don't fight over the right button.
        self.plot.setMenuEnabled(True)
        self.plot.setLabel("bottom", "KP", units="km")
        self.plot.setLabel("left", "Depth", units="m")
        self.plot.setMouseEnabled(x=True, y=True)
        self.plot.setMinimumHeight(110)
        item = self.plot.getPlotItem()
        item.showGrid(x=True, y=True, alpha=0.25)
        item.vb.invertY(True)  # depth-down axis
        self._setup_axes(item)
        # Y follows the data visible in the current KP window while panning/
        # zooming x (manual y zoom disables this until View All / auto).
        item.vb.enableAutoRange(y=True)
        item.vb.setAutoVisible(y=True)

        # Slope panel: a second x-linked plot under the depth profile.
        # Longitudinal +ve = up-slope; cross +ve = deeper to starboard of
        # travel; absolute = combined gradient magnitude.
        slope_kp_axis = KPAxisItem()
        slope_kp_axis.set_linear()
        self.slope_plot = pg.PlotWidget(axisItems={"bottom": slope_kp_axis})
        self.slope_plot.setBackground("w")
        self.slope_plot.setMenuEnabled(True)
        self.slope_plot.setLabel("bottom", "KP", units="km")
        self.slope_plot.setLabel("left", "Slope", units="°")
        self.slope_plot.setMinimumHeight(80)
        slope_item = self.slope_plot.getPlotItem()
        slope_item.showGrid(x=True, y=True, alpha=0.25)
        self._setup_axes(slope_item)
        slope_item.setXLink(item)
        self._active_plot = self.plot
        self._linked_plots = [self.plot, self.slope_plot]
        self._event_lane = None
        self._cable_type_bar = None
        self._surface_class_bar = None
        self._lane_enabled = False
        self._lane_content = None
        self._event_rows, self._section_rows = [], []
        self._rpl_lane_events = []
        self._event_labels, self._label_method = {}, ""
        self._navigator = None
        self._navigator_enabled = False
        self._route_extent = None
        slope_item.vb.enableAutoRange(y=True)
        slope_item.vb.setAutoVisible(y=True)
        zero_line = pg.InfiniteLine(
            angle=0, pos=0.0, movable=False,
            pen=pg.mkPen((150, 150, 150), width=1, style=_PEN_STYLE.DashLine))
        slope_item.addItem(zero_line, ignoreBounds=True)
        self._slope_curves = {}
        for key, color, style, label in (
                ("long", "#ff7f0e", _PEN_STYLE.SolidLine, "Longitudinal"),
                ("cross", "#9467bd", _PEN_STYLE.SolidLine, "Cross tilt"),
                ("cross_max", "#d62728", _PEN_STYLE.DotLine, "Max local cross"),
                ("abs", "#8c564b", _PEN_STYLE.DashLine, "Absolute")):
            curve = slope_item.plot(
                [], [], pen=pg.mkPen(color, width=1.6, style=style),
                name=label, connect="finite")
            try:
                curve.setDownsampling(auto=True, method="peak")
                curve.setClipToView(True)
            except Exception:
                pass
            self._slope_curves[key] = curve

        # Crosshair mirrored onto the slope panel.
        self._slope_vline = pg.InfiniteLine(
            angle=90, movable=False,
            pen=pg.mkPen((120, 120, 120), width=1, style=_PEN_STYLE.DashLine))
        self._slope_vline.setZValue(20)
        self._slope_vline.setVisible(False)
        slope_item.addItem(self._slope_vline, ignoreBounds=True)

        # Per-series show/hide, persisted; the coloured checkboxes double as
        # the legend.
        settings = QSettings()
        toggle_row = QHBoxLayout()
        toggle_row.setContentsMargins(8, 2, 8, 0)
        toggle_row.setSpacing(12)
        self._series_toggles: Dict[str, QCheckBox] = {}
        for key, color, label in (("long", "#ff7f0e", "Longitudinal"),
                                  ("cross", "#9467bd", "Cross tilt"),
                                  ("cross_max", "#d62728", "Max local cross"),
                                  ("abs", "#8c564b", "Absolute")):
            box = QCheckBox(label)
            box.setStyleSheet(f"color: {color}; font-weight: 600;")
            box.setToolTip(_SLOPE_TIPS.get(key, ""))
            box.setChecked(bool(settings.value(
                f"{_SETTINGS_ROOT}/slope_series_{key}", True, type=bool)))
            box.toggled.connect(
                lambda checked, k=key: self._series_toggled(k, checked))
            self._slope_curves[key].setVisible(box.isChecked())
            self._series_toggles[key] = box
            toggle_row.addWidget(box)
        toggle_row.addStretch(1)
        self._limit_curves = {}
        self.limit_legend = QLabel()
        self.limit_legend.setContentsMargins(8, 0, 8, 0)
        self.limit_legend.setWordWrap(True)
        self.limit_legend.hide()

        self._slope_pane = QWidget()
        pane_layout = QVBoxLayout(self._slope_pane)
        pane_layout.setContentsMargins(0, 0, 0, 0)
        pane_layout.setSpacing(0)
        pane_layout.addLayout(toggle_row)
        pane_layout.addWidget(self.limit_legend)
        pane_layout.addWidget(self.slope_plot, 1)
        self._slope_pane.setVisible(False)

        # Depth pane: a slim toggle row (sea level now; deck-transit path
        # later) above the depth plot, mirroring the slope pane's legend row.
        depth_toggle_row = QHBoxLayout()
        depth_toggle_row.setContentsMargins(8, 2, 8, 0)
        depth_toggle_row.setSpacing(12)
        self._sea_toggle = QCheckBox("Sea level (0 m)")
        self._sea_toggle.setStyleSheet("color: #17becf; font-weight: 600;")
        self._sea_toggle.setToolTip(
            "Show the water surface as a dashed line at 0 m depth. While "
            "shown, the depth axis auto-range includes the surface.")
        self._sea_toggle.setChecked(bool(settings.value(
            f"{_SETTINGS_ROOT}/show_sea_level", True, type=bool)))
        self._sea_toggle.toggled.connect(self._sea_level_toggled)
        depth_toggle_row.addWidget(self._sea_toggle)
        # True scale (1:1): lock the depth axis to the KP axis so the
        # profile shows the seabed's real gradient (also on right-click).
        self._true_scale_toggle = QCheckBox("True scale (1:1)")
        self._true_scale_toggle.setToolTip(
            "Lock the depth and KP axes to the same scale (1 km along the "
            "route = 1000 m of depth) so slopes appear as they really are. "
            "Untick to return to the stretched auto-scaled view.")
        self._true_scale_toggle.toggled.connect(self._true_scale_toggled)
        depth_toggle_row.addWidget(self._true_scale_toggle)
        self._find_seabed = QToolButton()
        self._find_seabed.setText("Find seabed")
        self._find_seabed.setToolTip("Centre depth on the seabed in the current KP window, keeping the same zoom.")
        self._find_seabed.setEnabled(False)
        self._find_seabed.clicked.connect(self._find_visible_seabed)
        depth_toggle_row.addWidget(self._find_seabed)
        # Overlays: show/hide each overlay kind, and filter Insufficient
        # Information by source criterion (all persisted).
        self._overlay_visible: Dict[str, bool] = {
            key: bool(settings.value(f"{_SETTINGS_ROOT}/profile_overlay_{key}",
                                     True, type=bool))
            for key, _label, _color in _OVERLAY_LABELS}
        self._ii_hidden = set(self._load_json_setting("profile_ii_hidden", []))
        self._hazard_levels_hidden = set(
            self._load_json_setting("profile_hazard_levels_hidden", []))
        style = str(settings.value(f"{_SETTINGS_ROOT}/profile_hazard_style",
                                   HAZARD_STYLE_FULL, type=str))
        self._hazard_style = (style if style in {k for k, _l, _t in _HAZARD_STYLES}
                              else HAZARD_STYLE_FULL)
        self._overlay_context = generation.ResolutionContext()
        self._overlay_rule_names: Dict[str, str] = {}
        self._hazards: List[Dict] = []
        self._risk_scale = DEFAULT_SCALE
        self._overlay_button = QToolButton()
        self._overlay_button.setPopupMode(TOOLBUTTON_POPUP_MODE_INSTANT)
        self._overlay_button.setToolTip(
            "Show or hide the profile overlays — Exclusion Areas, screening "
            "flags, influence zones, Insufficient Information (filterable by "
            "the criterion that had no data), Risk Profile hazards (as "
            "full-height bands or a top strip) and the plan outcome strip. "
            "Choices are remembered.")
        self._overlay_menu = QMenu(self._overlay_button)
        self._overlay_menu.setToolTipsVisible(True)
        self._overlay_menu.aboutToShow.connect(self._rebuild_overlay_menu)
        self._overlay_button.setMenu(self._overlay_menu)
        depth_toggle_row.addWidget(self._overlay_button)
        self._true_scale_action = QAction("True scale (1:1)", self)
        self._true_scale_action.setCheckable(True)
        self._true_scale_action.setToolTip(self._true_scale_toggle.toolTip())
        self._true_scale_action.triggered.connect(
            lambda checked: self._true_scale_toggle.setChecked(bool(checked)))
        # Measure: two-point measurements on the depth plot (length, X, Y,
        # angle, distance along the seabed), as in the KP Mouse profile
        # window. Metres throughout; KP clicks do not sync the map while on.
        # Left-aligned after the view toggles, set off by a divider.
        divider = QFrame()
        divider.setFrameShape(_FRAME_VLINE)
        divider.setFrameShadow(_FRAME_SUNKEN)
        depth_toggle_row.addWidget(divider)
        self._measure_toggle = QCheckBox("Measure")
        self._measure_toggle.setStyleSheet(
            f"color: {_MEASURE_COLOR}; font-weight: 600;")
        self._measure_toggle.setToolTip(
            "Click two points on the depth plot to measure between them: "
            "straight-line length, horizontal (X) and vertical (Y) "
            "separation, endpoint angle and, for snapped points, the "
            "distance along the seabed. Repeat for more measurements; drag "
            "the endpoints to adjust. While measuring, clicks do not move "
            "the map. Esc cancels a pending point or leaves measuring; "
            "Delete removes the selected measurement.")
        self._measure_toggle.toggled.connect(self._measure_toggled)
        depth_toggle_row.addWidget(self._measure_toggle)
        depth_toggle_row.addStretch(1)
        self._measure_controls = QWidget()
        measure_row = QHBoxLayout(self._measure_controls)
        measure_row.setContentsMargins(8, 0, 8, 0)
        self._snap_toggle = QCheckBox("Snap to profile")
        self._snap_toggle.setChecked(True)
        self._snap_toggle.setToolTip(
            "Place points on the sampled seabed depth at the clicked KP "
            "(untick to measure between free points on the plot).")
        measure_row.addWidget(self._snap_toggle)
        self._measure_delete = QPushButton("Delete / undo")
        self._measure_delete.setFlat(True)
        self._measure_delete.setToolTip(
            "Remove the pending point, else the selected (or last) "
            "measurement.")
        self._measure_delete.clicked.connect(self.delete_measurement)
        measure_row.addWidget(self._measure_delete)
        self._measure_clear = QPushButton("Clear measurements")
        self._measure_clear.setFlat(True)
        self._measure_clear.clicked.connect(self.clear_measurements)
        measure_row.addWidget(self._measure_clear)
        self._measure_hint = QLabel("")
        self._measure_hint.setStyleSheet(ui_helpers.hint_style())
        self._measure_hint.setWordWrap(True)
        self._measure_hint.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        measure_row.addWidget(self._measure_hint, 1)
        self._measure_action = QAction("Measure", self)
        self._measure_action.setCheckable(True)
        self._measure_action.setToolTip(self._measure_toggle.toolTip())
        self._measure_action.triggered.connect(
            lambda checked: self._measure_toggle.setChecked(bool(checked)))
        menu = getattr(item.vb, "menu", None)
        if menu is not None:
            menu.addSeparator()
            menu.addAction(self._measure_action)
            menu.addAction(self._true_scale_action)
        self._measure_table = QTableWidget(0, len(_MEASURE_COLUMNS))
        self._measure_table.setHorizontalHeaderLabels(_MEASURE_COLUMNS)
        self._measure_table.verticalHeader().setVisible(False)
        self._measure_table.horizontalHeader().setSectionResizeMode(
            HEADER_RESIZE_MODE_STRETCH)
        self._measure_table.setSelectionBehavior(SELECTION_BEHAVIOR_SELECT_ROWS)
        self._measure_table.setSelectionMode(SELECTION_MODE_SINGLE)
        self._measure_table.setEditTriggers(EDIT_TRIGGER_NONE)
        self._measure_table.setMaximumHeight(96)
        self._measure_table.setToolTip(
            "Length: straight line between the endpoints. X: horizontal "
            "separation. Y: depth difference. Angle: endpoint inclination "
            "to horizontal (0\u201390\u00b0), not the steepest seabed slope "
            "between the points. Along seabed: profile length between the "
            "points (snapped measurements only). All values in metres, "
            "independent of the plot's vertical exaggeration.")
        self._measure_table.setVisible(False)

        self._depth_pane = QWidget()
        depth_layout = QVBoxLayout(self._depth_pane)
        depth_layout.setContentsMargins(0, 0, 0, 0)
        depth_layout.setSpacing(0)
        depth_layout.addLayout(depth_toggle_row)
        depth_layout.addWidget(self._measure_controls)
        depth_layout.addWidget(self.plot, 1)
        depth_layout.addWidget(self._measure_table)

        # User-adjustable split between depth and slope panels, persisted.
        self._splitter = _ProfileSplitter(_VERTICAL)
        self._splitter.addWidget(self._depth_pane)
        self._splitter.addWidget(self._slope_pane)
        self._splitter.setStretchFactor(0, 3)
        self._splitter.setStretchFactor(1, 1)
        self._splitter.setCollapsible(0, False)
        self._splitter.setCollapsible(1, False)
        self._ground_pane = QWidget()
        self.ground_layout = QVBoxLayout(self._ground_pane)
        self.ground_layout.setContentsMargins(0, 0, 0, 0)
        self._splitter.addWidget(self._ground_pane)
        self._splitter.setStretchFactor(2, 2)
        self._splitter.setCollapsible(2, False)
        self._ground_pane.hide()
        state = settings.value(f"{_SETTINGS_ROOT}/profile_splitter_state")
        if state is not None:
            try:
                self._splitter.restoreState(state)
            except Exception:
                pass
        self._splitter.splitterMoved.connect(self._save_splitter_state)
        self._splitter.setHandleWidth(7)
        self._splitter.setObjectName("burialProfileSplitter")
        self._splitter.setStyleSheet(
            "QSplitter#burialProfileSplitter::handle:vertical { background: palette(midlight); }"
            "QSplitter#burialProfileSplitter::handle:hover { background: palette(highlight); }")
        for i in (1, 2):
            self._splitter.handle(i).setToolTip("Drag to resize the adjacent plots")

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(2)
        layout.addWidget(self._splitter)

        # Sea level: a real (dashed) data item rather than an InfiniteLine so
        # the y auto-range includes the surface exactly while it is visible.
        self._sea_curve = item.plot(
            [], [], pen=pg.mkPen("#17becf", width=1.5,
                                 style=_PEN_STYLE.DashLine),
            name="Sea level")
        self._sea_curve.setZValue(3)

        self._curve = item.plot([], [], pen=pg.mkPen("#1f77b4", width=2),
                                name="Depth", connect="finite")
        self.guides = DepthGuides(item)
        self._depth_pane.layout().insertWidget(1, self.guides.legend)
        # Peak-preserving decimation: a naive stride can hide exactly the
        # narrow bathymetric spikes burial planning cares about.
        try:
            self._curve.setDownsampling(auto=True, method="peak")
            self._curve.setClipToView(True)
        except Exception:  # pragma: no cover — older pyqtgraph
            pass
        self._vline = pg.InfiniteLine(
            angle=90, movable=False,
            pen=pg.mkPen((120, 120, 120), width=1, style=_PEN_STYLE.DashLine))
        self._vline.setZValue(20)
        self._vline.setVisible(False)
        item.addItem(self._vline, ignoreBounds=True)
        self._readout = pg.TextItem(color=(10, 10, 10), anchor=(0, 1),
                                    fill=pg.mkBrush(255, 255, 255, 220))
        self._readout.setZValue(22)
        self._readout.setVisible(False)
        item.addItem(self._readout, ignoreBounds=True)

        # One band item per overlay kind (see RangeBandItem).
        self._regions: Dict[str, RangeBandItem] = {}
        for kind, (brush, pen) in _REGION_STYLES.items():
            band = RangeBandItem(brush=brush, pen=pen)
            band.setZValue(2 if kind == "excluded" else 1)
            item.addItem(band, ignoreBounds=True)
            self._regions[kind] = band
        # Per-criterion Insufficient Information labels (never painted: the
        # union is painted by the "insufficient" band above).
        self._ii_labels = RangeBandItem()
        # Risk Profile hazards as full-height bands (the alternative is the
        # hazard strip below); min_px keeps point hazards visible.
        self._hazard_full = RangeBandItem(min_px=3.0)
        self._hazard_full.setZValue(3)
        item.addItem(self._hazard_full, ignoreBounds=True)
        self._event_lines: List = []
        # Read-only markers: one painted item (see EventMarkerItem).
        self._event_markers = EventMarkerItem()
        self._event_markers.setZValue(10)
        item.addItem(self._event_markers, ignoreBounds=True)
        # CPTs near the route (Ground Model ▸ CPTs): a marker on the seabed
        # at each CPT's KP; the readout names them.
        self._cpts: List[Tuple[float, str, Optional[str]]] = []
        self._cpt_markers = pg.ScatterPlotItem(
            symbol="t", size=11, pen=pg.mkPen("#ffffff", width=1.0),
            brush=pg.mkBrush("#7a1f5c"))
        self._cpt_markers.setZValue(11)
        self._cpt_markers.sigClicked.connect(self._cpt_clicked)
        item.addItem(self._cpt_markers, ignoreBounds=True)
        self._series: List[Tuple[float, float]] = []
        self._series_ys: List[float] = []
        self._measurements: List[Dict] = []
        self._measure_graphics: List = []
        self._measure_first: Optional[Tuple[Tuple[float, float], bool]] = None
        self._measure_first_marker = None
        self._measure_preview = None
        self._moving_endpoint = False
        self._profile_signature: Tuple = ()
        for keys, slot in (("Escape", self._measure_escape),
                           ("Delete", self.delete_measurement)):
            shortcut = QShortcut(QKeySequence(keys), self)
            shortcut.setContext(_SHORTCUT_CONTEXT)
            shortcut.activated.connect(slot)
        self._sync_measure_controls()
        # Cached KP arrays for the crosshair lookups: rebuilding these lists
        # (up to ~500k floats, three or four times) on EVERY mouse move was
        # the dominant hover cost on long routes.
        self._series_xs: List[float] = []
        self._slope_series: Dict[str, List[Tuple[float, Optional[float]]]] = {}
        self._slope_series_xs: Dict[str, List[float]] = {}
        self._scope: Tuple[float, float] = (0.0, 0.0)
        self._editable = False
        self._slope_half_window_km: Optional[float] = None
        # Map-sync throttle: the crosshair/readout stays immediate, but the
        # canvas marker + tool footprint redraw at most every ~30 ms.
        from qgis.PyQt.QtCore import QTimer

        self._hover_kp: Optional[float] = None
        self._hover_timer = QTimer(self)
        self._hover_timer.setSingleShot(True)
        self._hover_timer.setInterval(30)
        self._hover_timer.timeout.connect(self._emit_hover)

        # Plan-outcome strip: a thin x-linked ViewBox pinned to the top of
        # the plot area, so section colouring never scales with the y-axis.
        self._strip_vb = pg.ViewBox(enableMouse=False, enableMenu=False)
        self._strip_vb.setZValue(5)
        item.scene().addItem(self._strip_vb)
        self._strip_vb.setXLink(item.vb)
        self._strip_vb.enableAutoRange(x=False, y=False)
        self._strip_vb.setYRange(0.0, 1.0, padding=0)
        self._strip_band = RangeBandItem()
        self._strip_vb.addItem(self._strip_band, ignoreBounds=True)
        # Risk Profile hazard strip just under the outcome strip: hazards
        # (often thousands of point picks) never shade the bathymetry.
        self._hazard_vb = pg.ViewBox(enableMouse=False, enableMenu=False)
        self._hazard_vb.setZValue(5)
        item.scene().addItem(self._hazard_vb)
        self._hazard_vb.setXLink(item.vb)
        self._hazard_vb.enableAutoRange(x=False, y=False)
        self._hazard_vb.setYRange(0.0, 1.0, padding=0)
        self._hazard_band = RangeBandItem(min_px=3.0)
        self._hazard_vb.addItem(self._hazard_band, ignoreBounds=True)
        item.vb.sigResized.connect(self._position_strip)
        self._position_strip()
        self._apply_overlay_visibility()

        # Both plots drive one crosshair: hovering or clicking the slope
        # panel behaves exactly like the depth plot (map sync included).
        self.plot.scene().sigMouseMoved.connect(
            lambda pos: self._handle_mouse_moved(pos, self.plot))
        self.plot.scene().sigMouseClicked.connect(
            lambda event: self._handle_mouse_clicked(event, self.plot))
        self.slope_plot.scene().sigMouseMoved.connect(
            lambda pos: self._handle_mouse_moved(pos, self.slope_plot))
        self.slope_plot.scene().sigMouseClicked.connect(
            lambda event: self._handle_mouse_clicked(event, self.slope_plot))

    def _setup_axes(self, plot_item) -> None:
        """Fixed units and a shared left-axis width on a plot item.

        pyqtgraph's SI auto-prefix relabels an axis once tick values pass
        1000 — a long route showed "KP (kkm)" — so depths stay in metres and
        KP in km at any magnitude. The fixed left-axis width keeps both plot
        areas x-aligned regardless of tick label widths.
        """
        for name in ("bottom", "left"):
            axis = plot_item.getAxis(name)
            try:
                axis.enableAutoSIPrefix(False)
            except Exception:  # pragma: no cover — very old pyqtgraph
                pass
        plot_item.getAxis("left").setWidth(_LEFT_AXIS_WIDTH)

    def link_kp_plot(self, plot_widget) -> None:
        """Give another plot the profile's KP range and axis alignment.

        Installation-path deviation is optional and lives in another tab,
        but it represents the same scoped KP domain. Linking through this
        method keeps zoom/pan and the fixed plot-area origin consistent with
        both the depth and slope panels without exposing layout constants.
        """
        other_item = plot_widget.getPlotItem()
        self._setup_axes(other_item)
        other_item.setXLink(self._active_plot.getPlotItem())
        self._linked_plots.append(plot_widget)

    def set_detail_plots(self, bathy, slope, ground, ground_plot):
        """Use the visible plot as KP master, including when bathymetry is hidden."""
        window = self._active_plot.viewRange()[0]
        if bathy:
            master = self.plot
        else:
            master = ground_plot if ground else self.slope_plot
            if self.measuring():
                self.set_measuring(False)
        self._ground_pane.setVisible(ground)
        self._depth_pane.setVisible(bathy)
        self.set_slope_visible(slope)
        if master is not self._active_plot:
            master.setXLink(None)
            self._active_plot = master
            for plot in self._linked_plots:
                if plot is not master:
                    plot.setXLink(master.getPlotItem())
        if self._navigator_enabled:
            self._navigator.set_view(master.getPlotItem().vb)
        master.setXRange(*window, padding=0)

    def set_route_extent(self, start=None, end=None):
        self._route_extent = (start, end) if start is not None and end is not None and end > start else None
        if self._navigator_enabled:
            self._navigator.set_domain(self._route_extent)
            self._navigator.setVisible(self._route_extent is not None)

    def set_navigator_visible(self, visible):
        self._navigator_enabled = visible
        if visible and self._navigator is None:
            from .profile_panels import RouteNavigator
            self._navigator = RouteNavigator()
            self._setup_axes(self._navigator.getPlotItem())
            self.layout().addWidget(self._navigator)
        if self._navigator is not None:
            self._navigator.setVisible(visible and self._route_extent is not None)
            self._navigator.set_view(self._active_plot.getPlotItem().vb if visible else None)
            self._navigator.set_domain(self._route_extent if visible else None)
            if visible:
                self._navigator.curve.setData(self._series_xs, self._series_ys, connect="finite")
            else:
                self._navigator.curve.clear()

    def set_cable_type_ranges(self, ranges, layer_colours=None):
        if self._cable_type_bar is None:
            if not ranges:
                return
            from .profile_panels import CableTypeBar
            self._cable_type_bar = CableTypeBar()
            self.link_kp_plot(self._cable_type_bar)
            self.layout().insertWidget(1 if self._event_lane is not None else 0, self._cable_type_bar)
            self._cable_type_bar.kpHovered.connect(self._hover_at_kp)
            self._cable_type_bar.kpClicked.connect(self.kpClicked)
        self._cable_type_bar.set_ranges(ranges, layer_colours)

    def set_surface_classes(self, ranges, classes):
        if self._surface_class_bar is None:
            if not ranges:
                return
            from .profile_panels import SurfaceClassBar
            self._surface_class_bar = SurfaceClassBar()
            self.link_kp_plot(self._surface_class_bar)
            index = sum(bar is not None for bar in (self._event_lane, self._cable_type_bar))
            self.layout().insertWidget(index, self._surface_class_bar)
            self._surface_class_bar.kpHovered.connect(self._hover_at_kp)
            self._surface_class_bar.kpClicked.connect(self.kpClicked)
        self._surface_class_bar.set_ranges(ranges, classes)

    def set_event_lane_visible(self, visible):
        if visible and self._event_lane is None:
            from .profile_panels import PlanEventLane
            self._event_lane = PlanEventLane(self.plot, compact_when_crowded=True)
            self.link_kp_plot(self._event_lane)
            self.layout().insertWidget(0, self._event_lane)
            self._event_lane.kpHovered.connect(self._hover_at_kp)
            self._event_lane.kpClicked.connect(self.kpClicked)
        self._lane_enabled = visible
        if self._event_lane is not None:
            if visible:
                self._event_lane.leaders.set_cable(self._curve.xData, self._curve.yData)
            else:
                self._event_lane.leaders.set_cable(None, None)
                self._event_lane.layer.set_events([])
                self._event_lane.setToolTip("")
        self._apply_overlay_visibility()

    def set_rpl_lane_events(self, events):
        if self._rpl_lane_events != events:
            self._rpl_lane_events = events
            self._lane_content = None
            self._update_lane()

    def _update_lane(self):
        lane = self._event_lane
        if lane is None:
            return
        options = self.overlay_visible("events"), self.overlay_visible("sections")
        if self._lane_enabled:
            if options != self._lane_content:
                lane.set_rows(self._event_rows if options[0] else [], self._section_rows if options[1] else [],
                              self._event_labels, self._label_method, _event_color, _STRIP_STYLES, self._rpl_lane_events)
                self._lane_content = options
            lane.leaders.setVisible(options[0] or bool(self._rpl_lane_events))
        else:
            lane.hide()
            lane.leaders.hide()
            self._lane_content = None

    def _series_toggled(self, key: str, checked: bool) -> None:
        QSettings().setValue(f"{_SETTINGS_ROOT}/slope_series_{key}",
                             bool(checked))
        curve = self._slope_curves.get(key)
        if curve is not None:
            curve.setVisible(bool(checked))

    def _find_visible_seabed(self):
        view = self.plot.getViewBox()
        (lo, hi), (shallow, deep) = view.viewRange()
        mid = (lo + hi) / 2
        depth = self._snap_depth(mid)
        if depth is None:
            # A missing midpoint can lie in a survey gap. Only fall back to
            # an actual sounding inside the displayed window.
            xs, ys = self._series_xs, self._series_ys
            indices = range(bisect_left(xs, lo), bisect_right(xs, hi))
            nearest = min((i for i in indices if is_finite(ys[i])),
                          key=lambda i: abs(xs[i] - mid), default=None)
            if nearest is None:
                QToolTip.showText(self._find_seabed.mapToGlobal(self._find_seabed.rect().bottomLeft()),
                                  "No sampled seabed in this KP window.", self._find_seabed)
                return
            depth = ys[nearest]
        half_height = (deep - shallow) / 2
        view.setYRange(depth - half_height, depth + half_height, padding=0)

    def _save_splitter_state(self, *_args) -> None:
        QSettings().setValue(f"{_SETTINGS_ROOT}/profile_splitter_state",
                             self._splitter.saveState())

    def _sea_level_toggled(self, checked: bool) -> None:
        QSettings().setValue(f"{_SETTINGS_ROOT}/show_sea_level", bool(checked))
        self._update_sea_level()
        if self.true_scale():
            self._fit_true_scale()

    # -- true scale (1:1) ---------------------------------------------------
    def true_scale(self) -> bool:
        return self._true_scale_toggle.isChecked()

    def set_true_scale(self, on: bool) -> None:
        """Programmatic toggle (the checkbox and menu action follow)."""
        self._true_scale_toggle.setChecked(bool(on))

    def _true_scale_toggled(self, checked: bool) -> None:
        self._true_scale_action.blockSignals(True)
        try:
            self._true_scale_action.setChecked(bool(checked))
        finally:
            self._true_scale_action.blockSignals(False)
        vb = self.plot.getPlotItem().vb
        if checked:
            # Aspect locking and y auto-visible fight each other: the
            # locked view derives its own y span from the KP window.
            vb.setAutoVisible(y=False)
            vb.enableAutoRange(y=False)
            vb.setAspectLocked(True, ratio=_TRUE_SCALE_RATIO)
            self._fit_true_scale()
        else:
            vb.setAspectLocked(False)
            vb.enableAutoRange(y=True)
            vb.setAutoVisible(y=True)
            self.reset_scope_view()

    def _fit_true_scale(self) -> None:
        """Frame the scope at 1:1 with the profile (and sea level) in view.

        With the aspect locked pyqtgraph widens whichever axis it must to
        keep the whole target range visible, so asking for the scope in x
        and the data span in y shows the true-scale profile centred.
        """
        lo, hi = self._scope
        if hi <= lo:
            return
        ys = [depth for kp, depth in self._series
              if depth is not None and depth == depth and lo <= kp <= hi]
        if ys:
            y_lo, y_hi = min(ys), max(ys)
        else:
            y_lo, y_hi = 0.0, 1.0
        if self._sea_toggle.isChecked():
            y_lo = min(y_lo, 0.0)
        if y_hi <= y_lo:
            y_hi = y_lo + 1.0
        self.plot.getPlotItem().vb.setRange(
            xRange=(lo, hi), yRange=(y_lo, y_hi), padding=0.02)

    # -- measurements (two-point, as in the KP Mouse profile window) --------
    def measuring(self) -> bool:
        return self._measure_toggle.isChecked()

    def set_measuring(self, on: bool) -> None:
        self._measure_toggle.setChecked(bool(on))

    def measurements(self) -> List[Dict]:
        """Copies of the placed measurements (endpoints in metres)."""
        return [dict(m) for m in self._measurements]

    def _measure_toggled(self, checked: bool) -> None:
        self._measure_action.blockSignals(True)
        try:
            self._measure_action.setChecked(bool(checked))
        finally:
            self._measure_action.blockSignals(False)
        self._measure_first = None
        self._hide_measure_preview()
        self._sync_measure_controls()

    def _sync_measure_controls(self) -> None:
        measuring = self.measuring()
        has_rows = bool(self._measurements)
        self._measure_controls.setVisible(measuring or has_rows)
        self._snap_toggle.setVisible(measuring)
        self._measure_delete.setVisible(measuring or has_rows)
        self._measure_clear.setVisible(measuring or has_rows)
        self._measure_delete.setEnabled(has_rows or self._measure_first is not None)
        self._measure_clear.setEnabled(has_rows or self._measure_first is not None)
        self._measure_table.setVisible(has_rows)
        if not measuring:
            hint = ""
        elif self._measure_first is not None:
            hint = "Click the second point (Esc cancels)."
        elif not self._series:
            hint = "No profile to measure yet."
        else:
            hint = ("Click two points on the depth plot; drag to pan, "
                    "scroll to zoom. Esc leaves measuring.")
        self._measure_hint.setText(hint)
        self._measure_hint.setVisible(bool(hint))

    def _snap_depth(self, kp: float) -> Optional[float]:
        if not self._series_xs:
            return None
        depth = interpolate_covered(self._series_xs, self._series_ys, kp)
        return float(depth) if is_finite(depth) else None

    def _measure_point(self, kp: float, depth_m: float,
                       snapped: bool) -> Optional[Tuple[float, float]]:
        """(x_m, z_m) for a plot position, snapped to the profile if asked."""
        if snapped:
            snapped_depth = self._snap_depth(kp)
            if snapped_depth is None:
                return None
            depth_m = snapped_depth
        if not is_finite(kp) or not is_finite(depth_m):
            return None
        return (float(kp) * 1000.0, float(depth_m))

    def _measure_click(self, kp: float, depth_m: float) -> bool:
        """Place an endpoint at a depth-plot position. True when consumed."""
        snapped = self._snap_toggle.isChecked()
        point = self._measure_point(kp, depth_m, snapped)
        if point is None:
            self._measure_hint.setText(
                "No profile depth there — click within the sampled profile "
                "or untick Snap to profile.")
            self._measure_hint.setVisible(True)
            return True
        if self._measure_first is None:
            self._measure_first = (point, snapped)
            self._hide_measure_preview()
            self._draw_first_point(point)
            self._sync_measure_controls()
            return True
        first, first_snapped = self._measure_first
        if first_snapped != snapped:
            # Snapping changed mid-measurement: start again from this point.
            self._measure_first = (point, snapped)
            self._draw_first_point(point)
            self._sync_measure_controls()
            return True
        self._add_measurement(first, point, snapped)
        return True

    def _seabed_series_m(self):
        return ([x * 1000.0 for x in self._series_xs], self._series_ys)

    def _add_measurement(self, a: Tuple[float, float], b: Tuple[float, float],
                         snapped: bool) -> None:
        xs_m, ys = self._seabed_series_m() if snapped else (None, None)
        self._measurements.append({
            "a": a, "b": b, "snapped": snapped,
            "metrics": measurement(a, b, xs_m, ys)})
        self._measure_first = None
        self._hide_measure_preview()
        self._redraw_measurements()

    def _draw_first_point(self, point: Tuple[float, float]) -> None:
        if self._measure_first_marker is None:
            self._measure_first_marker = self.plot.getPlotItem().plot(
                [], [], pen=None, symbol="o", symbolSize=8,
                symbolBrush=_MEASURE_COLOR, symbolPen=pg.mkPen(_MEASURE_COLOR))
            self._measure_first_marker.setZValue(30)
        self._measure_first_marker.setData([point[0] / 1000.0], [point[1]])
        self._measure_first_marker.setVisible(True)

    def _hide_measure_preview(self) -> None:
        if self._measure_preview is not None:
            for graphic in self._measure_preview:
                graphic.hide()
        if self._measure_first is None and self._measure_first_marker is not None:
            self._measure_first_marker.setVisible(False)

    def _measure_move(self, pos, plot) -> None:
        """Rubber-band triangle from the first point to the cursor."""
        if self._measure_first is None or plot is not self.plot:
            self._hide_measure_preview()
            return
        if not plot.sceneBoundingRect().contains(pos):
            self._hide_measure_preview()
            return
        view = plot.getViewBox().mapSceneToView(pos)
        first, snapped = self._measure_first
        point = self._measure_point(float(view.x()), float(view.y()), snapped)
        if point is None:
            self._hide_measure_preview()
            return
        if self._measure_preview is None:
            self._measure_preview = self._make_triangle(preview=True)
        self._update_triangle(self._measure_preview, first, point,
                              measurement(first, point))

    def _make_triangle(self, preview: bool = False):
        item = self.plot.getPlotItem()
        diagonal = pg.PlotDataItem(pen=pg.mkPen(
            _MEASURE_COLOR, width=2,
            style=_PEN_STYLE.DashLine if preview else _PEN_STYLE.SolidLine))
        legs = pg.PlotDataItem(pen=pg.mkPen(_MEASURE_COLOR, width=1,
                                            style=_PEN_STYLE.DashLine))
        labels = [pg.TextItem(color=_MEASURE_TEXT_COLOR, anchor=anchor,
                              fill=pg.mkBrush(255, 255, 255, 210))
                  for anchor in ((0.5, 1), (0.5, 0), (0, 0.5))]
        graphics = (diagonal, legs, *labels)
        for graphic in graphics:
            graphic.setZValue(31)
            item.addItem(graphic, ignoreBounds=True)
        return graphics

    @staticmethod
    def _angle_text(values: Dict) -> str:
        angle = values.get("angle_deg")
        return "\u2014" if angle is None else f"{angle:.2f}\u00b0"

    @staticmethod
    def _measure_cells(values: Dict) -> List[str]:
        seabed = values.get("seabed_distance_m")
        return [f"{values['endpoint_distance_m']:.2f}",
                f"{values['width_m']:.2f}",
                f"{values['height_m']:.2f}",
                BurialProfileWidget._angle_text(values),
                "\u2014" if seabed is None else f"{seabed:.2f}"]

    def _update_triangle(self, graphics, a, b, values: Dict,
                         number: Optional[int] = None) -> None:
        # Plot units: x in km, depth in m (positive down, inverted axis).
        ax, az, bx, bz = a[0] / 1000.0, a[1], b[0] / 1000.0, b[1]
        diagonal, legs, length_label, x_label, y_label = graphics
        diagonal.setData([ax, bx], [az, bz])
        legs.setData([ax, bx, bx], [az, az, bz])   # right angle at (b.x, a.z)
        length, width, height, angle, _seabed = self._measure_cells(values)
        prefix = f"{number}: " if number is not None else ""
        # Labels sit outside the triangle so shallow slopes do not stack
        # the X and diagonal text; the depth axis is always inverted here.
        down_on_screen = (bz - az) >= 0
        x_label.setAnchor((0.5, 1 if down_on_screen else 0))
        length_label.setAnchor((0.5, 0 if down_on_screen else 1))
        y_label.setAnchor((0 if bx >= ax else 1, 0.5))
        length_label.setText(f"{prefix}Length {length} m / {angle}")
        length_label.setPos((ax + bx) / 2.0, (az + bz) / 2.0)
        x_label.setText(f"X {width} m")
        x_label.setPos((ax + bx) / 2.0, az)
        y_label.setText(f"Y {height} m")
        y_label.setPos(bx, (az + bz) / 2.0)
        for graphic in graphics:
            graphic.show()
        x_label.setVisible(abs(bx - ax) > 1e-12)
        y_label.setVisible(abs(bz - az) > 1e-12)

    def _remove_measurement_graphics(self) -> None:
        item = self.plot.getPlotItem()
        for graphics, handles in self._measure_graphics:
            for graphic in list(graphics) + list(handles):
                try:
                    item.removeItem(graphic)
                except Exception:
                    pass
        self._measure_graphics = []

    def _redraw_measurements(self) -> None:
        self._remove_measurement_graphics()
        item = self.plot.getPlotItem()
        self._measure_table.setRowCount(len(self._measurements))
        for row, m in enumerate(self._measurements):
            graphics = self._make_triangle()
            handles = []
            for endpoint, point in enumerate((m["a"], m["b"])):
                handle = pg.TargetItem(
                    pos=(point[0] / 1000.0, point[1]), size=11, symbol="o",
                    movable=True, pen=pg.mkPen(_MEASURE_COLOR),
                    brush=pg.mkBrush("#ffffff"),
                    hoverPen=pg.mkPen("#1565c0", width=2))
                handle.setZValue(100)
                item.addItem(handle, ignoreBounds=True)
                handle.sigPositionChanged.connect(
                    lambda target, r=row, e=endpoint:
                    self._move_endpoint(r, e, target))
                handles.append(handle)
            self._measure_graphics.append((graphics, handles))
            self._update_triangle(graphics, m["a"], m["b"], m["metrics"], row + 1)
            self._fill_measure_row(row, m)
        self._sync_measure_controls()

    def _fill_measure_row(self, row: int, m: Dict) -> None:
        cells = [str(row + 1)] + self._measure_cells(m["metrics"])
        for column, value in enumerate(cells):
            cell = QTableWidgetItem(value)
            cell.setFlags(_ITEM_FLAG.ItemIsEnabled | _ITEM_FLAG.ItemIsSelectable)
            cell.setToolTip("Snapped to the profile" if m["snapped"]
                            else "Free points (not snapped)")
            self._measure_table.setItem(row, column, cell)

    def _move_endpoint(self, row: int, endpoint: int, target) -> None:
        if self._moving_endpoint or row >= len(self._measurements):
            return
        m = self._measurements[row]
        key = "a" if endpoint == 0 else "b"
        kp, depth = float(target.pos().x()), float(target.pos().y())
        point = self._measure_point(kp, depth, m["snapped"])
        if point is None:
            point = m[key]  # stay at the last valid position at gaps
        self._moving_endpoint = True
        try:
            target.setPos(point[0] / 1000.0, point[1])
            m[key] = point
            xs_m, ys = self._seabed_series_m() if m["snapped"] else (None, None)
            m["metrics"] = measurement(m["a"], m["b"], xs_m, ys)
            graphics, _handles = self._measure_graphics[row]
            self._update_triangle(graphics, m["a"], m["b"], m["metrics"], row + 1)
            self._fill_measure_row(row, m)
        finally:
            self._moving_endpoint = False

    def delete_measurement(self) -> None:
        """Drop the pending endpoint, else the selected (or last) row."""
        if self._measure_first is not None:
            self._measure_first = None
            self._hide_measure_preview()
            self._sync_measure_controls()
            return
        if not self._measurements:
            return
        row = self._measure_table.currentRow()
        self._measurements.pop(row if 0 <= row < len(self._measurements) else -1)
        self._redraw_measurements()

    def clear_measurements(self) -> None:
        self._measurements = []
        self._measure_first = None
        self._hide_measure_preview()
        self._remove_measurement_graphics()
        self._measure_table.setRowCount(0)
        self._sync_measure_controls()

    def _measure_escape(self) -> None:
        if self._measure_first is not None:
            self.delete_measurement()
        elif self.measuring():
            self.set_measuring(False)

    def _profile_fingerprint(self) -> Tuple:
        xs, ys = self._series_xs, self._series_ys
        if not xs:
            return ()
        step = max(1, len(xs) // 64)
        return (len(xs), xs[0], xs[-1],
                tuple(ys[i] if ys[i] == ys[i] else None for i in range(0, len(xs), step)))

    def _update_sea_level(self) -> None:
        lo, hi = self._scope
        show = self._sea_toggle.isChecked() and hi > lo
        self._sea_curve.setData([lo, hi] if show else [],
                                [0.0, 0.0] if show else [])
        self._sea_curve.setVisible(show)

    # -- data ---------------------------------------------------------------
    def set_scope(self, start_kp: float, end_kp: float) -> None:
        lo, hi = min(start_kp, end_kp), max(start_kp, end_kp)
        self._scope = (lo, hi)
        # Generation pads an unset scope by 1e-9 km. That numerical guard
        # is not a useful viewport: keep an empty plot at a readable scale.
        self._active_plot.setXRange(lo, hi if hi - lo > 1e-9 else lo + 1.0, padding=0.02)
        self._update_sea_level()

    def set_slope_window_m(self, step_m: float) -> None:
        """Match the crosshair slope to the local profile scale.

        The readout differences depths at ±(profile station step), matching
        the local slope panel and Auto slope rules. An explicit rule-level
        vehicle footprint can intentionally use a wider evaluation length.
        """
        try:
            self._slope_half_window_km = max(float(step_m), 1.0) / 1000.0
        except (TypeError, ValueError):
            self._slope_half_window_km = None

    def set_profile(self, series: List[Tuple[float, float]]) -> None:
        """series: (kp_km, depth_m magnitude).

        The full series is handed to pyqtgraph; peak-preserving auto
        downsampling keeps rendering fast without hiding narrow spikes.
        """
        self._series = sorted(series)
        xs = [kp for kp, _d in self._series]
        ys = [float("nan") if d is None else d for _kp, d in self._series]
        self._series_xs = xs  # cached for the per-hover lookups
        self._series_ys = ys
        self._find_seabed.setEnabled(bool(xs) and any(is_finite(y) for y in ys))
        self._curve.setData(xs, ys, connect="finite")
        if self._lane_enabled:
            self._event_lane.leaders.set_cable(self._curve.xData, self._curve.yData)
        if self._navigator_enabled:
            self._navigator.curve.setData(xs, ys, connect="finite")
        self._place_cpt_markers()
        # Measurements belong to the profile they were placed on: a
        # different profile (resample, other plan) drops them, while the
        # empty-then-same redraw every refresh performs keeps them.
        if xs:
            signature = self._profile_fingerprint()
            if self._measurements and signature != self._profile_signature:
                self.clear_measurements()
            self._profile_signature = signature
        self._sync_measure_controls()

    def set_overlays(self, context: generation.ResolutionContext,
                     rule_names: Optional[Dict[str, str]] = None) -> None:
        """Resolved exclusion overlays. ``rule_names`` (rule_id -> name)
        labels Insufficient Information with the criteria that had no data
        and feeds the Overlays menu's per-criterion filter."""
        self._overlay_context = context or generation.ResolutionContext()
        self._overlay_rule_names = dict(rule_names or {})
        context = self._overlay_context
        self._regions["excluded"].set_ranges(
            (v.start_km, v.end_km, self._exclusion_label(v))
            for v in context.excluded)
        self._regions["screening"].set_ranges(
            (v.start_km, v.end_km, "Screening Criterion — flags for assessment")
            for v in context.screening)
        self._regions["influence"].set_ranges(
            (z.start_km, z.end_km,
             f"Constraint Influence Zone of {z.rule_name}")
            for z in context.influence)
        self._apply_insufficient_filter()

    def _exclusion_label(self, verdict: eng.RangeVerdict) -> str:
        """``Exclusion Area — <rules>``: the criteria covering the range,
        the one that set the exclusion first."""
        rule_ids = list(verdict.fired_rule_ids or [])
        if verdict.dominant_rule_id:
            rule_ids = [verdict.dominant_rule_id] + [
                rid for rid in rule_ids if rid != verdict.dominant_rule_id]
        names: List[str] = []
        for rule_id in rule_ids:
            name = self._overlay_rule_names.get(str(rule_id), "")
            if name and name not in names:
                names.append(name)
        return "Exclusion Area — " + ", ".join(names) if names \
            else "Exclusion Area"

    def insufficient_sources(self) -> List[Tuple[str, str, float]]:
        """``(key, label, km)`` of the criteria behind the displayed
        Insufficient Information (``_II_OTHER`` for unattributed ranges)."""
        context = self._overlay_context
        insufficient = list(context.insufficient)
        if not insufficient:
            return []
        out = []
        claimed: List[Interval] = []
        for rule_id, gaps in (getattr(context, "rule_nodata", None) or {}).items():
            inside = _intersect(insufficient, gaps)
            km = sum(iv.length_km for iv in inside)
            if km <= 1e-9:
                continue
            claimed.extend(gaps)
            out.append((rule_id, self._overlay_rule_names.get(
                rule_id, "criterion (deleted)"), km))
        out.sort(key=lambda item: item[1].lower())
        rest = eng.subtract_intervals(insufficient, eng.normalize(claimed))
        rest_km = sum(iv.length_km for iv in rest)
        if rest_km > 1e-9:
            out.append((_II_OTHER, "Other / not attributed", rest_km))
        return out

    def _visible_insufficient(self) -> List[Interval]:
        context = self._overlay_context
        insufficient = list(context.insufficient)
        if not self._ii_hidden or not insufficient:
            return insufficient
        by_rule = getattr(context, "rule_nodata", None) or {}
        shown: List[Interval] = []
        claimed: List[Interval] = []
        for rule_id, gaps in by_rule.items():
            claimed.extend(gaps)
            if rule_id not in self._ii_hidden:
                shown.extend(gaps)
        visible = _intersect(insufficient, eng.normalize(shown))
        if _II_OTHER not in self._ii_hidden:
            visible += eng.subtract_intervals(insufficient,
                                              eng.normalize(claimed))
        return eng.normalize(visible)

    def _apply_insufficient_filter(self) -> None:
        context = self._overlay_context
        visible = self._visible_insufficient()
        self._regions["insufficient"].set_ranges(
            (iv.start_km, iv.end_km, "Insufficient Information")
            for iv in visible)
        # Per-criterion labels for the readout, limited to what is shown.
        labels = []
        for rule_id, gaps in (getattr(context, "rule_nodata", None) or {}).items():
            if rule_id in self._ii_hidden:
                continue
            name = self._overlay_rule_names.get(rule_id, "criterion")
            for iv in _intersect(visible, gaps):
                labels.append((iv.start_km, iv.end_km, f"  no data: {name}"))
        self._ii_labels.set_ranges(labels)

    def set_hazards(self, hazards: List[Dict], scale=DEFAULT_SCALE) -> None:
        """Risk Profile hazards on the hazard strip, coloured by risk."""
        self._hazards = list(hazards or [])
        self._risk_scale = scale
        self._apply_hazards()

    def _apply_hazards(self) -> None:
        colors = ui_helpers.risk_colors(self._risk_scale)
        strip, full = [], []
        for hazard in self._hazards:
            level = hazard.get("risk") or ""
            if level in self._hazard_levels_hidden:
                continue
            try:
                start = float(hazard.get("kp"))
                end_value = hazard.get("end_kp")
                end = float(end_value) if end_value is not None else start
            except (TypeError, ValueError):
                continue
            base = colors.get(level, colors[schema.RISK_UNASSIGNED])
            color = QColor(base)
            color.setAlpha(_HAZARD_ALPHA)
            shade = QColor(base)
            shade.setAlpha(_HAZARD_FULL_ALPHA)
            text = (f"Hazard: {hazard.get('label') or 'hazard'} "
                    f"[{self._risk_scale.caption(level)}]")
            strip.append((start, end, text, color))
            full.append((start, end, text, shade))
        self._hazard_band.set_ranges(strip)
        self._hazard_full.set_ranges(full)

    def hazard_style(self) -> str:
        return self._hazard_style

    def set_hazard_style(self, style: str) -> None:
        """Hazards as full-height bands or the top strip (persisted)."""
        if style not in (HAZARD_STYLE_FULL, HAZARD_STYLE_STRIP):
            return
        self._hazard_style = style
        QSettings().setValue(f"{_SETTINGS_ROOT}/profile_hazard_style", style)
        self._apply_overlay_visibility()

    def _active_hazard_band(self) -> RangeBandItem:
        return (self._hazard_full if self._hazard_style == HAZARD_STYLE_FULL
                else self._hazard_band)

    def set_slope_visible(self, visible: bool) -> None:
        self._slope_pane.setVisible(bool(visible))
        self._update_kp_axis_titles()

    def set_slope_limits(self, limits, source=""):
        for key, color in (("up", "#ab5600"), ("down", "#ab5600"), ("port", "#66358b"), ("starboard", "#66358b")):
            runs = limits.get(key, [])
            if not runs and key not in self._limit_curves:
                continue
            if key not in self._limit_curves:
                pen = pg.mkPen(color, width=1.6, style=_PEN_STYLE.DashLine)
                self._limit_curves[key] = self.slope_plot.plot([], [], pen=pen, connect="finite")
            xs, ys, _ = plot_band(runs)
            self._limit_curves[key].setData(xs, ys, connect="finite")
        self.limit_legend.setText(
            f"{source} limits · dashed orange: uphill/downhill pitch · dashed purple: cross tilt (±)"
            if any(limits.values()) else f"{source} limits · no limits specified for this scope")
        self.limit_legend.setVisible(bool(source))

    def _update_kp_axis_titles(self):
        # Keep KP ticks on every detail plot, including when lower plots are
        # scrolled out of view. Only the last detail plot needs the units title.
        ground_hidden = self._ground_pane.isHidden()
        self.plot.getAxis("bottom").showLabel(ground_hidden and self._slope_pane.isHidden())
        self.slope_plot.getAxis("bottom").showLabel(ground_hidden)

    def set_slope_series(self, long_series, cross_series, abs_series, cross_max_series=None) -> None:
        """Series are (kp, degrees|None) lists; None renders as a gap."""
        nan = float("nan")
        for key, series in (("long", long_series), ("cross", cross_series),
                            ("abs", abs_series), ("cross_max", cross_max_series)):
            series = list(series or [])
            self._slope_series[key] = series
            xs = [kp for kp, _v in series]
            ys = [nan if v is None else float(v) for _kp, v in series]
            self._slope_series_xs[key] = xs  # cached for hover lookups
            self._slope_curves[key].setData(xs, ys, connect="finite")

    def _slope_series_value_at(self, key: str, kp: float) -> Optional[float]:
        """Nearest stored slope-series value at kp (None = gap/no series)."""
        series = self._slope_series.get(key) or []
        if not series:
            return None
        import bisect

        xs = self._slope_series_xs.get(key) or [p[0] for p in series]
        i = bisect.bisect_left(xs, kp)
        candidates = [j for j in (i - 1, i) if 0 <= j < len(series)]
        if not candidates:
            return None
        j = min(candidates, key=lambda j: abs(xs[j] - kp))
        return series[j][1]

    def _position_strip(self) -> None:
        """Pin the outcome strip to the top of the plot area (fixed height)."""
        vb = self.plot.getPlotItem().vb
        rect = vb.sceneBoundingRect()
        top = rect.top()
        hazard_vb = getattr(self, "_hazard_vb", None)
        for strip, height in ((self._strip_vb, _STRIP_HEIGHT_PX),
                              (hazard_vb, _HAZARD_STRIP_PX)):
            if strip is None:
                continue
            strip.setGeometry(QRectF(rect.left(), top, rect.width(), height))
            try:
                strip.linkedViewChanged(vb, strip.XAxis)
            except Exception:
                pass
            strip.setYRange(0.0, 1.0, padding=0)
            if strip.isVisible():
                top += height + 1

    def set_sections(self, sections: List[Dict]) -> None:
        """Colour the top strip with the plan outcome (burial/skip/insufficient)."""
        ranges = []
        for section in sections or []:
            style = _STRIP_STYLES.get(section.get("kind") or "")
            if style is None:
                continue
            try:
                start = float(section.get("start_kp"))
                end = float(section.get("end_kp"))
            except (TypeError, ValueError):
                continue
            color, label = style
            text = (f"{label} KP {schema.format_kp(start)}-"
                    f"{schema.format_kp(end)}")
            conclusion = schema.CONCLUSION_LABELS.get(
                section.get("conclusion") or "", "")
            if conclusion:
                text += f" — {conclusion}"
            ranges.append((start, end, text, color))
        self._strip_band.set_ranges(ranges)
        self._section_rows = sections or []
        self._lane_content = None
        self._update_lane()

    def set_cpts(self, points) -> None:
        """CPT markers on the seabed, with an optional id for opening a log."""
        self._cpts = sorted(((float(p[0]), str(p[1]), p[2] if len(p) > 2 else None) for p in points or []),
                            key=lambda point: (point[0], point[1]))
        self._place_cpt_markers()

    def _cpt_clicked(self, _item, spots, *_args):
        if not self.measuring() and len(spots) and spots[0].data():
            self.cptClicked.emit(spots[0].data())

    def _place_cpt_markers(self) -> None:
        spots = []
        if self._cpts and self._series_xs:
            depths = [d for _x, d in self._series]
            for kp, _label, cpt_id in self._cpts:
                depth = interpolate_covered(self._series_xs, depths, kp)
                if depth is not None:
                    spots.append((kp, depth, cpt_id))
        self._cpt_markers.setData([s[0] for s in spots], [s[1] for s in spots], data=[s[2] for s in spots])
        self._cpt_markers.setVisible(bool(spots) and self.overlay_visible("cpts"))

    def cpt_labels_at(self, kp: float, pixels: float = 6.0) -> List[str]:
        if not self._cpts or not self.overlay_visible("cpts"):
            return []
        try:
            tolerance = abs(self.plot.getPlotItem().vb.viewPixelSize()[0]) * pixels
        except Exception:
            tolerance = 0.0
        return [f"CPT {label}" for cpt_kp, label, _ident in self._cpts if abs(cpt_kp - kp) <= tolerance]

    def overlay_labels_at(self, kp: float) -> List[str]:
        """Overlay/section descriptions under a KP (the old region tooltips).

        Hidden overlays contribute nothing, so the readout matches the plot.
        """
        labels: List[str] = list(self.cpt_labels_at(kp))
        for kind in ("excluded", "screening", "influence", "insufficient"):
            if not self._overlay_visible.get(kind, True):
                continue
            for label in self._regions[kind].labels_at(kp):
                if label not in labels:
                    labels.append(label)
            if kind == "insufficient":
                for label in self._ii_labels.labels_at(kp)[:3]:
                    if label not in labels:
                        labels.append(label)
        if self._overlay_visible.get("hazards", True):
            hazards = self._active_hazard_band().labels_at(kp)
            labels.extend(hazards[:3])
            if len(hazards) > 3:
                labels.append(f"  … {len(hazards) - 3} more hazards here")
        if self._overlay_visible.get("sections", True):
            labels.extend(self._strip_band.labels_at(kp))
        return labels

    # -- overlay visibility (Overlays menu) -----------------------------------
    @staticmethod
    def _load_json_setting(name: str, default):
        raw = QSettings().value(f"{_SETTINGS_ROOT}/{name}", "", type=str)
        try:
            value = json.loads(raw) if raw else default
        except (TypeError, ValueError):
            return default
        return value if isinstance(value, type(default)) else default

    @staticmethod
    def _save_json_setting(name: str, value) -> None:
        QSettings().setValue(f"{_SETTINGS_ROOT}/{name}", json.dumps(value))

    def overlay_visible(self, key: str) -> bool:
        return bool(self._overlay_visible.get(key, True))

    def set_overlay_visible(self, key: str, visible: bool) -> None:
        self._overlay_visible[key] = bool(visible)
        QSettings().setValue(f"{_SETTINGS_ROOT}/profile_overlay_{key}",
                             bool(visible))
        self._apply_overlay_visibility()

    def set_insufficient_source_visible(self, key: str, visible: bool) -> None:
        if visible:
            self._ii_hidden.discard(key)
        else:
            self._ii_hidden.add(key)
        self._save_json_setting("profile_ii_hidden", sorted(self._ii_hidden))
        self._apply_insufficient_filter()
        self._sync_overlay_button()

    def set_hazard_level_visible(self, level: str, visible: bool) -> None:
        if visible:
            self._hazard_levels_hidden.discard(level)
        else:
            self._hazard_levels_hidden.add(level)
        self._save_json_setting("profile_hazard_levels_hidden",
                                sorted(self._hazard_levels_hidden))
        self._apply_hazards()
        self._sync_overlay_button()

    def _apply_overlay_visibility(self) -> None:
        for kind, band in self._regions.items():
            band.setVisible(self.overlay_visible(kind))
        hazards = self.overlay_visible("hazards")
        full = self._hazard_style == HAZARD_STYLE_FULL
        self._hazard_full.setVisible(hazards and full)
        self._hazard_vb.setVisible(hazards and not full)
        self._strip_vb.setVisible(self.overlay_visible("sections") and not self._lane_enabled)
        cpts = getattr(self, "_cpt_markers", None)
        if cpts is not None:
            cpts.setVisible(self.overlay_visible("cpts") and bool(self._cpts))
        self._event_markers.setVisible(self.overlay_visible("events") and not self._lane_enabled)
        for line in self._event_lines:
            line.setVisible(self.overlay_visible("events"))
            if getattr(line, "label", None) is not None:
                line.label.setVisible(not self._lane_enabled)
        self._update_lane()
        self._position_strip()
        self._sync_overlay_button()

    def _hidden_overlay_count(self) -> int:
        hidden = sum(1 for key, _l, _c in _OVERLAY_LABELS
                     if not self.overlay_visible(key))
        if self.overlay_visible("insufficient") and self._ii_hidden:
            present = {key for key, _label, _km in self.insufficient_sources()}
            if present & self._ii_hidden:
                hidden += 1
        if self.overlay_visible("hazards") and self._hazard_levels_hidden:
            hidden += 1
        return hidden

    def _sync_overlay_button(self) -> None:
        hidden = self._hidden_overlay_count()
        self._overlay_button.setText(
            f"Overlays ({hidden} hidden)" if hidden else "Overlays")

    @staticmethod
    def _swatch(color: str) -> QIcon:
        pixmap = QPixmap(12, 12)
        pixmap.fill(QColor(color))
        return QIcon(pixmap)

    def _rebuild_overlay_menu(self) -> None:
        menu = self._overlay_menu
        menu.clear()
        for key, label, color in _OVERLAY_LABELS:
            action = menu.addAction(self._swatch(color), label)
            action.setCheckable(True)
            action.setChecked(self.overlay_visible(key))
            action.toggled.connect(
                lambda checked, k=key: self.set_overlay_visible(k, checked))
            if key == "insufficient":
                sources = self.insufficient_sources()
                sub = menu.addMenu("    Insufficient Information from")
                sub.setToolTipsVisible(True)
                sub.setEnabled(bool(sources) and self.overlay_visible(key))
                if not sources:
                    sub.setTitle("    Insufficient Information from (none)")
                for source_key, name, km in sources:
                    item = sub.addAction(f"{name}  ({km:.3f} km)")
                    item.setCheckable(True)
                    item.setChecked(source_key not in self._ii_hidden)
                    item.setToolTip(
                        "No-data ranges this criterion could not evaluate. "
                        "Hiding them is display-only — the plan's "
                        "Insufficient Information sections are unchanged "
                        "(resolve those in Plan Builder).")
                    item.toggled.connect(
                        lambda checked, k=source_key:
                        self.set_insufficient_source_visible(k, checked))
                if sources:
                    sub.addSeparator()
                    show_all = sub.addAction("Show all")
                    show_all.triggered.connect(self._show_all_insufficient)
            elif key == "hazards":
                display = menu.addMenu("    Hazard display")
                display.setToolTipsVisible(True)
                display.setEnabled(self.overlay_visible(key))
                for style, style_label, tip in _HAZARD_STYLES:
                    choice = display.addAction(style_label)
                    choice.setCheckable(True)
                    choice.setChecked(self._hazard_style == style)
                    choice.setToolTip(tip)
                    choice.triggered.connect(
                        lambda _checked, st=style: self.set_hazard_style(st))
                sub = menu.addMenu("    Hazard risk levels")
                sub.setEnabled(self.overlay_visible(key))
                for level in (*reversed(self._risk_scale.levels), ""):
                    item = sub.addAction(self._risk_scale.caption(level))
                    item.setCheckable(True)
                    item.setChecked(level not in self._hazard_levels_hidden)
                    item.toggled.connect(
                        lambda checked, lv=level:
                        self.set_hazard_level_visible(lv, checked))
        menu.addSeparator()
        reset = menu.addAction("Show all overlays")
        reset.triggered.connect(self.show_all_overlays)

    def _show_all_insufficient(self) -> None:
        self._ii_hidden.clear()
        self._save_json_setting("profile_ii_hidden", [])
        self._apply_insufficient_filter()
        self._sync_overlay_button()

    def show_all_overlays(self) -> None:
        for key, _label, _color in _OVERLAY_LABELS:
            self._overlay_visible[key] = True
            QSettings().setValue(f"{_SETTINGS_ROOT}/profile_overlay_{key}",
                                 True)
        self._hazard_levels_hidden.clear()
        self._save_json_setting("profile_hazard_levels_hidden", [])
        self._apply_hazards()
        self._show_all_insufficient()
        self._apply_overlay_visibility()

    def set_events(self, events: List[Dict], method: str, editable: bool = False,
                   labels: Optional[Dict[str, str]] = None) -> None:
        """Event markers: one painted item normally; draggable lines in
        edit mode (the profile drag toggle), where per-event handles are
        the point. ``labels`` ({event_id: text}) gives per-section tool
        labels (PLDN/PLUP, Start/End PLB); ``method`` is the fallback."""
        item = self.plot.getPlotItem()
        for line in self._event_lines:
            item.removeItem(line)
        self._event_lines = []
        self._editable = editable
        self._event_rows, self._event_labels, self._label_method = events, labels or {}, method
        self._lane_content = None
        painted = []
        lo, hi = self._scope
        for event in events:
            try:
                kp = float(event.get("kp"))
            except (TypeError, ValueError):
                continue
            is_start = event.get("event_type") == schema.EVENT_BURIAL_START
            status = event.get("status") or ""
            color = _event_color(status)
            style = _PEN_STYLE.SolidLine if status == schema.EVENT_STATUS_CONFIRMED \
                else _PEN_STYLE.DashLine
            label = (self._event_labels.get(str(event.get("event_id") or ""))
                     or ev.event_label(event.get("event_type") or "", method))
            marker = "▼" if is_start else "▲"
            text = f"{marker} {label} {schema.format_kp(kp)}"
            pen = pg.mkPen(color, width=2, style=style)
            movable = editable and not int(event.get("locked") or 0)
            if not editable:
                painted.append((kp, pen, text, 0 if is_start else 1))
                continue
            try:
                line = pg.InfiniteLine(
                    pos=kp, angle=90, movable=movable, pen=pen, label=text,
                    labelOpts={"position": 0.92 if is_start else 0.84,
                               "color": color, "movable": False})
            except TypeError:  # older pyqtgraph without label kwargs
                line = pg.InfiniteLine(pos=kp, angle=90, movable=movable,
                                       pen=pen)
            line.setZValue(10)
            line.setToolTip(text)
            if hi > lo and movable:
                line.setBounds((lo, hi))
            line._bp_event_id = event.get("event_id") or ""
            line._bp_original_kp = kp
            if movable:
                line.sigPositionChangeFinished.connect(self._on_line_moved)
            item.addItem(line, ignoreBounds=True)
            self._event_lines.append(line)
        self._event_markers.set_events(painted)
        self._apply_overlay_visibility()

    def revert_event_line(self, event_id: str) -> None:
        """Snap a dragged line back after a rejected move."""
        for line in self._event_lines:
            if getattr(line, "_bp_event_id", "") == event_id:
                try:
                    line.blockSignals(True)
                    line.setPos(getattr(line, "_bp_original_kp", line.value()))
                finally:
                    line.blockSignals(False)
                return

    def clear(self) -> None:
        self.guides.set_runs({})
        self.set_slope_limits({})
        self._hover_timer.stop()
        self._hover_kp = None
        self.set_route_extent()
        self.set_scope(0.0, 0.0)
        self.set_profile([])
        self.set_overlays(generation.ResolutionContext())
        self.set_hazards([])
        self.set_cable_type_ranges([])
        self.set_rpl_lane_events([])
        self.set_events([], "")
        self.set_sections([])
        self.set_slope_series([], [], [])
        self._vline.setVisible(False)
        self._slope_vline.setVisible(False)
        self._readout.setVisible(False)
        self.clear_measurements()
        self._profile_signature = ()

    # -- interaction --------------------------------------------------------
    def _on_line_moved(self, line) -> None:
        event_id = getattr(line, "_bp_event_id", "")
        if event_id:
            self.eventMoveRequested.emit(event_id, float(line.value()))

    def _kp_at_scene_pos(self, pos, plot=None) -> Optional[float]:
        plot = plot or self.plot
        if not plot.sceneBoundingRect().contains(pos):
            return None
        view = plot.getViewBox().mapSceneToView(pos)
        return float(view.x())

    def _slope_at(self, kp):
        # Read the same supported series as the pane/rules; never recalculate
        # a different window from the hover position.
        return self._slope_series_value_at('long', kp)

    def focus_kp(self, kp: float) -> None:
        """Show the profile crosshair/readout at a table-selected KP."""
        self._hover_timer.stop()
        self._hover_kp = None
        lo, hi = self._route_extent or self._scope
        value = float(kp)
        if hi > lo:
            value = min(max(value, lo), hi)
        self._show_kp_readout(value)

    def focus_range(self, start_kp: float, end_kp: float) -> None:
        """Zoom the shared KP axis to a selected section and show its centre."""
        lo, hi = sorted((float(start_kp), float(end_kp)))
        if hi > lo:
            self._active_plot.setXRange(lo, hi, padding=0.08)
            self.focus_kp((lo + hi) / 2.0)

    def reset_scope_view(self) -> None:
        lo, hi = self._scope
        if hi - lo <= 1e-9:
            self._active_plot.setXRange(lo, lo + 1.0, padding=0.02)
        elif hi > lo:
            if self._active_plot is self.plot and self.true_scale():
                self._fit_true_scale()
            else:
                self._active_plot.setXRange(lo, hi, padding=0.02)

    def _show_kp_readout(self, kp: float) -> None:
        depth = interpolate_covered(self._series_xs, self._series_ys, kp)
        self._vline.setPos(kp)
        self._vline.setVisible(True)
        self._slope_vline.setPos(kp)
        self._slope_vline.setVisible(True)
        for bar in (self._cable_type_bar, self._surface_class_bar):
            if bar is not None and not bar.isHidden():
                bar.cursor.setValue(kp)
                bar.cursor.show()
        lines = [f"KP {schema.format_kp(kp)}"]
        if depth is not None:
            lines.append(f"Depth {depth:.1f} m")
            slope = self._slope_at(kp)
            if slope is not None:
                lines.append(f"Slope {slope:+.1f}°")
            # Cross/absolute at the cursor when the slope panel shows them.
            if self._slope_pane.isVisibleTo(self):
                for key, fmt in (("cross", "Cross tilt {:+.1f}°"),
                                 ("cross_max", "Max local cross {:.1f}°"),
                                 ("abs", "Abs {:.1f}°")):
                    toggle = self._series_toggles.get(key)
                    if toggle is None or not toggle.isChecked():
                        continue
                    value = self._slope_series_value_at(key, kp)
                    if value is not None:
                        lines.append(fmt.format(value))
        else:
            depth = sum(self.plot.viewRange()[1]) / 2.0
        lines.extend(self.guides.readout(kp))
        lines.extend(self.overlay_labels_at(kp)[:4])
        self._readout.setText("\n".join(lines))
        self._readout.setPos(kp, depth)
        self._readout.setVisible(True)

    def _emit_hover(self) -> None:
        if self._hover_kp is not None:
            self.kpHovered.emit(self._hover_kp)

    def _handle_mouse_moved(self, pos, plot) -> None:
        kp = self._kp_at_scene_pos(pos, plot)
        if kp is None:
            self._vline.setVisible(False)
            self._slope_vline.setVisible(False)
            for bar in (self._cable_type_bar, self._surface_class_bar):
                if bar is not None:
                    bar.cursor.hide()
            self._readout.setVisible(False)
            return
        self._hover_at_kp(kp)
        if self.measuring():
            self._measure_move(pos, plot)

    def _hover_at_kp(self, kp):
        self._show_kp_readout(kp)
        # Throttled: the map marker + tool footprint follow the latest KP at
        # ~30 ms cadence instead of once per mouse-move event.
        self._hover_kp = kp
        if not self._hover_timer.isActive():
            self._hover_timer.start()

    def _handle_mouse_clicked(self, event, plot) -> None:
        try:
            if event.button() != _MOUSE_LEFT:
                return  # leave right-click to the pyqtgraph context menu
        except (AttributeError, TypeError):
            pass
        kp = self._kp_at_scene_pos(event.scenePos(), plot)
        if kp is None:
            return
        try:
            double = bool(event.double())
        except (AttributeError, TypeError):
            double = False
        if self.measuring():
            # Measuring owns left clicks on the depth plot: no map sync,
            # no event placement. Drags never reach here (pyqtgraph
            # emits clicks separately), so pan/zoom keep working.
            if plot is self.plot and not double:
                depth = float(plot.getViewBox().mapSceneToView(
                    event.scenePos()).y())
                if self._measure_click(kp, depth):
                    try:
                        event.accept()
                    except (AttributeError, TypeError):
                        pass
            return
        if double:
            self.kpDoubleClicked.emit(kp)
        else:
            self.kpClicked.emit(kp)
