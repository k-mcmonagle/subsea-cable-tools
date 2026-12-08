"""Review, correct and save report-file and AGS matches before changing the project."""
from __future__ import annotations

import os
import re

from qgis.core import QgsCsException
from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtWidgets import (QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout,
    QHBoxLayout, QLabel, QLineEdit, QMessageBox, QPushButton, QStyledItemDelegate, QTableWidget,
    QTableWidgetItem, QVBoxLayout)

from ..geotech import positions
from ..qgis_compat import BUTTON_BOX_CANCEL, BUTTON_BOX_OK, ITEM_DATA_USER_ROLE, qt_exec
from . import cpt_reports as reports, schema
from .cpt_register import read_table_grid, wgs84_transform
from .map_layers import point_at_saved_kp


_ONLY = "Report only"
_CHOOSE = "Choose…"
_ROLES = {"name": "CPT name", "file": "Report filename", "lat": "Latitude", "lon": "Longitude",
          "x": "Easting", "y": "Northing", "kp": "Route KP"}


def _position_key(lat, lon, kp, basis):
    """Identify repeated CSV rows across numeric formats without merging different positions."""
    if lat or lon:
        try:
            return (positions.parse_coordinate(lat, "lat"), positions.parse_coordinate(lon, "lon"))
        except ValueError:
            return (lat, lon)
    if kp is not None and str(kp).strip():
        number = positions.parse_number(kp)
        return ("kp", number if number is not None else kp, basis)
    return ()


class _AgsDelegate(QStyledItemDelegate):
    def __init__(self, choices, parent):
        super().__init__(parent)
        self.choices = choices

    def createEditor(self, parent, option, index):
        combo = QComboBox(parent)
        combo.addItems(self.choices)
        return combo

    def setEditorData(self, editor, index):
        editor.setCurrentIndex(max(0, editor.findText(index.data())))

    def setModelData(self, editor, model, index):
        model.setData(index, editor.currentText())


class _Columns(QDialog):
    def __init__(self, headers, folder, parent):
        super().__init__(parent)
        self.setWindowTitle("Match CSV columns")
        form = QFormLayout(self)
        suggestions = positions.suggest_mapping(headers)
        self.fields = {}
        for role, label in _ROLES.items():
            combo = QComboBox()
            combo.addItem("(unused)", -1)
            for i, header in enumerate(headers):
                combo.addItem(f"{i + 1}. {header}", i)
            suggested = suggestions.get("id" if role == "name" else role)
            pattern = {"file": r"file|picture|image|report|attachment", "kp": r"^\s*(?:route\s+)?kp(?:\b|_)",
                       "name": r"^\s*(?:cpt|test|location)(?:[ _-]*(?:id|name|number))?\s*$"}.get(role)
            column = next((i for i, h in enumerate(headers) if suggested and h == suggested), None)
            if column is None and pattern:
                column = next((i for i, h in enumerate(headers) if re.search(pattern, h, re.I)), None)
            combo.setCurrentIndex(0 if column is None else column + 1)
            self.fields[role] = combo
            form.addRow(label, combo)
        self.crs = QLineEdit()
        self.crs.setPlaceholderText("e.g. EPSG:32630")
        form.addRow("Easting / northing CRS", self.crs)
        row = QHBoxLayout()
        self.folder = QLineEdit(folder)
        browse = QPushButton("Browse…")
        browse.clicked.connect(self._browse)
        row.addWidget(self.folder, 1)
        row.addWidget(browse)
        form.addRow("PDF / PNG folder", row)
        self.notice = QLabel("Survey coordinates take precedence over a supplied KP.")
        form.addRow(self.notice)
        buttons = QDialogButtonBox(BUTTON_BOX_OK | BUTTON_BOX_CANCEL)
        buttons.accepted.connect(self._accept)
        buttons.rejected.connect(self.reject)
        form.addRow(buttons)

    def _browse(self):
        folder = QFileDialog.getExistingDirectory(self, "Report folder", self.folder.text())
        if folder:
            self.folder.setText(folder)

    def _accept(self):
        columns = self.columns()
        if not ({"file", "name"} & columns.keys()):
            self.notice.setText("Choose a filename or CPT name column.")
        elif ("lat" in columns) != ("lon" in columns) or ("x" in columns) != ("y" in columns):
            self.notice.setText("Choose both columns of the coordinate pair.")
        elif "x" in columns and not wgs84_transform(self.crs.text().strip()):
            self.notice.setText("Enter the coordinate reference system of the eastings and northings.")
        elif not os.path.isdir(self.folder.text()):
            self.notice.setText("Choose the folder containing the reports.")
        else:
            self.accept()

    def columns(self):
        return {key: combo.currentData() for key, combo in self.fields.items() if combo.currentData() >= 0}


class ReportDialog(QDialog):
    def __init__(self, model, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Import and manage CPT reports")
        self.resize(990, 540)
        self.model = model
        self.gpkg = model.store.gpkg_path
        self.folder = os.path.dirname(os.path.abspath(self.gpkg))
        model.cpts.refresh()
        self.original = {r["report_id"]: r for r in model.cpts.reports}
        self.names = reports.AgsNames(model.cpts.active_cpts())
        self.targets = {_ONLY: ""}
        self.labels = {}
        for cpt in model.cpts.cpts:
            campaign = model.cpts.campaign(cpt["campaign_id"]) or {}
            label = f"{cpt['name']} [{campaign.get('name') or cpt['campaign_id']}]"
            if label in self.targets:
                label += f" ({cpt['cpt_id']})"
            self.targets[label] = cpt["cpt_id"]
            self.labels[cpt["cpt_id"]] = label
        for r in self.original.values():
            if r.get("ags_id") and r["ags_id"] not in self.labels:
                label = f"Missing AGS test ({r['ags_id']})"
                self.labels[r["ags_id"]] = label
                self.targets[label] = r["ags_id"]
        layout = QVBoxLayout(self)
        bar = QHBoxLayout()
        for label, action in (("Add from CSV…", self._csv), ("Add PDF / PNG…", self._files),
                              ("Choose file for row…", self._choose_file), ("Suggest AGS matches", self._suggest),
                              ("Remove selected rows", self._remove)):
            button = QPushButton(label)
            button.clicked.connect(action)
            bar.addWidget(button)
        bar.addStretch()
        layout.addLayout(bar)
        self.table = QTableWidget(0, 7)
        self.table.setHorizontalHeaderLabels(["CPT name", "Report file", "AGS test", "Latitude",
                                              "Longitude", "Route KP", "Check"])
        self.table.setItemDelegateForColumn(2, _AgsDelegate(list(self.targets), self.table))
        for col, width in enumerate((116, 220, 155, 95, 95, 86)):
            self.table.setColumnWidth(col, width)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setToolTip("Double-click a cell to edit. Report paths are relative to the Burial Planner GeoPackage.")
        layout.addWidget(self.table)
        for record in self.original.values():
            self._append(record)
        self.table.itemChanged.connect(self._edited)
        self.message = QLabel("Review the file and AGS test for each row. Use coordinates or a KP on the current "
                              "route for a report-only CPT. Removing a row only removes its link.")
        self.message.setWordWrap(True)
        layout.addWidget(self.message)
        buttons = QDialogButtonBox(BUTTON_BOX_OK | BUTTON_BOX_CANCEL)
        buttons.button(BUTTON_BOX_OK).setText("Save mappings")
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _append(self, record, problem="", ambiguous=False):
        row = self.table.rowCount()
        blocked = self.table.blockSignals(True)
        try:
            self.table.insertRow(row)
            kp = record.get("kp")
            anchor = bool(record.get("route_basis"))
            values = (record["name"], record["path"], _CHOOSE if ambiguous else
                      self.labels.get(record.get("ags_id"), _ONLY),
                      "" if anchor else record.get("lat"), "" if anchor else record.get("lon"), kp, problem)
            for col, value in enumerate(values):
                item = QTableWidgetItem("" if value is None else str(value))
                if col == 0:
                    item.setData(ITEM_DATA_USER_ROLE, record["report_id"])
                if col == 5 and anchor:
                    item.setToolTip("KP on " + record["route_label"])
                if col == 6:
                    item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                self.table.setItem(row, col, item)
            if not problem:
                self._check(row)
        finally:
            self.table.blockSignals(blocked)

    def _csv(self):
        path, _ = QFileDialog.getOpenFileName(self, "CPT report list", self.folder, "Tables (*.csv *.tsv *.txt)")
        if not path:
            return
        try:
            grid, _ = read_table_grid(path)
            if len(grid) < 2:
                raise ValueError("The file needs a header and at least one CPT row.")
            dialog = _Columns(grid[0], os.path.dirname(path), self)
            if qt_exec(dialog):
                self.add_grid(grid[1:], dialog.columns(), dialog.folder.text(), dialog.crs.text().strip())
        except (ValueError, OSError, RuntimeError) as exc:
            QMessageBox.warning(self, self.windowTitle(), str(exc))

    def add_grid(self, grid, columns, folder, crs=""):
        files = reports.ReportFolder(folder)
        transform = wgs84_transform(crs) if "x" in columns else None
        self.folder = folder
        basis = reports.route_basis(self.model) if "kp" in columns else ""
        existing = {}
        for row in range(self.table.rowCount()):
            key = (self._text(row, 0).casefold(), os.path.normcase(self._text(row, 1)))
            old = self.original.get(self.table.item(row, 0).data(ITEM_DATA_USER_ROLE), {})
            lat, lon, kp = (self._text(row, col) for col in (3, 4, 5))
            old_basis = old.get("route_basis") if positions.parse_number(kp) == old.get("kp") else ""
            existing.setdefault(key, set()).add(_position_key(lat, lon, kp, old_basis or basis))
        repeat = 0
        for cells in grid:
            data = {k: str(cells[i]).strip() for k, i in columns.items() if i < len(cells)}
            if not any(data.values()):
                continue
            filename = data.get("file") or ""
            name = data.get("name") or os.path.splitext(os.path.basename(filename.replace("\\", "/")))[0]
            stem, suffix = os.path.splitext(os.path.basename(name.replace("\\", "/")))
            if suffix.lower() in reports.EXTENSIONS:
                filename = filename or name
                name = stem
            path, issue = files.match(filename, name)
            path = reports.portable_path(path, self.gpkg)
            key = (name.casefold(), os.path.normcase(path))
            ags_id, ambiguity = self.names.match(name)
            lat, lon = data.get("lat"), data.get("lon")
            if not (lat or lon) and (data.get("x") or data.get("y")):
                try:
                    lon, lat = map(str, transform(float(data["x"]), float(data["y"])))
                except (TypeError, KeyError, ValueError, RuntimeError, QgsCsException):
                    lat, lon = "Check easting / northing", ""
            kp = None if lat or lon else data.get("kp")
            position = _position_key(lat, lon, kp, basis)
            listed = existing.setdefault(key, set())
            if position in listed:
                repeat += 1
                continue
            if listed:
                ambiguity = "Same name and file at another position — review the match"
            listed.add(position)
            self._append(dict(report_id=schema.new_id(), name=name, path=path, ags_id=ags_id,
                              lat=lat, lon=lon, kp=kp),
                         issue or ambiguity, bool(ambiguity))
        self.message.setText(f"{self.table.rowCount()} report link(s). {repeat} already listed. "
                             "Double-click a file, AGS test or position to correct the match.")

    def _files(self):
        paths, _ = QFileDialog.getOpenFileNames(self, "Choose CPT reports", self.folder, "CPT reports (*.pdf *.png)")
        if paths:
            self.add_grid([[p] for p in paths], {"file": 0}, os.path.dirname(paths[0]))

    def _choose_file(self):
        row = self.table.currentRow()
        if row >= 0:
            path, _ = QFileDialog.getOpenFileName(self, "Report for " + self._text(row, 0), self.folder,
                                                  "CPT reports (*.pdf *.png)")
            if path:
                self.table.item(row, 1).setText(reports.portable_path(path, self.gpkg))

    def _remove(self):
        for row in sorted({i.row() for i in self.table.selectedIndexes()}, reverse=True):
            self.table.removeRow(row)

    def _suggest(self):
        for row in range(self.table.rowCount()):
            target = self.table.item(row, 2)
            if target.text() in (_ONLY, _CHOOSE):
                ident, issue = self.names.match(self._text(row, 0))
                target.setText(self.labels.get(ident, _CHOOSE if issue else _ONLY))

    def _text(self, row, col):
        return self.table.item(row, col).text().strip()

    def _record(self, row):
        ident = self.table.item(row, 0).data(ITEM_DATA_USER_ROLE)
        old = self.original.get(ident, {})
        name, path, target, lat, lon, kp = [self._text(row, col) for col in range(6)]
        path = reports.absolute_path(path, self.gpkg)
        if not name:
            raise ValueError("Enter a CPT name")
        if os.path.splitext(path)[1].lower() not in reports.EXTENSIONS:
            raise ValueError("Choose a PDF or PNG")
        if not os.path.isfile(path) and path != reports.absolute_path(old.get("path"), self.gpkg):
            raise ValueError("File missing — choose a report")
        if target not in self.targets:
            raise ValueError("Choose an AGS test or Report only")
        record = dict(report_id=ident, name=name, path=reports.portable_path(path, self.gpkg),
                      ags_id=self.targets[target], lat=None, lon=None, kp=None, route_basis="", route_label="")
        if lat or lon:
            lat, lon = positions.parse_coordinate(lat, "lat"), positions.parse_coordinate(lon, "lon")
            if lat is None or lon is None:
                raise ValueError("Enter both latitude and longitude")
            record.update(lat=lat, lon=lon)
        elif kp:
            value = positions.parse_number(kp)
            if value is None:
                raise ValueError("Enter a numeric route KP")
            if old.get("route_basis") and value == old["kp"]:
                record.update({k: old[k] for k in ("kp", "route_basis", "route_label", "lat", "lon")})
            else:
                point = point_at_saved_kp(self.model.route, value)
                if point is None:
                    raise ValueError("KP outside the current route")
                plan = self.model.plan
                label = " ".join(filter(None, (plan.get("rpl_name") or plan.get("name"), plan.get("rpl_revision"))))
                basis = reports.route_basis(self.model)
                if not basis:
                    raise ValueError("The route geometry could not be identified for this KP")
                record.update(kp=value, route_basis=basis, route_label=label,
                              lat=point.y(), lon=point.x())
        elif not record["ags_id"]:
            raise ValueError("Enter coordinates, a route KP or an AGS test")
        return record

    def _check(self, row):
        try:
            record = self._record(row)
            status = ("Missing original" if not os.path.isfile(reports.absolute_path(record["path"], self.gpkg))
                      else "Absolute path (other drive)" if os.path.isabs(record["path"])
                      else "KP on " + record["route_label"] if record["route_basis"] else "Ready")
        except (ValueError, OSError) as exc:
            status = str(exc)
        self.table.item(row, 6).setText(status)

    def _edited(self, item):
        if item.column() != 6:
            self._check(item.row())

    def _save(self):
        updated = {}
        for row in range(self.table.rowCount()):
            try:
                record = self._record(row)
            except (ValueError, OSError) as exc:
                self.table.setCurrentCell(row, 0)
                self.message.setText(f"Row {row + 1}: {exc}")
                return
            updated[record["report_id"]] = record
        if self.model.save_cpt_reports(self.original, updated):
            self.accept()
