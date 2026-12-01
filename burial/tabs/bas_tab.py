# -*- coding: utf-8 -*-
"""BAS tab — the Burial Assessment Study register as an editable
KP-range spreadsheet.

Fixed columns (start/end KP) plus the plan's own column list, imported
from a CSV/XLSX table with the KP reference stated (which RPL revision
the study's KPs follow) or built by hand. Every cell is editable; the
table copies/pastes tab-separated text, fills down, clears with Delete
and undoes cell edits with Ctrl+Z; header clicks sort; a coverage strip
shows which part of the scope the study covers. *Apply* validates and
saves the rows as one undoable change-log entry.
"""

from __future__ import annotations

from typing import Dict, List, Optional

from qgis.PyQt.QtCore import QSettings, Qt, pyqtSignal
from qgis.PyQt.QtGui import QBrush, QColor
from qgis.PyQt.QtWidgets import (
    QApplication,
    QCheckBox,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QMenu,
    QMessageBox,
    QProgressDialog,
    QPushButton,
    QSizePolicy,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ...qgis_compat import (
    CONTEXT_MENU_POLICY_CUSTOM,
    DIALOG_ACCEPTED,
    EDIT_TRIGGER_DOUBLE_CLICKED,
    EDIT_TRIGGER_EDIT_KEY_PRESSED,
    EDIT_TRIGGER_SELECTED_CLICKED,
    HEADER_RESIZE_MODE_INTERACTIVE,
    ITEM_DATA_USER_ROLE,
    MESSAGE_BOX_YES,
    SELECTION_MODE_EXTENDED,
    qt_exec,
)
from ...workbench.kp_bars import VerdictStrip
from .. import bas_model, change_log, schema, ui_helpers
from ..bas_dialogs import BasColumnsDialog, BasImportDialog
from ..ground_dialogs import RereferenceDialog
from ..spreadsheet_table import SpreadsheetTable

_SETTINGS_ROOT = "SubseaCableTools/BurialPlanner"
_SORT_ORDER = getattr(Qt, "SortOrder", Qt)
_PROVENANCE = [("Src start KP", "src_start_kp", "kp_ro"),
               ("Src end KP", "src_end_kp", "kp_ro"),
               ("Src RPL", "src_rpl", "text_ro"),
               ("Re-ref flags", "rereference_flags", "text_ro"),
               ("Notes", "notes", "text")]
_DEFAULT_HIDDEN = ("Src start KP", "Src end KP", "Src RPL", "Re-ref flags")


class BasTab(QWidget):
    previewChanged = pyqtSignal()

    def __init__(self, model, dock, parent=None):
        super().__init__(parent)
        self.model = model
        self.dock = dock
        self._loading = False
        self._dirty = False
        self._loaded_plan_id = ""
        self._working_basis = None
        self._saved_rows = []
        self._working: List[Dict] = []
        self._columns: List[Dict] = []
        self._draft_base_columns = None
        self._specs: List[tuple] = []   # (header, key, kind) per table column
        self._sort: Optional[tuple] = None  # (column index, descending)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 4, 4, 4)
        layout.setSpacing(3)

        toolbar = QHBoxLayout()
        self.import_button = QPushButton("Import…")
        self.import_button.setToolTip("Import KP ranges and their columns from a "
                                      "CSV/XLSX table with KP re-referencing.")
        self.import_button.clicked.connect(self._import)
        self.generate_button = QPushButton("Generate from polygons…")
        self.generate_button.setToolTip("Intersect the plan route with polygon layers over the plan scope.")
        self.generate_button.clicked.connect(self._generate)
        self.export_button = QPushButton("Export CSV")
        self.export_button.clicked.connect(self._export)
        self.rereference_button = QPushButton("Re-reference KPs…")
        self.rereference_button.setToolTip(
            "Bring the selected rows (or all) onto the plan's current route "
            "from the RPL revision their KPs were delivered against.")
        self.rereference_button.clicked.connect(self._rereference)
        self.columns_button = QPushButton("Columns…")
        self.columns_button.setToolTip("Add, rename, retype, reorder or remove "
                                       "the register's columns.")
        self.columns_button.clicked.connect(self._edit_columns)
        self.guides_button = QPushButton("Profile guides…")
        self.guides_button.clicked.connect(lambda: self.dock.edit_profile_guides())
        for button in (self.import_button, self.generate_button, self.export_button,
                       self.rereference_button, self.columns_button, self.guides_button):
            toolbar.addWidget(button)
        self.show_map = QCheckBox("Show on map")
        self.show_map.setToolTip(
            "Draw every register row as a line beside the route (offset to "
            "starboard, the ground model sits to port) carrying all its "
            "columns as attributes — identify or open the attribute table "
            "to read the study's values along the route.")
        self.show_map.setChecked(bool(QSettings().value(
            f"{_SETTINGS_ROOT}/bas_layer_visible", True, type=bool)))
        self.show_map.toggled.connect(self._map_toggled)
        toolbar.addStretch(1)
        layout.addLayout(toolbar)
        status_row = QHBoxLayout()
        self.status_label = QLabel("")
        self.status_label.setWordWrap(True)
        status_row.addWidget(self.status_label, 1)
        status_row.addWidget(self.show_map)
        layout.addLayout(status_row)

        self.strip = VerdictStrip()
        self.strip.setToolTip("Scope coverage of the register (green = covered; "
                              "dark = selected rows). Click to select the row at a KP.")
        self.strip.kpClicked.connect(self._strip_clicked)
        layout.addWidget(self.strip)

        edit_row = QHBoxLayout()
        self.add_button = QPushButton("Add row")
        self.add_button.clicked.connect(lambda: self._insert_rows(None, 1))
        self.duplicate_button = QPushButton("Duplicate")
        self.duplicate_button.clicked.connect(self._duplicate_rows)
        self.remove_button = QPushButton("Remove")
        self.remove_button.clicked.connect(self._remove_rows)
        self.sort_button = QPushButton("Sort by KP")
        self.sort_button.clicked.connect(self._sort_by_kp)
        for button in (self.add_button, self.duplicate_button,
                       self.remove_button, self.sort_button):
            edit_row.addWidget(button)
        edit_row.addStretch(1)
        self.apply_button = QPushButton("Apply changes")
        self.apply_button.setToolTip("Validate and save the register (one undoable entry).")
        self.apply_button.clicked.connect(self._apply)
        self.revert_button = QPushButton("Revert")
        self.revert_button.clicked.connect(self._revert)
        edit_row.addWidget(self.apply_button)
        edit_row.addWidget(self.revert_button)
        layout.addLayout(edit_row)

        self.table = SpreadsheetTable(0, 0)
        # The rows already scroll. Let the page fit a shorter table before
        # the surrounding tab needs a second vertical scrollbar.
        self.table.setMinimumHeight(self.table.minimumSizeHint().height())
        policy = self.table.sizePolicy()
        policy.setVerticalPolicy(QSizePolicy.Policy.Ignored)
        self.table.setSizePolicy(policy)
        self.table.setSelectionMode(SELECTION_MODE_EXTENDED)
        self.table.setEditTriggers(EDIT_TRIGGER_DOUBLE_CLICKED
                                   | EDIT_TRIGGER_EDIT_KEY_PRESSED
                                   | EDIT_TRIGGER_SELECTED_CLICKED)
        self.table.setToolTip(
            "Burial Assessment Study results by KP range. Use Columns to choose what to record.\n"
            "Double-click or start typing to edit. Ctrl+C / Ctrl+V copy and "
            "paste tab-separated cells (paste from Excel adds rows as needed); "
            "Delete clears; Ctrl+D fills down; Ctrl+Z / Ctrl+Y undo and redo. "
            "Click a header to sort; right-click it to hide or show columns.")
        # Paste overflow appends at the end (spreadsheet semantics), never
        # in the middle of the register.
        self.table.add_rows_callback = lambda n: self._insert_rows(
            len(self._working), n, select=False)
        self.table.itemChanged.connect(self._item_changed)
        self.table.itemSelectionChanged.connect(self._selection_changed)
        self.table.cellDoubleClicked.connect(self._row_activated)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(HEADER_RESIZE_MODE_INTERACTIVE)
        header.setStretchLastSection(True)
        header.setSectionsClickable(True)
        header.sectionClicked.connect(self._header_clicked)
        self.table.setContextMenuPolicy(CONTEXT_MENU_POLICY_CUSTOM)
        self.table.customContextMenuRequested.connect(self._context_menu)
        layout.addWidget(self.table, 1)

        refresh_soon = ui_helpers.coalesced(self, self.refresh)
        def plan_changed():
            if self._dirty and self.model.plan_id != self._loaded_plan_id:
                self._dirty = False
            refresh_soon()
        model.planChanged.connect(plan_changed)
        model.basChanged.connect(refresh_soon)
        self.refresh()

    # -- refresh -----------------------------------------------------------------
    def refresh(self) -> None:
        plan_id = self.model.plan_id
        has_plan = bool(self.model.plan)
        self.generate_button.setEnabled(has_plan and self.model.route is not None)
        for button in (self.import_button, self.export_button, self.rereference_button,
                       self.columns_button, self.guides_button, self.add_button, self.duplicate_button,
                       self.remove_button, self.sort_button, self.apply_button,
                       self.revert_button):
            button.setEnabled(has_plan)
        if not has_plan:
            self._working, self._columns = [], []
            self._draft_base_columns = None
            self._dirty = False
            self._loaded_plan_id = ""
            self._rebuild_table()
            self.strip.hide()
            self.strip.set_spans(0.0, [])
            self._set_status("No plan selected.")
            return
        columns = self.model.bas_columns()
        if self._dirty and plan_id == self._loaded_plan_id:
            if self._draft_base_columns is None and columns != self._columns:
                # Columns changed underneath unapplied edits: reshape the
                # table but keep the working rows (values are keyed).
                self._columns = columns
                self._rebuild_table()
            self._refresh_strip()
            self._update_status()
            return
        self._working = [bas_model.decode_row(r) for r in self.model.bas_rows]
        self._working_basis = self.model.kp_edit_basis()
        self._saved_rows = self.model.bas_rows
        self._draft_base_columns = None
        self._columns = columns
        self._dirty = False
        self._loaded_plan_id = plan_id
        self._sort = None
        self._rebuild_table()
        self.table.clear_history()
        self._refresh_strip()
        self._update_status()
        self._apply_map_visibility()
        self.previewChanged.emit()

    def profile_rows(self):
        """Draft rows only while they still use the displayed plan's KP basis."""
        if self._dirty and self._loaded_plan_id == self.model.plan_id and self._working_basis == self.model.kp_edit_basis():
            return self._working, self._columns, True
        return self.model.bas_rows, self.model.bas_columns(), False

    def _refresh_strip(self) -> None:
        params = self.model.gen_params()
        has_scope = params.scope_end_kp != params.scope_start_kp
        self.strip.setVisible(has_scope)
        if not has_scope:
            self.strip.set_spans(0.0, [])
            return
        scope = params.scope
        selected = {self._working[r].get("row_id") for r in self._selected_rows()}
        spans = []
        for row in self._working:
            if row.get("start_kp") is None or row.get("end_kp") is None:
                continue
            color = QColor(27, 100, 45) if row.get("row_id") in selected \
                else QColor(120, 190, 120)
            spans.append((float(row["start_kp"]), float(row["end_kp"]), color))
        self.strip.set_spans(scope.length_km, spans, "BAS coverage",
                             domain_start_km=scope.start_km)

    def _update_status(self) -> None:
        if not self._working:
            self._set_status("No BAS rows yet. Import a table, generate sections from polygons or add rows.")
            return
        with_kp = [r for r in self._working
                   if r.get("start_kp") is not None and r.get("end_kp") is not None]
        text = f"{len(self._working)} row(s), {len(self._columns)} column(s)"
        if with_kp:
            lo = min(r["start_kp"] for r in with_kp)
            hi = max(r["end_kp"] for r in with_kp)
            text += f", KP {schema.format_kp(lo)}–{schema.format_kp(hi)}"
        text += "."
        kind = ""
        scope = self.model.gen_params().scope
        if scope.length_km > 0:
            gaps = bas_model.coverage_gaps(with_kp, scope.start_km, scope.end_km)
            missing = sum(b - a for a, b in gaps)
            if missing > 1e-6:
                text += f" {missing:.3f} km of the scope has no BAS row."
                kind = "warn"
        meta = self.model.bas_meta()
        if meta.get("source_ref"):
            text += f" Source: {meta['source_ref']}"
            if meta.get("source_rpl"):
                text += f" (KPs re-referenced from {meta['source_rpl']})"
            text += "."
        if self._dirty:
            text += " Unapplied edits."
            kind = kind or "info"
        self._set_status(text, kind)

    def _set_status(self, text: str, kind: str = "") -> None:
        self.status_label.setText(text)
        self.status_label.setStyleSheet(ui_helpers.status_style(kind) if kind
                                        else ui_helpers.hint_style())

    # -- table ---------------------------------------------------------------------
    def _build_specs(self) -> None:
        self._specs = [("Start KP", "start_kp", "kp"), ("End KP", "end_kp", "kp")]
        for col in self._columns:
            self._specs.append((col["label"], col["key"], col.get("kind") or "text"))
        self._length_column = len(self._specs)
        self._specs.append(("Length (km)", None, "length_ro"))
        self._specs.extend(_PROVENANCE)

    def _rebuild_table(self) -> None:
        self._loading = True
        try:
            self._build_specs()
            with ui_helpers.preserve_table_view(self.table, id_column=0):
                with self.table.rebuilding():
                    self.table.setColumnCount(len(self._specs))
                    self.table.setHorizontalHeaderLabels([s[0] for s in self._specs])
                    self.table.setRowCount(len(self._working))
                    for i, row in enumerate(self._working):
                        self._fill_row(i, row)
            self.table.editable_columns = {
                i for i, spec in enumerate(self._specs) if not spec[2].endswith("_ro")}
            ui_helpers.enable_column_menu(
                self.table, f"{_SETTINGS_ROOT}/bas_table_columns",
                always_visible=(0, 1), default_hidden=_DEFAULT_HIDDEN)
            self.table.resizeColumnsToContents()
            for c in range(self.table.columnCount()):
                if self.table.columnWidth(c) > 260:
                    self.table.setColumnWidth(c, 260)
            self._show_sort_indicator()
        finally:
            self._loading = False

    def _cell_text(self, row: Dict, key: str, kind: str) -> str:
        if kind == "length_ro":
            a, b = row.get("start_kp"), row.get("end_kp")
            return f"{b - a:.3f}" if a is not None and b is not None and b >= a else ""
        if key in ("start_kp", "end_kp", "src_start_kp", "src_end_kp"):
            value = row.get(key)
            return "" if value is None else f"{float(value):.3f}"
        if key in ("src_rpl", "rereference_flags", "notes"):
            return str(row.get(key) or "")
        raw = str(row.get("values", {}).get(key, ""))
        column = self._column(key)
        return bas_model.format_value(raw, column) if column else raw

    def _column(self, key: str) -> Optional[Dict]:
        return next((c for c in self._columns if c.get("key") == key), None)

    @staticmethod
    def _value_tooltip(row: Dict, key: str, shown: str) -> str:
        """The stored value when the column's decimals round it for display."""
        raw = str(row.get("values", {}).get(key, ""))
        return f"Stored value: {raw}" if raw.strip() != shown.strip() else ""

    def _fill_row(self, index: int, row: Dict) -> None:
        for col, (_header, key, kind) in enumerate(self._specs):
            text = self._cell_text(row, key, kind)
            item = QTableWidgetItem(text)
            if kind == bas_model.KIND_NUMBER:
                item.setToolTip(self._value_tooltip(row, key, text))
            flags = Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable
            if not kind.endswith("_ro"):
                flags |= Qt.ItemFlag.ItemIsEditable
            if kind in ("kp", "kp_ro", "number"):
                item.setTextAlignment(Qt.AlignmentFlag.AlignRight
                                      | Qt.AlignmentFlag.AlignVCenter)
            item.setFlags(flags)
            if col == 0:
                item.setData(ITEM_DATA_USER_ROLE, row.get("row_id"))
            self.table.setItem(index, col, item)
        self._mark_review_cells(index)

    def _mark_review_cells(self, row):
        note = self._working[row].get("notes") or ""
        review = note.startswith("Review — ")
        blocked = self.table.blockSignals(True)
        try:
            for col in (0, len(self._specs) - 1):  # start KP stays visible when Notes is off screen
                item = self.table.item(row, col)
                item.setToolTip(note if review else "")
                item.setBackground(QBrush(QColor("#fff0bb")) if review else QBrush())
                item.setForeground(QBrush(QColor("#422d00")) if review else QBrush())
        finally:
            self.table.blockSignals(blocked)

    def _item_changed(self, item) -> None:
        if self._loading:
            return
        r, c = item.row(), item.column()
        if not (0 <= r < len(self._working)) or c >= len(self._specs):
            return
        _header, key, kind = self._specs[c]
        text = item.text().strip()
        row = self._working[r]
        if kind == "kp":
            value = None
            if text:
                try:
                    value = float(text.replace(",", "."))
                except ValueError:
                    value = row.get(key)
            if key in ("start_kp", "end_kp") and row.get(key) != value:
                # A typed KP supersedes the delivered one (see Ground Model).
                row["src_start_kp"] = row["src_end_kp"] = None
                row["src_rpl"] = ""
                row["rereference_flags"] = "edited"
            row[key] = value
            self._loading = True
            try:
                self.table.amend_last(r, c, self._cell_text(row, key, kind))
            finally:
                self._loading = False
        elif kind.endswith("_ro"):
            return
        elif key in ("notes",):
            row[key] = text
            self._mark_review_cells(r)
        else:
            values = row.setdefault("values", {})
            column = self._column(key)
            if column is not None and bas_model.column_decimals(column) is not None:
                # The cell shows the rounded value: leaving it as shown keeps
                # the stored precision; a new value is stored as typed and
                # shown rounded (the tooltip keeps the stored value).
                stored = str(values.get(key, ""))
                changed = text != bas_model.format_value(stored, column).strip()
                if changed:
                    values[key] = text
                shown = self._cell_text(row, key, kind)
                self._loading = True
                try:
                    self.table.amend_last(r, c, shown)
                    item.setToolTip(self._value_tooltip(row, key, shown))
                finally:
                    self._loading = False
                if not changed:
                    return
            else:
                values[key] = text
        self._mark_dirty()
        if kind == "kp":
            self.table.amend_last(r, self._length_column, self._cell_text(row, None, "length_ro"))
            self._refresh_strip()

    def _mark_dirty(self) -> None:
        self._dirty = True
        self._update_status()
        self.previewChanged.emit()

    def _selected_rows(self) -> List[int]:
        rows = sorted({index.row() for index in self.table.selectedIndexes()})
        return [r for r in rows if 0 <= r < len(self._working)]

    def _selection_changed(self) -> None:
        self._refresh_strip()
        rows = self._selected_rows()
        if self.dock is None or not rows:
            return
        ranges = [(float(self._working[r]["start_kp"]), float(self._working[r]["end_kp"]))
                  for r in rows
                  if self._working[r].get("start_kp") is not None
                  and self._working[r].get("end_kp") is not None]
        if not ranges:
            return
        try:
            if len(ranges) == 1:
                self.dock.highlight_range(*ranges[0])
            else:
                self.dock.highlight_ranges(ranges)
        except Exception:
            pass

    def _row_activated(self, row: int, _column: int) -> None:
        if 0 <= row < len(self._working) and self.dock is not None:
            entry = self._working[row]
            if entry.get("start_kp") is not None and entry.get("end_kp") is not None:
                self.dock.goto_range(entry["start_kp"], entry["end_kp"])

    def _strip_clicked(self, kp: float) -> None:
        hits = bas_model.rows_at_kp(self._working, kp)
        if not hits:
            if self.dock is not None:
                self.dock.goto_kp(kp)
            return
        wanted = hits[0].get("row_id")
        for r, row in enumerate(self._working):
            if row.get("row_id") == wanted:
                self.table.selectRow(r)
                self.table.scrollToItem(self.table.item(r, 0))
                break
        if self.dock is not None:
            self.dock.goto_kp(kp)

    # -- map layer ---------------------------------------------------------------
    def _map_toggled(self, checked: bool) -> None:
        QSettings().setValue(f"{_SETTINGS_ROOT}/bas_layer_visible", bool(checked))
        self._apply_map_visibility()

    def _apply_map_visibility(self) -> None:
        if not self.model.plan or self.dock is None:
            return
        try:
            from qgis.core import QgsProject

            from .. import map_layers
            map_layers.set_plan_layer_visibility(
                QgsProject.instance(), self.model.store.gpkg_path, self.model.plan,
                schema.bas_layer_name, self.show_map.isChecked())
        except Exception:
            pass

    # -- sorting -------------------------------------------------------------------
    def _header_clicked(self, column: int) -> None:
        if column >= len(self._specs):
            return
        descending = bool(self._sort and self._sort[0] == column and not self._sort[1])
        self._sort = (column, descending)
        _header, key, kind = self._specs[column]

        def sort_key(row: Dict):
            if kind == "length_ro":
                a, b = row.get("start_kp"), row.get("end_kp")
                return (1, 0.0, "") if a is None or b is None else (0, b - a, "")
            if key in ("start_kp", "end_kp", "src_start_kp", "src_end_kp"):
                value = row.get(key)
                return (1, 0.0, "") if value is None else (0, float(value), "")
            if key in ("src_rpl", "rereference_flags", "notes"):
                text = str(row.get(key) or "")
            else:
                text = str(row.get("values", {}).get(key, ""))
            if kind == "number":
                number = bas_model._to_number(text)
                return (1, 0.0, text.casefold()) if number is None else (0, number, "")
            return (1 if not text else 0, 0.0, text.casefold())

        self._working.sort(key=sort_key, reverse=descending)
        self._mark_dirty()
        self._rebuild_table()

    def _sort_by_kp(self) -> None:
        self._sort = (0, False)
        self._working = bas_model.sort_rows(self._working)
        self._mark_dirty()
        self._rebuild_table()

    def _show_sort_indicator(self) -> None:
        header = self.table.horizontalHeader()
        if self._sort is None:
            header.setSortIndicatorShown(False)
            return
        header.setSortIndicatorShown(True)
        header.setSortIndicator(self._sort[0], _SORT_ORDER.DescendingOrder
                                if self._sort[1] else _SORT_ORDER.AscendingOrder)

    # -- row editing ---------------------------------------------------------------
    def _new_row(self, after: Optional[Dict]) -> Dict:
        scope = self.model.gen_params().scope
        if after is not None and after.get("end_kp") is not None:
            start = float(after["end_kp"])
        elif self._working:
            ends = [float(r["end_kp"]) for r in self._working if r.get("end_kp") is not None]
            start = max(ends) if ends else float(scope.start_km)
        else:
            start = float(scope.start_km)
        end = start + 1.0
        if scope.length_km > 0:
            end = min(end, max(scope.end_km, start + 0.01))
        return bas_model.decode_row({"row_id": schema.new_id(), "start_kp": start,
                                     "end_kp": end, "values": {}})

    def _insert_rows(self, at: Optional[int], count: int, select: bool = True) -> None:
        if not self.model.plan:
            return
        if at is None:
            selected = self._selected_rows()
            at = (selected[-1] + 1) if selected else len(self._working)
        at = max(0, min(at, len(self._working)))
        previous = self._working[at - 1] if at > 0 else None
        fresh = []
        for _ in range(max(1, count)):
            row = self._new_row(previous)
            fresh.append(row)
            previous = row
        self._working[at:at] = fresh
        self._mark_dirty()
        self._rebuild_table()
        self._refresh_strip()
        if select:
            self.table.clearSelection()
            self.table.selectRow(at)
            self.table.scrollToItem(self.table.item(at, 0))

    def _duplicate_rows(self) -> None:
        rows = self._selected_rows()
        if not rows:
            return
        copies = []
        for r in rows:
            copy = bas_model.decode_row(self._working[r])
            copy["row_id"] = schema.new_id()
            copy["values"] = dict(copy["values"])
            copy["src_start_kp"] = copy["src_end_kp"] = None
            copy["src_rpl"] = copy["rereference_flags"] = ""
            copies.append(copy)
        at = rows[-1] + 1
        self._working[at:at] = copies
        self._mark_dirty()
        self._rebuild_table()
        self._refresh_strip()

    def _remove_rows(self) -> None:
        rows = self._selected_rows()
        if not rows:
            return
        for r in reversed(rows):
            del self._working[r]
        self._mark_dirty()
        self._rebuild_table()
        self._refresh_strip()

    def _context_menu(self, pos) -> None:
        menu = QMenu(self)
        index = self.table.indexAt(pos)
        at = index.row() if index.isValid() else len(self._working)
        if index.isValid():
            row = self._working[at]
            go = menu.addAction("Go to section", lambda: self._row_activated(at, 0))
            go.setEnabled(self.dock is not None and self.model.route is not None
                          and row.get("start_kp") is not None and row.get("end_kp") is not None)
            menu.addSeparator()
        menu.addAction("Insert row above", lambda: self._insert_rows(at, 1))
        menu.addAction("Insert row below", lambda: self._insert_rows(at + 1, 1))
        menu.addAction("Duplicate row(s)", self._duplicate_rows)
        menu.addAction("Delete row(s)", self._remove_rows)
        menu.addSeparator()
        menu.addAction("Copy\tCtrl+C", self.table.copy_selection)
        menu.addAction("Paste\tCtrl+V", self.table.paste)
        menu.addAction("Fill down\tCtrl+D", self.table.fill_down)
        menu.addAction("Clear cells\tDel", self.table.clear_selection_cells)
        menu.addSeparator()
        menu.addAction("Undo cell edit\tCtrl+Z", self.table.undo)
        menu.addAction("Redo\tCtrl+Y", self.table.redo)
        column = self._column(self._specs[index.column()][1]) \
            if index.isValid() and index.column() < len(self._specs) else None
        if column is not None and column.get("kind") == bas_model.KIND_NUMBER:
            menu.addSeparator()
            places_menu = menu.addMenu(f"Decimal places — {column['label']}")
            current = bas_model.column_decimals(column)
            for places in [None] + list(range(bas_model.MAX_DECIMALS + 1)):
                action = places_menu.addAction(bas_model.decimals_label(places))
                action.setCheckable(True)
                action.setChecked(places == current)
                action.triggered.connect(
                    lambda _checked, k=column["key"], p=places:
                    self.set_column_decimals(k, p))
        qt_exec(menu, self.table.viewport().mapToGlobal(pos))

    def set_column_decimals(self, key: str, places: Optional[int]) -> None:
        """Display/export precision of one number column (saved with the
        plan's column list; stored values are unchanged)."""
        columns = [dict(c) for c in self._columns]
        for col in columns:
            if col.get("key") == key:
                if places is None:
                    col.pop("decimals", None)
                else:
                    col["decimals"] = int(places)
        columns = bas_model.normalise_columns(columns)
        if columns == self._columns:
            return
        label = next((c["label"] for c in columns if c["key"] == key), key)
        self._columns = columns
        if self._draft_base_columns is None:
            self.model.save_bas_columns(
                columns, reason=f"BAS column '{label}' decimals: "
                                f"{bas_model.decimals_label(places)}")
        self._rebuild_table()
        self._update_status()

    # -- apply / revert ----------------------------------------------------------------
    def _apply(self) -> None:
        if self._draft_base_columns is not None and self.model.bas_columns() != self._draft_base_columns:
            QMessageBox.warning(self, "BAS register", "The saved columns changed during review. "
                                "Export your draft or revert it before generating against the new columns.")
            return
        from ..profile_guides import BAS_DEPTHS
        settings = self.model.profile_guides()
        depth_keys = {(settings.get(key) or {}).get(field) for key in BAS_DEPTHS for field in ("value", "maximum")}
        blocking, issues = bas_model.validation_issues(self._working, self._columns, depth_keys)
        if blocking:
            QMessageBox.warning(self, "BAS register",
                                "Fix these before applying:\n\n" + "\n".join(blocking[:12]))
            return
        if issues:
            answer = QMessageBox.question(
                self, "BAS register",
                f"{len(issues)} note(s):\n\n" + "\n".join(issues[:10])
                + ("\n…" if len(issues) > 10 else "") + "\n\nApply anyway?")
            if answer != MESSAGE_BOX_YES:
                return
        keep = {c["key"] for c in self._columns}
        rows = [dict(r, values={k: v for k, v in r["values"].items() if k in keep}) for r in self._working]
        generated_columns = self._draft_base_columns is not None
        if self.model.save_bas(rows, columns=self._columns if generated_columns else None,
                               reason="edited in BAS tab", expected_basis=self._working_basis,
                               expected_rows=self._saved_rows,
                               expected_columns=self._draft_base_columns if generated_columns else self._columns):
            self._dirty = False
            self.refresh()

    def _revert(self) -> None:
        self._dirty = False
        self.refresh()

    # -- import / export / re-reference / columns ----------------------------------
    def _import(self) -> None:
        if not self.model.plan:
            return
        basis, saved_rows = self._working_basis, self._saved_rows
        dialog = BasImportDialog(self.model, self.dock, self)
        if qt_exec(dialog) != DIALOG_ACCEPTED:
            return
        rows = list(dialog.rows)
        columns = list(dialog.columns)
        if not dialog.replace_existing:
            rows = self._working + rows
            if self._draft_base_columns is not None:
                existing = {col["key"]: col for col in self._columns}
                for col in columns:
                    if col["key"] in existing and col != existing[col["key"]]:
                        QMessageBox.warning(self, "BAS register", "Apply the draft before importing a table "
                                            "with different definitions for the same columns.")
                        return
                    existing.setdefault(col["key"], col)
                columns = list(existing.values())
        meta = {
            "source_ref": dialog.source_ref,
            "source_rpl": dialog.kp_map.source_label
            if dialog.kp_map is not None and not dialog.kp_map.is_identity else "",
            "method": dialog.kp_map.method if dialog.kp_map is not None else "",
            "kp_map": dialog.kp_map.to_dict() if dialog.kp_map is not None else {},
            "imported_utc": schema.utc_now_iso(),
        }
        if self.model.save_bas(
                rows, columns=columns, action=change_log.ACTION_IMPORT_BAS,
                reason=f"imported {len(dialog.rows)} row(s) from {dialog.source_ref or 'file'}",
                meta_updates=meta, expected_basis=basis, expected_rows=saved_rows):
            self._dirty = False
            self.refresh()

    def _generate(self):
        from qgis.core import QgsCsException

        from ..bas_polygon_dialog import BasChangesDialog, BasPolygonDialog
        from ..bas_polygons import generate_sections
        from ..rpl_reference import plan_rpl_label

        if self.model.route is None:
            self._set_status("Select a plan with a resolved route.", "warn")
            return
        route, plan_id = self.model.route, self.model.plan_id
        params = self.model.gen_params()
        scope = params.scope if params.scope_end_kp > params.scope_start_kp else None
        lo, hi = route.start_kp_km, route.end_kp_km
        if scope is not None:
            lo, hi = max(lo, scope.start_km), min(hi, scope.end_km)
        if hi - lo <= 1e-9:
            self._set_status("The applied scope has no measurable length on this route. Review the scope on Inputs.", "warn")
            return
        extent = "Plan scope" if scope is not None else "No scope applied. Full route"
        dialog = BasPolygonDialog(self, f"{extent} · KP {lo:.3f}–{hi:.3f}", full_route=scope is None)
        saved_scope = (self.model.plan.get("scope_start_kp"), self.model.plan.get("scope_end_kp"))
        original_rows = [bas_model.decode_row(r) for r in self._working]
        original_columns = [dict(c) for c in self._columns]

        def current():
            return (self.model.route is route and self.model.plan_id == plan_id
                    and saved_scope == (self.model.plan.get("scope_start_kp"), self.model.plan.get("scope_end_kp")))

        if not dialog.tree.topLevelItemCount():
            self._set_status("Add a polygon layer to the project to generate BAS sections.", "warn")
            return
        if qt_exec(dialog) != DIALOG_ACCEPTED:
            return
        if not current():
            self._set_status("The plan route or scope changed. Generate again to review the new extent.", "warn")
            return
        progress = QProgressDialog("Intersecting polygons…", "Cancel", 0, 0, self)
        progress.setWindowModality(Qt.WindowModality.WindowModal)

        def advance(layer_name):
            progress.setLabelText(f"Intersecting {layer_name}…")
            QApplication.processEvents()
            return not progress.wasCanceled() and current()

        try:
            rows, columns = generate_sections(route, dialog.sources(), self._columns,
                                              scope, plan_rpl_label(self.model), advance)
            cancelled = progress.wasCanceled() or not current()
        except (QgsCsException, ValueError, RuntimeError) as exc:
            QMessageBox.warning(self, "Generate BAS sections", str(exc))
            return
        finally:
            progress.close()
            progress.deleteLater()
        if cancelled:
            return
        if not rows:
            self._set_status("The selected polygons cover no length of route within the plan scope.", "warn")
            return
        additions, conflicts, unchanged = bas_model.compare_polygon_rows(original_rows, rows)
        selected = []
        if conflicts:
            review = BasChangesDialog(self, original_rows, conflicts, columns, len(additions), unchanged)
            if qt_exec(review) != DIALOG_ACCEPTED:
                return
            selected = review.selected()
        if not current() or self._working != original_rows or self._columns != original_columns:
            self._set_status("The plan or BAS register changed during review. Generate again.", "warn")
            return
        if not additions and not selected:
            self._set_status(f"No changes staged. {unchanged} interval(s) already present.", "info")
            return
        staged = list(additions)
        updated = 0
        for index in selected:
            proposed, _hits, exact = conflicts[index]
            if exact is None:
                staged.append(proposed)
            else:
                row = self._working[exact]
                row["values"].update(proposed["values"])
                updated += 1
                note = proposed.get("notes")
                if note and note not in row["notes"]:
                    row["notes"] = "\n".join(filter(None, (row["notes"], note)))
        self._working.extend(staged)
        if self._draft_base_columns is None:
            self._draft_base_columns = self.model.bas_columns()
        self._columns = columns
        self._sort = None
        self._mark_dirty()
        self._rebuild_table()
        self._refresh_strip()
        self._set_status(f"Staged {len(staged)} new and {updated} "
                         f"updated intervals. {unchanged} already present. Choose Apply changes to save.", "info")

    def _export(self) -> None:
        if not self.model.plan:
            return
        default = f"{schema.sanitize_slug(self.model.plan.get('name') or 'plan')}_bas.csv"
        path, _filter = QFileDialog.getSaveFileName(
            self, "Export BAS register", default, "CSV (*.csv)")
        if not path:
            return
        try:
            with open(path, "w", encoding="utf-8-sig", newline="") as handle:
                handle.write(bas_model.rows_csv(self.model.plan, self._working,
                                                self._columns))
        except OSError as exc:
            QMessageBox.warning(self, "BAS register", f"Export failed: {exc}")
            return
        self._set_status(f"Exported {len(self._working)} row(s) to {path}.", "ok")

    def _rereference(self) -> None:
        if not self._working:
            self._set_status("There are no rows to re-reference.", "warn")
            return
        if self._dirty:
            QMessageBox.information(
                self, "BAS register",
                "Apply or revert the table edits first — re-referencing works "
                "on the saved rows.")
            return
        rows = self._selected_rows()
        targets = rows if rows else list(range(len(self._working)))
        basis, saved_rows = self._working_basis, self._saved_rows
        dialog = RereferenceDialog(self.model, self.dock,
                                   [self._working[r] for r in targets], self,
                                   mapper=bas_model.rereference_rows,
                                   title="Re-reference BAS KPs")
        if qt_exec(dialog) != DIALOG_ACCEPTED or dialog.kp_map is None:
            return
        merged = list(self._working)
        for r, row in zip(targets, dialog.units):
            merged[r] = bas_model.decode_row(row)
        meta = {
            "source_rpl": dialog.kp_map.source_label or self.model.bas_meta().get("source_rpl", ""),
            "method": dialog.kp_map.method,
            "kp_map": dialog.kp_map.to_dict(),
            "rereferenced_utc": schema.utc_now_iso(),
        }
        if self.model.save_bas(
                merged, action=change_log.ACTION_REREFERENCE_BAS,
                reason=f"re-referenced {len(targets)} row(s): "
                       f"{dialog.kp_map.diagnostics.summary()[:200]}",
                meta_updates=meta, expected_basis=basis, expected_rows=saved_rows):
            self._dirty = False
            self.refresh()

    def _edit_columns(self) -> None:
        dialog = BasColumnsDialog(self._columns, self)
        if qt_exec(dialog) != DIALOG_ACCEPTED:
            return
        if self._dirty:
            # Keep the unapplied rows; only the shape changes now, the
            # values are saved with the next Apply.
            self._columns = dialog.columns
            if self._draft_base_columns is None:
                self.model.save_bas_columns(dialog.columns, reason="BAS columns edited")
            self._rebuild_table()
            self._update_status()
            self.previewChanged.emit()
            return
        self.model.save_bas_columns(dialog.columns, reason="BAS columns edited")
