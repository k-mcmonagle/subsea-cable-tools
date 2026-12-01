"""Profile overlay settings and plot items shared by the two depth panels."""
from bisect import bisect_right
from html import escape

import pyqtgraph as pg

from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox, QFormLayout,
    QGridLayout, QGroupBox, QLabel, QMessageBox, QVBoxLayout,
)
from ..qgis_compat import BUTTON_BOX_CANCEL, BUTTON_BOX_OK
from ..slope_utils import contiguous_runs
from .profile_guides import BAS_DEPTHS, DEPTH_COLORS, DEPTH_LABELS, SLOPE_FIELDS, plot_band


class ProfileGuidesDialog(QDialog):
    def __init__(self, settings, columns, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Profile guides")
        layout = QVBoxLayout(self)
        depths = QGroupBox("Depth guides")
        grid = QGridLayout(depths)
        for col, title in enumerate(("Quantity (m)", "Value or minimum", "Maximum (optional)", "Ground", "Long profile")):
            grid.addWidget(QLabel(title), 0, col)
        self.depth_controls = {}
        for i, (key, title) in enumerate(DEPTH_LABELS.items(), 1):
            mapping = settings.get(key) or {}
            label = QLabel(title)
            label.setStyleSheet(f"color: {DEPTH_COLORS[key]}")
            grid.addWidget(label, i, 0)
            controls = {}
            if key != "target":
                for j, field in enumerate(("value", "maximum"), 1):
                    combo = QComboBox()
                    combo.addItem("Choose column" if field == "value" else "Single column", "")
                    for column in columns:
                        combo.addItem(column["label"], column["key"])
                    selected = mapping.get(field) or ""
                    if combo.findData(selected) < 0:
                        combo.addItem(f"Missing column ({selected})", selected)
                    combo.setCurrentIndex(combo.findData(selected))
                    controls[field] = combo
                    grid.addWidget(combo, i, j)
            for j, field in enumerate(("ground", "long"), 3):
                flag = QCheckBox()
                flag.setAccessibleName(f"{title} on {field} profile")
                flag.setChecked(bool(mapping.get(field, key == "target" and field == "ground")))
                controls[field] = flag
                grid.addWidget(flag, i, j)
            self.depth_controls[key] = controls
        guide = QLabel(
            "Use metres, e.g. 1.2, 1–2, <0.5 or ≥2. Ranges are shaded. A triangle points toward the "
            "permitted depths for a one-sided limit. Hover at a KP to read the value.\n\n"
            "Burial or lowering is relative to the study’s stated seabed reference. Cover is the thickness "
            "of material above the cable. The long profile adds each selected depth to sampled water depth. "
            "Show cover there only when the sampled seabed represents the assumed top of cover.")
        guide.setWordWrap(True)
        grid.addWidget(guide, len(DEPTH_LABELS) + 1, 0, 1, 5)
        layout.addWidget(depths)
        surface = QGroupBox("Seabed surface strip")
        form = QFormLayout(surface)
        self.surface = QComboBox()
        self.surface.addItem("Off", "")
        for column in columns:
            self.surface.addItem(column["label"], column["key"])
        selected = settings.get("surface_class") or ""
        if self.surface.findData(selected) < 0:
            self.surface.addItem(f"Missing column ({selected})", selected)
        self.surface.setCurrentIndex(self.surface.findData(selected))
        form.addRow("BAS class column", self.surface)
        note = QLabel("Use the classification field from BAS → Generate from polygons… or an imported BAS. "
                      "The strip shows the mapped surface by KP.")
        note.setWordWrap(True)
        form.addRow(note)
        layout.addWidget(surface)
        slopes = QGroupBox("Slope limits")
        form = QFormLayout(slopes)
        self.mode = QComboBox()
        for name, key in (("Off", "off"), ("Manual limits across the plan scope", "manual"),
                          ("Use each burial section’s tool configuration", "tool")):
            self.mode.addItem(name, key)
        self.mode.setCurrentIndex(max(0, self.mode.findData(settings.get("slope_mode"))))
        form.addRow("Source", self.mode)
        self.limits = {}
        for key, title in (("up", "Uphill pitch"), ("down", "Downhill pitch"), ("cross", "Cross tilt (±)")):
            field = SLOPE_FIELDS[key]
            spin = QDoubleSpinBox()
            spin.setRange(-0.01, 90)
            spin.setDecimals(2)
            spin.setSingleStep(0.5)
            spin.setSpecialValueText("Not set")
            spin.setSuffix(" °")
            spin.setValue(settings[field] if settings.get(field) is not None else spin.minimum())
            self.limits[field] = spin
            form.addRow(title, spin)
        self.mode.currentIndexChanged.connect(self._mode_changed)
        self._mode_changed()
        note = QLabel("Uphill and downhill follow installation direction. Tool limits come from Burial Tools. "
                      "Unspecified values and skips have no tool limit line. These lines are visual guides.")
        note.setWordWrap(True)
        form.addRow(note)
        layout.addWidget(slopes)
        buttons = QDialogButtonBox(BUTTON_BOX_OK | BUTTON_BOX_CANCEL)
        buttons.accepted.connect(self._accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _mode_changed(self):
        for spin in self.limits.values():
            spin.setEnabled(self.mode.currentData() == "manual")

    def settings(self):
        values = {"slope_mode": self.mode.currentData(), "surface_class": self.surface.currentData()}
        for field, spin in self.limits.items():
            if spin.value() >= 0:
                values[field] = spin.value()
        for key, controls in self.depth_controls.items():
            values[key] = {k: w.isChecked() if k in ("ground", "long") else w.currentData()
                           for k, w in controls.items()}
        return values

    def _accept(self):
        for key, mapping in self.settings().items():
            if key not in BAS_DEPTHS or not (mapping["ground"] or mapping["long"]):
                continue
            if not mapping["value"] or mapping["value"] == mapping["maximum"]:
                QMessageBox.warning(self, "Profile guides", f"Choose a value column for {DEPTH_LABELS[key]}. "
                                    "A separate maximum must use another column.")
                return
        self.accept()


class DepthGuides:
    """One reusable pair of curves per quantity. Missing stretches stay transparent."""
    def __init__(self, plot):
        self.plot = plot
        self.items = {}
        self.limit_items = {}
        self.legend = QLabel()
        self.legend.setContentsMargins(8, 0, 8, 0)
        self.legend.setWordWrap(True)
        self.legend.hide()
        self.maximum = 0.0
        self._profile = None
        self._coverage = None
        self._quantities = None
        self._labels = []
        self._starts = {}
        self._survey_starts = []
        self.legend.setToolTip("A triangle points toward the possible depths. An open triangle excludes the "
                               "limit itself and a filled triangle includes it.")

    def set_runs(self, quantities, profile=None, notices=()):
        # A BAS edit can change a note or the draft indicator without changing
        # any curve. Avoid rebuilding a survey with hundreds of thousands of stations.
        if not any(quantities.values()):
            profile = None
        if profile is self._profile and quantities == self._quantities:
            self._set_legend(notices)
            return
        if profile is not self._profile:
            self._coverage = ([(i, j) for i, j in contiguous_runs(profile.kps, profile.depths, group_ids=profile.source_ids or None)
                               if i < j] if profile is not None else None)
            self._survey_starts = [profile.kps[i] for i, _j in self._coverage] if self._coverage else []
        self._profile = profile
        self._quantities = quantities
        self._starts = {key: [a for a, _b, _v in runs] for key, runs in quantities.items()}
        labels = []
        self.maximum = 0.0
        for key, title in DEPTH_LABELS.items():
            runs = quantities.get(key) or []
            if not runs and key not in self.items:
                continue
            color = DEPTH_COLORS[key]
            if key not in self.items:
                pen = pg.mkPen(color, width=1.7, style=Qt.PenStyle.DashLine if key == "target" else Qt.PenStyle.SolidLine)
                lo = self.plot.plot([], [], pen=pen, connect="finite")
                hi = self.plot.plot([], [], pen=pen, connect="finite")
                lo.setZValue(15)
                hi.setZValue(15)
                shade = pg.mkColor(color)
                shade.setAlpha(48)
                fill = pg.FillBetweenItem(lo, hi, brush=pg.mkBrush(shade))
                self.plot.addItem(fill, ignoreBounds=True)
                self.items[key] = lo, hi, fill
            lo, hi, fill = self.items[key]
            closed = [(a, b, v.low, v.high) for a, b, v in runs if not v.limit]
            xs, lower, upper = plot_band(closed, profile, self._coverage)
            band = bool(xs) and any(a != b for _s, _e, a, b in closed)
            lo.setData(xs, lower, connect="finite")
            hi.setData(xs if band else [], upper if band else [], connect="finite")
            fill.setVisible(band)
            limits = self._set_limits(key, runs, profile)
            if xs or limits:
                self.maximum = max(self.maximum, max(v.high if v.high is not None else v.low for _a, _b, v in runs))
                labels.append(f"<span style='color:{color}'>━ {title}{' · ' if limits else ''}{' / '.join(limits)}</span>")
        self._labels = labels
        self._set_legend(notices)

    def _set_legend(self, notices):
        self.legend.setText(" &nbsp; ".join([*self._labels, *(escape(n) for n in notices)]))
        self.legend.setVisible(bool(self._labels or notices))

    def _set_limits(self, key, runs, profile):
        labels = []
        for op, glyph in (("<", "△"), ("≤", "▲"), (">", "▽"), ("≥", "▼")):
            values = [(a, b, v.high if v.low is None else v.low) for a, b, v in runs if v.limit == op]
            identity = key, op
            if not values and identity not in self.limit_items:
                continue
            if identity not in self.limit_items:
                color = DEPTH_COLORS[key]
                line = self.plot.plot([], [], pen=pg.mkPen(color, width=1.7, style=Qt.PenStyle.DotLine))
                marks = pg.ScatterPlotItem(symbol="t1" if op in ("<", "≤") else "t", size=10,
                                           pen=pg.mkPen(color), brush=pg.mkBrush("w" if op in ("<", ">") else color))
                self.plot.addItem(marks, ignoreBounds=True)
                line.setZValue(15)
                marks.setZValue(16)
                self.limit_items[identity] = line, marks
            line, marks = self.limit_items[identity]
            midpoints = []
            xs, ys, _ = plot_band([(a, b, d, d) for a, b, d in values], profile, self._coverage, midpoints)
            line.setData(xs, ys, connect="finite")
            marks.setData(x=[x for x, y in midpoints], y=[y for x, y in midpoints])
            if xs:
                labels.append(f"{glyph} {escape(op)}")
        return labels

    def readout(self, kp):
        """Guide text at the cursor, on the same surveyed intervals as the curves."""
        if self._profile is not None:
            i = bisect_right(self._survey_starts, kp) - 1
            if i < 0 or kp > self._profile.kps[self._coverage[i][1]]:
                return []
        result = []
        for key, starts in self._starts.items():
            i = bisect_right(starts, kp) - 1
            if i >= 0:
                _a, b, value = self._quantities[key][i]
                if kp <= b:
                    result.append(f"{DEPTH_LABELS[key]} {value.label()}")
        return result
