# -*- coding: utf-8 -*-
"""Ground-model plot: depth below seabed (down) vs KP (vendored pyqtgraph).

The KP axis is linked to the dock's persistent bathymetry profile through
``BurialProfileWidget.link_kp_plot`` — same fixed left-axis width, same
zoom/pan — so the soil units line up under the depth profile exactly like
the slope and DCC panels. Units paint from a single ``GraphicsObject``
(the ``RangeBandItem`` lesson: one item per unit does not scale to an
imported model with thousands of rows).

Signals:
    kpHovered(float)        crosshair moved to this KP
    kpClicked(float)        left click at this KP
    unitClicked(str)        left click landed inside this unit (unit_id)
    profileClicked(str)     left click on a numeric investigation (source id)
    cptClicked(str)         left click on a CPT trace (cpt_id)
"""

from __future__ import annotations

import bisect
import math
from typing import Dict, List, Optional, Tuple

import pyqtgraph as pg

from qgis.PyQt.QtCore import QPointF, QRectF, Qt, pyqtSignal
from qgis.PyQt.QtGui import QColor, QPolygonF
from qgis.PyQt.QtWidgets import QLabel, QVBoxLayout, QWidget

from . import ground_model, horizons, schema
from .annotation_overlay import AnnotationOverlay
from .profile_guides_ui import DepthGuides

_PEN_STYLE = getattr(Qt, "PenStyle", Qt)
_MOUSE_LEFT = getattr(Qt, "MouseButton", Qt).LeftButton

# How far an open-based unit is drawn below the deepest closed base.
_OPEN_EXTRA_M = 1.5
_MIN_DEPTH_SPAN_M = 3.0


class UnitPolygonItem(pg.GraphicsObject):
    """All ground-model units painted from one item, clipped to the view."""

    def __init__(self):
        super().__init__()
        self._units: List[Tuple] = []   # (lo, hi, top0, top1, base0, base1, brush, unit_id)
        self._starts: List[float] = []
        self._max_len = 0.0
        self._xmin = 0.0
        self._xmax = 0.0
        self._ymax = 0.0
        self._selected = ""
        self._edge_pen = pg.mkPen(QColor(60, 60, 60, 140), width=0.8)
        self._select_pen = pg.mkPen(QColor(20, 20, 20), width=2.2)

    def set_units(self, units: List[Dict], colors: Dict[str, str]) -> None:
        cleaned = []
        ymax = 0.0
        for unit in units:
            try:
                lo = float(unit.get("start_kp"))
                hi = float(unit.get("end_kp"))
            except (TypeError, ValueError):
                continue
            if not (math.isfinite(lo) and math.isfinite(hi)) or hi <= lo:
                continue
            top0 = float(unit.get("top_m") or 0.0)
            top1 = unit.get("top_end_m")
            top1 = top0 if top1 is None else float(top1)
            base0 = unit.get("base_m")
            base1 = unit.get("base_end_m")
            base0 = None if base0 is None else float(base0)
            base1 = base0 if base1 is None else float(base1)
            for value in (top0, top1, base0, base1):
                if value is not None and math.isfinite(value):
                    ymax = max(ymax, value)
            code = str(unit.get("soil_class") or "")
            color = QColor(colors.get(code.casefold(), "#c8c8c8"))
            color.setAlpha(190)
            cleaned.append((lo, hi, top0, top1, base0, base1,
                            pg.mkBrush(color), str(unit.get("unit_id") or "")))
        cleaned.sort(key=lambda u: (u[0], u[2]))
        self._units = cleaned
        self._starts = [u[0] for u in cleaned]
        self._max_len = max((u[1] - u[0] for u in cleaned), default=0.0)
        self._xmin = cleaned[0][0] if cleaned else 0.0
        self._xmax = max((u[1] for u in cleaned), default=0.0)
        self._ymax = ymax
        self.prepareGeometryChange()
        self.update()

    def set_selected(self, unit_id: str) -> None:
        self._selected = str(unit_id or "")
        self.update()

    @property
    def depth_extent(self) -> float:
        return self._ymax

    def _visible(self, lo: float, hi: float):
        import bisect

        first = bisect.bisect_left(self._starts, lo - self._max_len)
        for index in range(first, len(self._units)):
            entry = self._units[index]
            if entry[0] > hi:
                break
            if entry[1] >= lo:
                yield entry

    def boundingRect(self):
        if not self._units:
            return QRectF()
        view = self.viewRect()
        if view is None:
            return QRectF(self._xmin, 0.0, self._xmax - self._xmin,
                          max(self._ymax + _OPEN_EXTRA_M, _MIN_DEPTH_SPAN_M))
        rect = QRectF(view)
        rect.setLeft(min(rect.left(), self._xmin))
        rect.setRight(max(rect.right(), self._xmax))
        return rect

    def dataBounds(self, axis, frac=1.0, orthoRange=None):
        if not self._units:
            return None
        if axis == 0:
            return (self._xmin, self._xmax)
        return (0.0, max(self._ymax + _OPEN_EXTRA_M, _MIN_DEPTH_SPAN_M))

    def viewRangeChanged(self) -> None:
        self.prepareGeometryChange()
        self.update()

    def _open_bottom(self, view) -> float:
        # Open units run to whichever is deeper: the view bottom or the
        # deepest closed base plus a margin.
        bottom = max(view.top(), view.bottom())
        return max(bottom, self._ymax + _OPEN_EXTRA_M)

    def paint(self, painter, *_args) -> None:
        if not self._units:
            return
        view = self.viewRect()
        if view is None:
            return
        open_bottom = self._open_bottom(view)
        painter.setPen(self._edge_pen)
        selected_poly = None
        for lo, hi, top0, top1, base0, base1, brush, unit_id in \
                self._visible(view.left(), view.right()):
            b0 = open_bottom if base0 is None else base0
            b1 = open_bottom if base1 is None else base1
            poly = QPolygonF([QPointF(lo, top0), QPointF(hi, top1),
                              QPointF(hi, b1), QPointF(lo, b0)])
            painter.setBrush(brush)
            painter.drawPolygon(poly)
            if unit_id and unit_id == self._selected:
                selected_poly = poly
        if selected_poly is not None:
            painter.setPen(self._select_pen)
            painter.setBrush(pg.mkBrush(None))
            painter.drawPolygon(selected_poly)


class GroundModelPlot(QWidget):
    kpHovered = pyqtSignal(float)
    kpClicked = pyqtSignal(float)
    unitClicked = pyqtSignal(str)
    profileClicked = pyqtSignal(str)
    cptClicked = pyqtSignal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._numeric_index = None
        self._numeric_depth = None
        self._numeric_classes = None
        self._units: List[Dict] = []
        self._classes_by_code: Dict[str, Dict] = {}
        self._scope = (0.0, 0.0)
        self._target_m: Optional[float] = None
        self._horizons = []
        self._horizon_items = []
        self._horizon_pool = []
        self._horizon_index = []
        self._horizon_starts = []
        self._horizon_ends = []
        self._horizon_extent = (0.0, 0.0)

        from ..kp_axis_item import KPAxisItem
        kp_axis = KPAxisItem()
        kp_axis.set_linear()
        self.plot = pg.PlotWidget(axisItems={"bottom": kp_axis})
        self.plot.setBackground("w")
        self.plot.setMenuEnabled(True)
        self.plot.setLabel("bottom", "KP", units="km")
        self.plot.setLabel("left", "Below seabed", units="m")
        self.plot.setMouseEnabled(x=True, y=True)
        self.plot.setMinimumHeight(120)
        item = self.plot.getPlotItem()
        item.showGrid(x=True, y=True, alpha=0.25)
        item.vb.invertY(True)
        item.vb.enableAutoRange(y=True)
        item.vb.setAutoVisible(y=True)
        for name in ("bottom", "left"):
            try:
                item.getAxis(name).enableAutoSIPrefix(False)
            except Exception:
                pass

        self._unit_item = UnitPolygonItem()
        self._unit_item.setZValue(5)
        item.addItem(self._unit_item)

        from .numeric_profile_plot import NumericProfileItem
        self._numeric_item = NumericProfileItem()
        self._numeric_item.setZValue(5)
        self._numeric_item.setVisible(False)
        item.addItem(self._numeric_item)

        from .cpt_plot import CptTraceItem
        self._cpt_item = CptTraceItem()
        self._cpt_item.setZValue(12)
        self._cpt_item.setVisible(False)
        item.addItem(self._cpt_item, ignoreBounds=True)
        self._report_markers = pg.ScatterPlotItem(symbol="d", size=12, brush="#7a1f5c", pen="w",
                                                   tip=lambda x, y, data: data["name"])
        self._report_markers.setZValue(16)
        item.addItem(self._report_markers, ignoreBounds=True)
        self._cpt_legend = ""
        self._cpt_channel = ""

        self._seabed_line = pg.InfiniteLine(
            angle=0, pos=0.0, movable=False,
            pen=pg.mkPen((90, 90, 90), width=1.4))
        item.addItem(self._seabed_line, ignoreBounds=True)
        # Target burial depth: a stepped line so KP-range targets (deeper
        # through a shipping lane, …) read directly against the units.
        self._target_line = item.plot(
            [], [], pen=pg.mkPen("#1b7f3b", width=1.6,
                                 style=_PEN_STYLE.DashLine),
            connect="finite")
        self._target_line.setZValue(15)
        self._target_label = pg.TextItem(color="#1b7f3b", anchor=(0, 1))
        self._target_label.setZValue(16)
        self._target_label.setVisible(False)
        item.addItem(self._target_label, ignoreBounds=True)
        self._target_runs: List = []
        self.guides = DepthGuides(item)
        item.vb.sigXRangeChanged.connect(self._position_target_label)

        self._vline = pg.InfiniteLine(
            angle=90, movable=False,
            pen=pg.mkPen((120, 120, 120), width=1, style=_PEN_STYLE.DashLine))
        self._vline.setZValue(20)
        self._vline.setVisible(False)
        item.addItem(self._vline, ignoreBounds=True)
        self._readout = pg.TextItem(anchor=(0, 1), color=(30, 30, 30),
                                    fill=pg.mkBrush(255, 255, 255, 215))
        self._readout.setZValue(30)
        self._readout.setVisible(False)
        item.addItem(self._readout, ignoreBounds=True)

        self.legend = QLabel("")
        self.legend.setWordWrap(True)
        self.legend.setTextFormat(getattr(Qt, "TextFormat", Qt).RichText)
        self.legend.setContentsMargins(8, 2, 8, 0)
        self.cpt_legend = QLabel("")
        self.cpt_legend.setWordWrap(True)
        self.cpt_legend.setTextFormat(getattr(Qt, "TextFormat", Qt).RichText)
        self.cpt_legend.setContentsMargins(8, 0, 8, 0)
        self.cpt_legend.setVisible(False)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self.legend)
        layout.addWidget(self.cpt_legend)
        self.horizon_legend = QLabel()
        self.horizon_legend.setWordWrap(True)
        self.horizon_legend.setContentsMargins(8, 0, 8, 0)
        self.horizon_legend.hide()
        self.annotation_notice = QLabel()
        self.annotation_notice.setWordWrap(True)
        self.annotation_notice.hide()
        self.annotations = AnnotationOverlay(self.plot)
        self.annotations.noticeChanged.connect(self._set_annotation_notice)
        layout.addWidget(self.annotation_notice)
        layout.addWidget(self.horizon_legend)
        layout.addWidget(self.guides.legend)
        layout.addWidget(self.plot, 1)

        self.plot.scene().sigMouseMoved.connect(self._mouse_moved)
        self.plot.scene().sigMouseClicked.connect(self._mouse_clicked)

    # -- data ----------------------------------------------------------------
    def set_units(self, units: List[Dict], classes: List[Dict]) -> None:
        self._units = [ground_model.normalise_unit(u) for u in units or []]
        self._classes_by_code = ground_model.class_lookup(classes)
        codes = []
        for unit in self._units:
            code = unit.get("soil_class") or ""
            if code and code.casefold() not in [c.casefold() for c in codes]:
                codes.append(code)
        colors = {code.casefold(): ground_model.color_for(code, self._classes_by_code)
                  for code in codes}
        self._unit_item.set_units(self._units, colors)
        self._update_legend(codes, colors)
        self._fit_depth()

    def _set_annotation_notice(self, text):
        self.annotation_notice.setText(text)
        self.annotation_notice.setVisible(bool(text))

    def set_annotations(self, groups) -> None:
        self.annotations.set_groups(groups)
        self._fit_depth()

    def set_horizons(self, rows) -> None:
        """Independent overlays; one plot item per horizon, NaNs between parts."""
        # Plot only working geometry, never duplicate the original DXF payload.
        visible = [{k: row.get(k) for k in ("name", "colour", "segments")}
                   for row in rows if row.get("visible", True)]
        if visible == self._horizons:
            return
        self._horizons = visible
        # Reuse graphics objects: detaching PlotDataItem from a scene raises
        # QVariant conversion errors on some QGIS 3 / PyQt5 builds.
        for item in self._horizon_pool:
            item.setData([], [])
            item.hide()
        self._horizon_items = []
        self._horizon_index = []
        self._horizon_starts = []
        self._horizon_ends = []
        low, high = 0.0, 0.0
        labels = []
        for index, row in enumerate(visible):
            colour = QColor(row.get("colour") or "#9c27b0")
            if not colour.isValid():
                colour = QColor("#9c27b0")
            xs, ys = horizons.plot_arrays(row["segments"])
            if index == len(self._horizon_pool):
                item = self.plot.plot([], [], connect="finite")
                item.setZValue(10)
                self._horizon_pool.append(item)
            item = self._horizon_pool[index]
            item.setPen(pg.mkPen(colour, width=1 if len(xs) > 10000 else 2))
            item.setData(xs, ys, connect="finite", antialias=False)
            item.show()
            self._horizon_items.append(item)
            for segment in row["segments"]:
                low = min(low, min(p[1] for p in segment))
                high = max(high, max(p[1] for p in segment))
                self._horizon_index.append((row["name"], segment, [p[0] for p in segment]))
            labels.append(f"<span style='color:{colour.name()}'>&#9473;</span> {_esc(row['name'])}")
        self._horizon_index.sort(key=lambda entry: entry[2][0])
        end = float("-inf")
        for _name, _segment, xs in self._horizon_index:
            end = max(end, xs[-1])
            self._horizon_starts.append(xs[0])
            self._horizon_ends.append(end)
        self._horizon_extent = (low, high)
        self.horizon_legend.setText(" &nbsp; ".join(labels[:12])
                                   + (f" &nbsp; +{len(labels) - 12} horizons" if len(labels) > 12 else ""))
        self.horizon_legend.setVisible(bool(labels))
        self._fit_depth()

    def set_numeric(self, index=None, settings=None):
        """Show a numeric dataset (``index``) or, with None, the soil units.

        ``settings``: name, variable, units, depth_min/depth_max and the
        dataset's ``colours`` (see ``numeric_profiles.colour_settings``).
        """
        from . import numeric_profiles as numeric
        from .numeric_profile_plot import OUTSIDE_CLASSES, colour_table
        settings = settings or {}
        self._numeric_index = index
        self._numeric_item.setVisible(index is not None)
        self._unit_item.setVisible(index is None)
        self._numeric_depth = None
        self._numeric_classes = None
        if index is None:
            self.set_units(self._units, list(self._classes_by_code.values()))
            return
        colours = numeric.colour_settings(settings.get("colours"))
        limits = index.limits() if colours["auto"] else (colours["min"], colours["max"])
        bands = colours["bands"] if colours["mode"] == "bands" else 0
        classes = numeric.display_classes(colours)
        self._numeric_classes = classes
        self._numeric_item.set_profiles(index, limits, colours["ramp"], bands, classes)
        self._numeric_depth = (settings.get("depth_min", 0), settings.get("depth_max", 3))
        self._fit_depth()
        variable, units = settings.get("variable") or "value", settings.get("units") or ""
        title = f"<b>{_esc(settings.get('name') or variable)}</b> {_esc(variable)} ({_esc(units or 'unitless')})"
        notes = "Grey: missing; amber: overlapping KP ranges; blank: no KP range or no reading"
        if not index.profiles:
            self.legend.setText("<span style='color:#777'>No numeric dataset selected.</span>")
            return
        if classes:
            items = [f"<span style='color:{c['colour']}; font-size:15px'>■</span> "
                     f"{_esc(numeric.class_label(c, variable))}" for c in classes]
            items.append("<span style='color:#{:02x}{:02x}{:02x}; font-size:15px'>■</span> "
                         "outside classes".format(*OUTSIDE_CLASSES[:3]))
            self.legend.setText(f"{title} &nbsp; " + " &nbsp; ".join(items) + f" &nbsp; {notes}")
            return
        if colours["mode"] == "classes":
            notes = "No valid colour classes — Edit… → Colours. " + notes
        colors = colour_table(colours["ramp"], bands)
        swatches = "".join("<span style='background:#{:02x}{:02x}{:02x}'>&nbsp;</span>".format(*colors[i][:3])
                           for i in range(0, 256, 8))
        self.legend.setText(f"{title} &nbsp; {limits[0]:g} {swatches} {limits[1]:g} &nbsp; {notes}")

    def set_cpts(self, entries=None, full_scale: float = 1.0, channel: str = "qc",
                 strip: bool = True) -> None:
        """CPT traces over the units or numeric dataset (None/[] hides them).

        ``entries`` come from ``cpt_plot.build_entries``; ``full_scale`` is
        the ``channel`` value drawn at the full trace width.
        """
        from ..geotech import cpt as cpt_mod
        entries = list(entries or [])
        self._cpt_channel = channel
        self._cpt_item.set_entries(entries, full_scale, strip=strip)
        self._cpt_item.setVisible(bool(entries))
        if entries:
            unit = cpt_mod.channel_unit(channel)
            label = cpt_mod.channel_label(channel, with_unit=False)
            text = (f"<span style='color:#7a1f5c'><b>CPT traces</b></span> {_esc(label)}: "
                    f"0–{full_scale:g} {_esc(unit)} across each trace; {len(entries)} CPT(s)")
            if strip and any(e.get("zones") for e in entries):
                from ..geotech.cpt import SBT_ZONES
                swatches = " ".join(f"<span style='color:{colour}; font-size:14px'>■</span>{zone}"
                                    for zone, (_l, colour) in SBT_ZONES.items())
                text += f" &nbsp; SBTn strip: {swatches}"
            self.cpt_legend.setText(text)
        self.cpt_legend.setVisible(bool(entries))
        self._fit_depth()

    def set_report_markers(self, rows):
        self._report_markers.setData([r["kp"] for r in rows], [0.0] * len(rows), data=rows)

    def set_selected_cpt(self, cpt_id: str) -> None:
        self._cpt_item.set_selected(cpt_id)

    def cpt_at(self, kp: float, depth: Optional[float] = None):
        """The CPT entry whose trace is under ``kp`` (and ``depth``), or None."""
        return self._cpt_item.hit(kp, depth) if self._cpt_item.isVisible() else None

    def set_scope(self, start_kp: float, end_kp: float) -> None:
        lo, hi = sorted((float(start_kp), float(end_kp)))
        self._scope = (lo, hi)

    def set_target_depth(self, depth_m: Optional[float]) -> None:
        """A single target over the whole scope (see set_target_runs)."""
        try:
            value = None if depth_m is None else float(depth_m)
        except (TypeError, ValueError):
            value = None
        lo, hi = self._scope
        if hi <= lo:
            lo, hi = 0.0, 1.0
        self.set_target_runs([(lo, hi, value)])

    def set_target_runs(self, runs) -> None:
        """``(start_kp, end_kp, depth|None)`` runs → one stepped line."""
        xs: List[float] = []
        ys: List[float] = []
        cleaned = []
        nan = float("nan")
        for start, end, depth in runs or []:
            try:
                value = None if depth is None else float(depth)
            except (TypeError, ValueError):
                value = None
            if value is None or value <= 0:
                if xs:
                    xs.append(float(start))
                    ys.append(nan)  # break the line where there is no target
                continue
            cleaned.append((float(start), float(end), value))
            xs.extend([float(start), float(end)])
            ys.extend([value, value])
        self._target_runs = cleaned
        self._target_m = max((d for _s, _e, d in cleaned), default=None)
        self._target_line.setData(xs, ys, connect="finite")
        if cleaned:
            depths = sorted({d for _s, _e, d in cleaned})
            text = ("Target burial " + (f"{depths[0]:.2f} m" if len(depths) == 1
                    else f"{depths[0]:g}–{depths[-1]:g} m"))
            self._target_label.setText(text)
        self._position_target_label()
        self._fit_depth()

    def _position_target_label(self, *_args) -> None:
        lo, hi = self.plot.viewRange()[0]
        for start, end, depth in self._target_runs:
            if end > lo and start < hi:
                kp = max(lo, start)
                self._target_label.setAnchor((int(kp > (lo + hi) / 2), 1))
                self._target_label.setPos(kp, depth)
                self._target_label.show()
                return
        self._target_label.hide()

    def target_at(self, kp: float) -> Optional[float]:
        for start, end, depth in self._target_runs:
            if start - 1e-9 <= kp <= end + 1e-9:
                return depth
        return None

    def set_selected(self, unit_id: str) -> None:
        self._unit_item.set_selected(unit_id)

    def clear(self) -> None:
        self.guides.set_runs({})
        self.set_scope(0, 0)
        self.set_target_runs([])
        self.set_numeric(None)
        self.set_cpts([])
        self.set_report_markers([])
        self.set_annotations([])
        self.set_horizons([])
        self.set_units([], [])
        self._vline.setVisible(False)
        self._readout.setVisible(False)

    def _fit_depth(self) -> None:
        annotation_lo, annotation_hi = self.annotations.extent
        if self._numeric_depth is not None:
            lo, hi = self._numeric_depth
            if self._horizons:
                lo, hi = min(lo, self._horizon_extent[0]), max(hi, self._horizon_extent[1])
            self.plot.getPlotItem().vb.setYRange(lo, hi, padding=0)
            return
        cpt_depth = self._cpt_item.depth_extent if self._cpt_item.isVisible() else 0.0
        deepest = max(self._unit_item.depth_extent, self._target_m or 0.0, self.guides.maximum, cpt_depth,
                      self._horizon_extent[1], annotation_hi)
        span = max(deepest + _OPEN_EXTRA_M, _MIN_DEPTH_SPAN_M)
        self.plot.getPlotItem().vb.setYRange(min(self._horizon_extent[0], annotation_lo), span, padding=0.04)

    def _update_legend(self, codes: List[str], colors: Dict[str, str]) -> None:
        if not codes:
            self.legend.setText("<span style='color:#777'>No ground-model "
                                "units for this plan.</span>")
            return
        parts = []
        for code in codes:
            color = colors.get(code.casefold(), "#c8c8c8")
            label = ground_model.label_for(code, self._classes_by_code)
            text = code if label.casefold() == code.casefold() else f"{code} — {label}"
            parts.append(f"<span style='color:{color}; font-size:15px'>■</span> "
                         f"<b>{_esc(text)}</b>")
        self.legend.setText("&nbsp;&nbsp;".join(parts))

    # -- interaction ---------------------------------------------------------
    def _view_pos(self, scene_pos):
        if not self.plot.sceneBoundingRect().contains(scene_pos):
            return None
        view = self.plot.getViewBox().mapSceneToView(scene_pos)
        return float(view.x()), float(view.y())

    def unit_at(self, kp: float, depth_m: float) -> Optional[Dict]:
        return ground_model.unit_at(self._units, kp, depth_m)

    def _cpt_lines(self, kp: float, depth: float) -> List[str]:
        entry = self.cpt_at(kp, depth)
        if entry is None:
            return []
        from ..geotech import cpt as cpt_mod
        head = f"CPT {entry['name']} — KP {schema.format_kp(entry['kp'])}"
        if entry.get("side"):
            head += f" ({entry['side']})"
        lines = [head]
        index = self._cpt_item.reading_at(entry, depth)
        if index is None:
            lines.append("below the deepest reading")
            return lines
        reading_depth = entry["depths"][index]
        zones = entry.get("zones") or []
        zone = zones[index] if index < len(zones) else None
        parts = []
        for key in (self._cpt_channel, "qc", "fs", "su", "ic"):
            series = entry["channels"].get(key)
            if not series or key in [p[0] for p in parts]:
                continue
            value = series[index]
            if value is not None:
                parts.append((key, f"{cpt_mod.channel_symbol(key)} {value:.3g} {cpt_mod.channel_unit(key)}".strip()))
        lines.append(f"{reading_depth:.2f} m: " + (", ".join(p[1] for p in parts) or "no reading"))
        if zone in cpt_mod.SBT_ZONES:
            lines.append(f"SBTn {zone}: {cpt_mod.SBT_ZONES[zone][0]}")
        return lines

    def _readout_text(self, kp: float, depth: float) -> str:
        text = self._ground_readout(kp, depth)
        cpt_lines = self._cpt_lines(kp, depth)
        tolerance = abs(self.plot.viewRange()[1][1] - self.plot.viewRange()[1][0]) * 0.025
        i = bisect.bisect_right(self._horizon_starts, kp) - 1
        while i >= 0 and self._horizon_ends[i] >= kp:
            name, segment, xs = self._horizon_index[i]
            i -= 1
            if xs[0] <= kp <= xs[-1]:
                value = horizons.interpolate(segment, xs, kp)
                if abs(value - depth) <= tolerance:
                    cpt_lines.append(f"{name}: {value:.3f} m below seabed")
        return "\n".join([text] + cpt_lines) if cpt_lines else text

    def _ground_readout(self, kp: float, depth: float) -> str:
        lines = [f"KP {schema.format_kp(kp)}   {max(0.0, depth):.2f} m bsb"]
        if self._numeric_index is not None:
            hits = self._numeric_index.at(kp, depth)
            if not hits:
                lines.append("No KP range here")
            if len(hits) > 1:
                lines.append("Overlapping KP ranges — no value chosen")
            for assignment, sample in hits:
                source = assignment["source_id"]
                profile = self._numeric_index.profiles.get(source)
                lines.append(f"{source}: KP range {assignment['start_kp']:.3f}–{assignment['end_kp']:.3f}")
                if profile is None:
                    lines.append("No measurements with this ID")
                elif sample is None:
                    lines.append("No reading at this depth")
                else:
                    value = "missing" if sample["value"] is None else f"{sample['value']:g}"
                    category = ""
                    if self._numeric_classes and sample["value"] is not None:
                        from .numeric_profiles import class_label, class_of
                        hit_class = class_of(sample["value"], self._numeric_classes)
                        category = f" [{class_label(hit_class, profile['variable']) if hit_class else 'outside classes'}]"
                    lines.append(f"{profile['variable']}: {value} {profile['units']}{category}; "
                                 f"sample depth {sample['depth']:g} m")
                    lines.append(f"Drawn {sample['top']:g}–{sample['base']:g} m")
                if assignment.get("flags"):
                    lines.append("KP translation: " + assignment["flags"])
            return "\n".join(lines)
        hit = self.unit_at(kp, depth) if depth >= 0 else None
        if hit is not None:
            code = hit.get("soil_class") or "(unclassified)"
            label = ground_model.label_for(code, self._classes_by_code)
            head = code if label.casefold() == code.casefold() else f"{code} — {label}"
            top, base = ground_model.unit_depths_at(hit, kp)
            span = f"{top:.2f}–{base:.2f} m" if base is not None else f"from {top:.2f} m (open)"
            lines.append(f"{head}  [{span}]")
            for key in ("description", "strength"):
                if hit.get(key):
                    lines.append(str(hit[key])[:80])
            if hit.get("rereference_flags"):
                lines.append(f"KP re-reference: {hit['rereference_flags']}")
        column = ground_model.units_at_kp(self._units, kp)
        if column and hit is None:
            lines.append("no unit at this depth")
        return "\n".join(lines)

    def show_kp(self, kp: float, depth: Optional[float] = None) -> None:
        self._vline.setPos(kp)
        self._vline.setVisible(True)
        probe = 0.0 if depth is None else depth
        self._readout.setText("\n".join([self._readout_text(kp, probe), *self.guides.readout(kp)]))
        self._readout.setPos(kp, probe)
        self._readout.setVisible(True)

    def _mouse_moved(self, pos) -> None:
        hit = self._view_pos(pos)
        if hit is None:
            self._vline.setVisible(False)
            self._readout.setVisible(False)
            return
        kp, depth = hit
        self.show_kp(kp, depth)
        self.kpHovered.emit(kp)

    def _mouse_clicked(self, event) -> None:
        try:
            if event.button() != _MOUSE_LEFT:
                return
        except (AttributeError, TypeError):
            pass
        hit = self._view_pos(event.scenePos())
        if hit is None:
            return
        kp, depth = hit
        markers = self._report_markers.pointsAt(QPointF(kp, depth))
        if len(markers):
            report = markers[0].data()
            self.cptClicked.emit(report["cpt_id"])
            self.kpClicked.emit(report["kp"])
            return
        cpt = self.cpt_at(kp, depth)
        if cpt is not None:
            self.cptClicked.emit(str(cpt["cpt_id"]))
            self.kpClicked.emit(float(cpt["kp"]))
            return
        if self._numeric_index is not None:
            sources = list(dict.fromkeys(a["source_id"] for a, _s in self._numeric_index.at(kp, depth)))
            for source in sources:
                self.profileClicked.emit(source)
            self.kpClicked.emit(kp)
            return
        unit = self.unit_at(kp, depth)
        if unit is not None and unit.get("unit_id"):
            self.unitClicked.emit(str(unit["unit_id"]))
        self.kpClicked.emit(kp)


def _esc(text: str) -> str:
    return (str(text).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;"))
