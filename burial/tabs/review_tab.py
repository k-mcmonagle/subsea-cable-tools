# -*- coding: utf-8 -*-
"""Review & Export tab — summary, change log + rollback, CSV import/export."""

from __future__ import annotations

import json
from typing import Dict

from qgis.PyQt.QtCore import Qt, QTimer
from qgis.PyQt.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)
from ...table_widgets import ResizableTableWidget as QTableWidget

from ...qgis_compat import (
    HEADER_RESIZE_MODE_STRETCH,
    ITEM_DATA_USER_ROLE,
    MESSAGE_BOX_NO,
    MESSAGE_BOX_YES,
    SELECTION_BEHAVIOR_SELECT_ROWS,
    SELECTION_MODE_SINGLE,
    qt_exec,
)
from .. import change_log, io_csv, report, schema, section_notes
from .. import ui_helpers

_LOG_COLUMNS = ["Seq", "When (UTC)", "User", "Action", "Target", "Reason"]


class ReviewTab(QWidget):
    def __init__(self, model, dock, parent=None):
        super().__init__(parent)
        self.model = model
        self.dock = dock

        layout = QVBoxLayout(self)
        self.summary_label = QLabel("")
        self.summary_label.setWordWrap(True)
        self.summary_label.setTextFormat(Qt.TextFormat.RichText)
        layout.addWidget(self.summary_label)

        log_box = QGroupBox("Change log")
        log_layout = QVBoxLayout(log_box)
        filter_row = QHBoxLayout()
        filter_row.addWidget(QLabel("Filter:"))
        self.filter_edit = QLineEdit()
        self.filter_edit.setPlaceholderText(
            "Action, user, reason, KP 12.5 or KP 12 to 14…")
        # Debounced: the log query re-runs 250 ms after typing stops, not
        # per keystroke (long histories hit the store each time).
        self._filter_timer = QTimer(self)
        self._filter_timer.setSingleShot(True)
        self._filter_timer.setInterval(250)
        self._filter_timer.timeout.connect(self._refresh_log)
        self.filter_edit.textChanged.connect(
            lambda _t: self._filter_timer.start())
        filter_row.addWidget(self.filter_edit, 1)
        self.details_button = QPushButton("Change details…")
        self.details_button.clicked.connect(self._show_details)
        filter_row.addWidget(self.details_button)
        self.rollback_button = QPushButton("Rollback to before selected…")
        self.rollback_button.setToolTip(
            "Restore the plan to the state just before the selected log "
            "entry. The rollback is itself recorded — history is never "
            "deleted. Select a log row to enable.")
        self.rollback_button.setEnabled(False)
        self.rollback_button.clicked.connect(self._rollback)
        filter_row.addWidget(self.rollback_button)
        log_layout.addLayout(filter_row)
        self.log_table = QTableWidget(0, len(_LOG_COLUMNS))
        self.log_table.setHorizontalHeaderLabels(_LOG_COLUMNS)
        self.log_table.verticalHeader().setVisible(False)
        self.log_table.setSelectionBehavior(SELECTION_BEHAVIOR_SELECT_ROWS)
        self.log_table.setSelectionMode(SELECTION_MODE_SINGLE)
        self.log_table.horizontalHeader().setSectionResizeMode(
            len(_LOG_COLUMNS) - 1, HEADER_RESIZE_MODE_STRETCH)
        self.log_table.itemSelectionChanged.connect(self._log_selection)
        self.log_table.cellDoubleClicked.connect(lambda *_: self._show_details())
        log_layout.addWidget(self.log_table, 1)
        layout.addWidget(log_box, 1)

        io_row = QHBoxLayout()
        self.export_button = ui_helpers.menu_tool_button(
            "Export ▾",
            (("Report (HTML)…", self._export_report),
             None,
             ("Events CSV…", self._export_events),
             ("Sections CSV…", self._export_sections),
             ("Hazards CSV…", self._export_hazards),
             ("Input register CSV…", self._export_inputs),
             None,
             ("Plan map (KML / KMZ)…", lambda: self._export_map(False)),
             ("Plan map (zipped Shapefiles)…", lambda: self._export_map(True))),
            tooltip="Export the report (one self-contained HTML file with "
                    "summary, profile snapshot, sections, events, the "
                    "Exclusion stack, input register, provenance and change "
                    "log), CSV registers, or mapped sections, events and hazards.")
        io_row.addWidget(self.export_button)
        io_row.addSpacing(12)
        self.import_button = QPushButton("Import events / KP ranges CSV…")
        self.import_button.clicked.connect(self._import_csv)
        io_row.addWidget(self.import_button)
        self.proposal_check = QCheckBox("This is a client burial proposal")
        self.proposal_check.setToolTip(
            "Imported boundaries are tagged client_proposal; the next "
            "generation reports its differences vs the proposal.")
        io_row.addWidget(self.proposal_check)
        io_row.addStretch(1)
        layout.addLayout(io_row)

        self.status_label = QLabel("")
        self.status_label.setWordWrap(True)
        self.status_label.setStyleSheet(ui_helpers.hint_style())
        layout.addWidget(self.status_label)

        refresh_soon = ui_helpers.coalesced(self, self.refresh)
        model.planChanged.connect(refresh_soon)
        model.sectionsChanged.connect(refresh_soon)
        model.pathsChanged.connect(refresh_soon)
        model.logChanged.connect(self._refresh_log)
        self.refresh()

    # -- summary ---------------------------------------------------------------
    def refresh(self) -> None:
        plan = self.model.plan
        self.export_button.setEnabled(bool(plan))
        self.import_button.setEnabled(bool(plan))
        if not plan:
            self.summary_label.setText("No plan open.")
            self._refresh_log()
            return
        sections = self.model.sections
        scope_km = abs(float(plan.get("scope_end_kp") or 0.0)
                       - float(plan.get("scope_start_kp") or 0.0))
        burial = sum(s.get("length_km") or 0.0 for s in sections
                     if s.get("kind") == schema.SECTION_BURIAL)
        skips = sum(s.get("length_km") or 0.0 for s in sections
                    if s.get("kind") == schema.SECTION_SKIP)
        insufficient = sum(s.get("length_km") or 0.0 for s in sections
                           if s.get("kind") == schema.SECTION_INSUFFICIENT)
        by_conclusion: Dict[str, float] = {}
        for section in sections:
            key = section.get("conclusion") or ""
            by_conclusion[key] = by_conclusion.get(key, 0.0) + (section.get("length_km") or 0.0)
        conclusion_bits = "".join(
            f"<li>{schema.CONCLUSION_LABELS.get(k, k) or '(unassigned)'}: "
            f"{v:.3f} km</li>"
            for k, v in sorted(by_conclusion.items()) if v > 0)
        active = self.model.store.active_generation(self.model.plan_id) or {}
        pct = (100.0 * burial / scope_km) if scope_km > 0 else 0.0
        provenance = ""
        if active:
            try:
                fingerprints = json.loads(active.get("inputs_fingerprint_json") or "{}")
            except (ValueError, TypeError):
                fingerprints = {}
            provenance = (f"<br>Generation {str(active.get('generation_id') or '')[:8]} "
                          f"run {active.get('run_utc') or '?'} · "
                          f"{len(fingerprints)} input fingerprint(s) recorded")
        path_state = self.model.path_state()
        path_note = (f"<br><b>Installation path</b> {path_state.get('tool')} · "
                     f"<b>Barge track</b> {path_state.get('barge')}")
        self.summary_label.setText(
            f"<b>Scope</b> {scope_km:.3f} km · <b>Burial</b> {burial:.3f} km "
            f"({pct:.0f}%) · <b>Skips</b> {skips:.3f} km · "
            f"<b>Insufficient Information</b> {insufficient:.3f} km · "
            f"{len(sections)} sections, {len(self.model.events)} events"
            f"<ul>{conclusion_bits}</ul>{provenance}{path_note}")
        self._refresh_log()

    def _refresh_log(self) -> None:
        needle = (self.filter_edit.text() or "").lower()
        span = change_log.history_query(needle)
        entries = self.model.store.list_change_log(self.model.plan_id, headings_only=span is None) \
            if self.model.plan else []
        if span is not None:
            entries = [entry for entry, _details in reversed(change_log.range_history(entries, span))]
        elif needle:
            entries = [e for e in entries
                       if needle in (e.get("action") or "").lower()
                       or needle in (e.get("reason") or "").lower()
                       or needle in (e.get("user") or "").lower()
                       or needle in str(e.get("target_id") or "").lower()
                       or needle in (e.get("utc") or "").lower()]
        entries = list(reversed(entries))  # newest first
        with ui_helpers.preserve_table_view(self.log_table):
            self.log_table.setRowCount(len(entries))
            for i, entry in enumerate(entries):
                target = str(entry.get("target_id") or "")
                values = [str(entry.get("seq") or 0), entry.get("utc") or "",
                          entry.get("user") or "", entry.get("action") or "",
                          target[:12],
                          entry.get("reason") or ""]
                for j, value in enumerate(values):
                    item = QTableWidgetItem(value)
                    item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
                    if j == 0:
                        item.setData(ITEM_DATA_USER_ROLE, entry.get("change_id"))
                    if j == 4 and len(target) > 12:
                        item.setToolTip(target)
                    self.log_table.setItem(i, j, item)
        self._log_selection()

    def _log_selection(self):
        selected = bool(self.log_table.selectionModel().selectedRows())
        self.details_button.setEnabled(selected)
        self.rollback_button.setEnabled(selected)

    def _show_details(self):
        item = self.log_table.item(self.log_table.currentRow(), 0)
        entry = self.model.store.get_change(item.data(ITEM_DATA_USER_ROLE)) if item else None
        if entry:
            details = change_log.builder_details(entry)
            heading = self._history_heading(entry)
            if not details:
                self._history_dialog("Change details", heading + "\n" + self._saved_record(entry))
            else:
                self._history_dialog("Change details", heading + "\n" + details, entry)

    @staticmethod
    def _saved_record(entry):
        return "\n\n".join(f"{label}\n{json.dumps(json.loads(entry.get(key) or '{}'), indent=2, ensure_ascii=False)}"
                           for label, key in (("Before", "before_json"), ("After", "after_json")))

    @staticmethod
    def _history_heading(entry):
        return " · ".join(str(value) for value in (
            f"#{entry['seq']}", entry.get("utc"), entry.get("user"),
            entry.get("action", "").replace("_", " "), entry.get("reason")) if value)

    def show_range_history(self, section):
        entries = self.model.store.list_change_log(self.model.plan_id)
        parts = [self._history_heading(entry) + "\n" + details
                 for entry, details in change_log.range_history(entries, section)]
        self._history_dialog(f"History for {section_notes.span(section)}",
                             "\n\n".join(parts) or "No recorded section or event changes in this range.")

    def _history_dialog(self, title, text, entry=None):
        dialog = QDialog(self)
        dialog.setWindowTitle(title)
        layout = QVBoxLayout(dialog)
        details = QPlainTextEdit()
        details.setReadOnly(True)
        details.setPlainText(text)
        layout.addWidget(details)
        if entry:
            full = QCheckBox("Show full saved record")
            full.toggled.connect(lambda on: details.setPlainText(
                self._history_heading(entry) + "\n" + self._saved_record(entry) if on else text))
            layout.addWidget(full)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        dialog.resize(730, 470)
        qt_exec(dialog)

    def _rollback(self) -> None:
        row = self.log_table.currentRow()
        if row < 0:
            return
        item = self.log_table.item(row, 0)
        change_id = item.data(ITEM_DATA_USER_ROLE) if item else ""
        if not change_id:
            return
        answer = QMessageBox.question(
            self, "Rollback",
            "Restore the plan to just before the selected change? The rollback "
            "is itself recorded — history is never deleted.",
            MESSAGE_BOX_YES | MESSAGE_BOX_NO, MESSAGE_BOX_NO)
        if answer == MESSAGE_BOX_YES:
            self.model.rollback_to(change_id)

    # -- export / import -------------------------------------------------------
    def _export(self, kind: str, text: str) -> None:
        plan_name = schema.sanitize_slug(self.model.plan.get("name") or "plan")
        path, _filter = QFileDialog.getSaveFileName(
            self, f"Export {kind}", f"{plan_name}_{kind}.csv", "CSV (*.csv)")
        if not path:
            return
        try:
            with open(path, "w", encoding="utf-8-sig", newline="") as handle:
                handle.write(text)
        except OSError as exc:
            QMessageBox.warning(self, "Burial Planner",
                                f"Could not write the CSV: {exc}")
            return
        self.status_label.setText(f"Exported {kind} CSV → {path}")

    def _export_map(self, shapefiles):
        from pathlib import Path
        from ..spatial_export import export_plan

        if not self.model.plan:
            return
        name = schema.sanitize_slug(self.model.plan.get("name") or "plan")
        filters = "Shapefile archive (*.zip)" if shapefiles else "KML document (*.kml);;KMZ with icons (*.kmz)"
        path, chosen = QFileDialog.getSaveFileName(self, "Export sections, events and hazards",
                                                   name + (".zip" if shapefiles else ".kml"), filters)
        if not path:
            return
        allowed = (".zip",) if shapefiles else (".kml", ".kmz")
        if Path(path).suffix.lower() not in allowed:
            path += ".kmz" if "*.kmz" in chosen else allowed[0]
        try:
            canvas = getattr(self.dock, "canvas", None)
            counts = export_plan(self.model, path, canvas.mapSettings() if canvas else None)
        except (OSError, ValueError, RuntimeError) as exc:
            QMessageBox.warning(self, "Export plan map", str(exc))
            return
        self.status_label.setText("Exported " + ", ".join(f"{n} {k.lower()}" for k, n in counts.items())
                                  + f" → {path}")

    def _export_report(self) -> None:
        from ..report_profile import saved_profile_figure

        if not self.model.plan:
            return
        plan_name = schema.sanitize_slug(self.model.plan.get("name") or "plan")
        path, _filter = QFileDialog.getSaveFileName(
            self, "Export burial plan report",
            f"{plan_name}_burial_plan_report.html", "HTML (*.html)")
        if not path:
            return
        active = self.model.store.active_generation(self.model.plan_id) or {}
        entries = self.model.store.list_change_log(self.model.plan_id)
        try:
            png, caption = saved_profile_figure(self.model)
        except Exception:
            from ...plugin_log import log_exception
            log_exception("Burial Planner: saved report profile could not be rendered")
            png, caption = None, "The saved profile figure could not be rendered."
        text = report.build_report_html(
            plan=self.model.plan, sections=self.model.sections,
            events=self.model.events, rules=self.model.rules,
            inputs=self.model.inputs, generation=active,
            change_log=entries, profile_png=png, profile_caption=caption,
            hazards=self.model.hazards, risk_checks=self.model.risk_checks,
            tools=self.model.tools, path_result=self.model.path_result,
            path_state=self.model.path_state(),
            path_vessel=self.model.vessel(
                str(self.model.path_config().get("vessel_id") or "")),
            ground_units=self.model.ground_units,
            ground_classes=self.model.ground_classes,
            bas_rows=self.model.bas_rows,
            bas_columns=self.model.bas_columns())
        try:
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(text)
        except OSError as exc:
            QMessageBox.warning(self, "Burial Planner",
                                f"Could not write the report: {exc}")
            return
        answer = QMessageBox.question(
            self, "Burial Planner",
            "Report exported. Open it in the browser now?",
            MESSAGE_BOX_YES | MESSAGE_BOX_NO, MESSAGE_BOX_YES)
        if answer == MESSAGE_BOX_YES:
            try:
                from qgis.PyQt.QtCore import QUrl
                from qgis.PyQt.QtGui import QDesktopServices

                QDesktopServices.openUrl(QUrl.fromLocalFile(path))
            except Exception:
                pass

    def _export_events(self) -> None:
        if self.model.plan:
            self._export("events", self.model.export_events_csv())

    def _export_sections(self) -> None:
        if self.model.plan:
            self._export("sections", self.model.export_sections_csv())

    def _export_hazards(self) -> None:
        if self.model.plan:
            self._export("hazards", self.model.export_hazards_csv())

    def _export_inputs(self) -> None:
        if self.model.plan:
            self._export("inputs", self.model.export_inputs_csv())

    def _reference_events(self, text: str, events):
        """Ask which RPL the file's KPs refer to; translate when not the plan's.

        Files exported by the planner carry ``# rpl_id:`` — that RPL is
        pre-selected. Returns the (possibly translated) events, or None.
        """
        from ..rpl_reference import kp_transform, rpl_choices
        choices = rpl_choices(self.model)
        if len(choices) <= 1:
            return events
        header_rpl = ""
        for line in text.splitlines()[:20]:
            if line.lstrip().lower().startswith("# rpl_id:"):
                header_rpl = line.split(":", 1)[1].strip()
        plan_rpl = str(self.model.resolved_rpl_id or self.model.plan.get("rpl_id") or "")
        labels = [label for label, _rid in choices]
        current = next((i for i, (_l, rid) in enumerate(choices)
                        if header_rpl and rid == header_rpl and rid != plan_rpl), 0)
        label, ok = QInputDialog.getItem(
            self, "Import events / KP ranges",
            "The KPs in this file refer to:", labels, current, False)
        if not ok:
            return None
        rpl_id = choices[labels.index(label)][1]
        try:
            _map_range, kp_map = kp_transform(self.model, rpl_id)
        except ValueError as exc:
            QMessageBox.warning(self, "Burial Planner", str(exc))
            return None
        if kp_map is None:
            return events
        flagged = 0
        out = []
        for event in events:
            event = dict(event)
            kp, flags = kp_map.map_kp(float(event.get("kp") or 0.0))
            event["kp"] = round(kp, 6)
            flagged += bool(flags)
            out.append(event)
        if flagged:
            QMessageBox.information(
                self, "Burial Planner",
                f"{flagged} KP(s) were translated across stretches where the two "
                "routes differ — check them after the import.")
        return out

    def _import_csv(self) -> None:
        if not self.model.plan:
            return
        path, _filter = QFileDialog.getOpenFileName(
            self, "Import events / KP ranges", "", "CSV (*.csv);;All files (*)")
        if not path:
            return
        try:
            with open(path, "r", encoding="utf-8-sig") as handle:
                text = handle.read()
            fmt, events = io_csv.detect_and_parse(
                text, client_proposal=self.proposal_check.isChecked())
        except (OSError, io_csv.ImportError_) as exc:
            QMessageBox.warning(self, "Burial Planner", f"Import failed: {exc}")
            return
        events = self._reference_events(text, events)
        if events is None:
            return
        try:
            self.model.import_events(events, fmt,
                                     client_proposal=self.proposal_check.isChecked())
        except ValueError as exc:
            QMessageBox.warning(self, "Burial Planner",
                                f"Import rejected — it breaks the plan invariants:\n{exc}")
            return
        QMessageBox.information(self, "Burial Planner",
                                f"Imported {len(events)} event(s) from {fmt}.")
