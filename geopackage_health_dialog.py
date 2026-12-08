"""Compare saved copies of a tool's GeoPackage and recover one into a new file, off the UI thread."""
from __future__ import annotations

import os

from qgis.core import QgsApplication, QgsTask
from qgis.PyQt import sip
from qgis.PyQt.QtCore import Qt, QTimer
from qgis.PyQt.QtWidgets import (
    QDialog, QFileDialog, QHBoxLayout, QLabel, QPushButton,
    QTableWidgetItem, QTextEdit, QVBoxLayout,
)

from .geopackage_health import checked_snapshot, inspect_file, recover
from .qgis_compat import EDIT_TRIGGER_NONE, SELECTION_BEHAVIOR_SELECT_ROWS, SELECTION_MODE_SINGLE
from .table_widgets import ResizableTableWidget


def _status(report) -> str:
    if report.healthy:
        return "OK"
    return "Sidecar files do not match" if report.sidecar_mismatch else "FAILED"


class GeoPackageHealthDialog(QDialog):
    """``open_hint`` says how to open a recovered file in the calling tool."""

    def __init__(self, current_path: str, parent=None, *, tool: str = "Burial Planner",
                 open_hint: str = "Plan file → Open existing plans"):
        super().__init__(parent)
        self.current_path = current_path
        self.open_hint = open_hint
        self.reports = []
        self.last_recovery = None
        self._task = None
        self.setWindowTitle(f"Check / recover {tool} GeoPackages")
        self.resize(1100, 650)
        layout = QVBoxLayout(self)
        intro = QLabel(
            "If a file will not open or is reported as malformed, select it and choose Recover into a new "
            "file: the original and its -wal / -shm / -journal sidecar files are only read, never changed, "
            "so keep them together until the recovered file has been checked. "
            "For conflicts in a synced folder, close QGIS on both machines and let the sync finish first; "
            "add the conflict copies here to compare their saved items and change times (file modification "
            "times alone cannot identify the newest work). Copies are never merged or opened automatically.")
        intro.setWordWrap(True)
        layout.addWidget(intro)
        self.table = ResizableTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels([
            "File", "SQLite check", "Tool", "Schema", "Saved items", "Latest saved change (UTC)"])
        self.table.setEditTriggers(EDIT_TRIGGER_NONE)
        self.table.setSelectionBehavior(SELECTION_BEHAVIOR_SELECT_ROWS)
        self.table.setSelectionMode(SELECTION_MODE_SINGLE)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.itemSelectionChanged.connect(self._selection)
        layout.addWidget(self.table, 1)
        self.details = QTextEdit()
        self.details.setReadOnly(True)
        layout.addWidget(self.details, 1)
        actions = QHBoxLayout()
        self.check = QPushButton("Choose files to check…")
        self.copy = QPushButton("Create checked copy…")
        self.recover = QPushButton("Recover into a new file…")
        self.recover.setToolTip(
            "Tries, in order: an exact copy; a copy with indexes rebuilt; the main file without mismatched "
            "sidecar files; and a rebuild from every table and row that can still be read.")
        self.close_button = QPushButton("Close")
        for button in (self.check, self.copy, self.recover, self.close_button):
            actions.addWidget(button)
        layout.addLayout(actions)
        self.status = QLabel("Select the active file and any backup or sync-conflict copies to compare.")
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.status)
        self.check.clicked.connect(self._choose)
        self.copy.clicked.connect(self._copy)
        self.recover.clicked.connect(self._recover)
        self.close_button.clicked.connect(self.reject)
        self._selection()
        if current_path and os.path.isfile(current_path):
            QTimer.singleShot(0, self._check_current)

    def _check_current(self):
        if sip.isdeleted(self) or self._task is not None or self.reports:
            return
        path = self.current_path
        self._run(lambda _task: [inspect_file(path)])

    def _selected(self):
        row = self.table.currentRow()
        return self.reports[row] if 0 <= row < len(self.reports) else None

    def _selection(self):
        report = self._selected()
        busy = self._task is not None
        self.check.setEnabled(not busy)
        self.copy.setEnabled(bool(report) and report.healthy and not busy)
        self.recover.setEnabled(bool(report) and not busy)
        self.close_button.setEnabled(not busy)
        if report:
            lines = [report.path, "SQLite check: " + _status(report), ""]
            lines.extend(report.notes)
            lines.extend(["", "Saved items (name — modification time UTC):"])
            lines.extend(f"{name} — {stamp or 'unknown'}" for name, stamp in report.plans)
            lines.extend(["", "Saved row counts:"])
            lines.extend(f"{table}: {count}" for table, count in report.counts.items())
            lines.extend(["", "Latest saved times (UTC):"])
            lines.extend(f"{table}: {stamp}" for table, stamp in report.saved_times.items())
            if report.sidecars:
                lines.extend(["", "Sidecar files: " + ", ".join(
                    f"{suffix} ({size} bytes)" for suffix, size in report.sidecars.items())])
            if report.error:
                found = report.error.splitlines()
                lines.extend(["", "SQLite's own report:"] + found[:8])
                if len(found) > 8:
                    lines.append(f"… and {len(found) - 8} more lines")
            lines.append(
                "\nDetails from a damaged file may be incomplete. Times and row counts help compare "
                "copies; they do not establish which edits are intended or recover unsaved session data.")
            self.details.setPlainText("\n".join(lines))

    def _choose(self):
        paths, _ = QFileDialog.getOpenFileNames(
            self, "Select copies to compare", self.current_path,
            "GeoPackage (*.gpkg);;All files (*)")
        if paths:
            self._run(lambda _task: [inspect_file(path) for path in paths])

    def _target(self, report):
        stem, ext = os.path.splitext(os.path.basename(report.path))
        folder = os.path.dirname(report.path)
        target, _ = QFileDialog.getSaveFileName(
            self, "Save the new file", os.path.join(folder, stem + ".recovered" + (ext or ".gpkg")),
            "GeoPackage (*.gpkg)")
        if target and not target.lower().endswith(".gpkg"):
            target += ".gpkg"
        return target

    def _copy(self):
        report = self._selected()
        target = self._target(report) if report else ""
        if not target:
            return

        def work(_task):
            checked_snapshot(report.path, target)
            return [inspect_file(target)]

        self._run(work, target)

    def _recover(self):
        report = self._selected()
        target = self._target(report) if report else ""
        if not target:
            return
        if os.path.lexists(target):
            # The save dialog's overwrite prompt is not consent to destroy a possible last good copy.
            self.status.setText(f"{target} already exists. Choose a new file name: nothing is overwritten.")
            return

        def work(_task):
            result = recover(report.path, target)
            return [inspect_file(target), result]

        self._run(work, target)

    def _run(self, work, created=""):
        def finished(error, results=None):
            if sip.isdeleted(self):
                return
            self._task = None
            if error:
                self.status.setText(f"No new file was created: {error}" if created else str(error))
            else:
                results = list(results or [])
                recovery = results.pop() if results and not hasattr(results[-1], "healthy") else None
                self.last_recovery = recovery
                for report in results:
                    if recovery is not None:
                        report.notes = [recovery.summary] + list(recovery.notes) + list(report.notes)
                    existing = next((i for i, old in enumerate(self.reports)
                                     if old.path == report.path), None)
                    if existing is None:
                        self.reports.append(report)
                    else:
                        self.reports[existing] = report
                self.table.setRowCount(len(self.reports))
                for row, report in enumerate(self.reports):
                    values = (os.path.basename(report.path), _status(report), report.kind,
                              report.schema_version, str(len(report.plans)), report.latest_change)
                    for column, value in enumerate(values):
                        item = QTableWidgetItem(value)
                        item.setToolTip(report.path)
                        self.table.setItem(row, column, item)
                self.table.resizeColumnsToContents()
                if self.reports:
                    self.table.selectRow(len(self.reports) - 1)
                if recovery is not None:
                    self.status.setText(
                        f"Recovered file created: {created}\n{recovery.summary}\n"
                        + ("Check its contents below, then open it with " if recovery.complete else
                           "It is NOT a complete copy: read the notes below and compare it with any other "
                           "copies before relying on it. To use it, open it with ")
                        + f"{self.open_hint}. The original file was not changed.")
                elif created:
                    self.status.setText(f"Checked copy created: {created}. Open it with {self.open_hint}.")
                else:
                    self.status.setText("Checks complete. Select a row to review its saved items and counts.")
            self._selection()

        self._task = QgsTask.fromFunction("Check GeoPackages", work, on_finished=finished)
        self.status.setText("Working… keep this window open. Large files may take a few minutes.")
        self._selection()
        QgsApplication.taskManager().addTask(self._task)

    def reject(self):
        if self._task is None:
            super().reject()

    def closeEvent(self, event):
        if self._task is not None:
            event.ignore()
        else:
            super().closeEvent(event)
