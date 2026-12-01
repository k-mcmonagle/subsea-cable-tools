"""Plan-local display choices for Workbench RPL events and fitted bodies."""
from html import escape

from qgis.PyQt.QtCore import QAbstractTableModel, QModelIndex, QSortFilterProxyModel, Qt
from qgis.PyQt.QtWidgets import (
    QAbstractItemView, QComboBox, QDialog, QDialogButtonBox, QFormLayout, QHBoxLayout, QLabel,
    QLineEdit, QPushButton, QTableView, QVBoxLayout,
)

from ..plugin_log import log_exception
from ..qgis_compat import BUTTON_BOX_CANCEL, BUTTON_BOX_OK
from ..workbench.registry_access import fit_choices
from .rpl_lane import read_fit_bodies
from .rpl_plan_import import OFFSET_TOL_M


class EventTable(QAbstractTableModel):
    columns = ("Show", "Source", "Position / assembly", "Event / body", "Classification",
               "Basis", "Plan KP", "Source KP", "Offset (m)", "Remarks")

    def __init__(self, rows, groups, overrides, parent=None):
        super().__init__(parent)
        self.rows = rows
        self.groups = groups
        self.overrides = dict(overrides)
        self.fit_id = ""

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.columns)

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if role == Qt.ItemDataRole.DisplayRole and orientation == Qt.Orientation.Horizontal:
            return self.columns[section]
        return super().headerData(section, orientation, role)

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        row, col = self.rows[index.row()], index.column()
        if role == Qt.ItemDataRole.CheckStateRole and col == 0 and row.event:
            return Qt.CheckState.Checked if row.shown(self.overrides, self.groups, self.fit_id) else Qt.CheckState.Unchecked
        if role == Qt.ItemDataRole.ToolTipRole:
            return (escape(row.event.detail).replace("\n", "<br>") if row.event else
                    "No location on the plan route. This row cannot be plotted.")
        if role == Qt.ItemDataRole.DisplayRole:
            return (("Unlocated" if not row.event else "Override" if row.key in self.overrides else "Default"),
                    row.source, row.position, row.label, row.classification, row.basis,
                    f"{row.event.kp:.3f}" if row.event else "", f"{row.stated_kp:.3f}" if row.stated_kp is not None else "",
                    f"{abs(row.offset_m):.1f}" if row.offset_m is not None else "", row.remarks)[col]
        return None

    def flags(self, index):
        flags = super().flags(index)
        if index.isValid() and index.column() == 0 and self.rows[index.row()].event:
            flags |= Qt.ItemFlag.ItemIsUserCheckable
        return flags

    def setData(self, index, value, role=Qt.ItemDataRole.EditRole):
        if not index.isValid() or index.column() or role != Qt.ItemDataRole.CheckStateRole:
            return False
        row = self.rows[index.row()]
        if row.event is None:
            return False
        self.overrides[row.key] = Qt.CheckState(value) == Qt.CheckState.Checked
        self.dataChanged.emit(index, index)
        return True


class EventReviewDialog(QDialog):
    def __init__(self, plan_model, rpl_rows, groups, config, parent=None):
        super().__init__(parent)
        self.plan_model, self.rpl_rows = plan_model, rpl_rows
        self.setWindowTitle("Review profile events and cable bodies")
        self.resize(920, 520)
        layout = QVBoxLayout(self)
        intro = QLabel("Workbench rules classify RPL events. Tick or clear a row to override the event lane "
                       "filters for this plan. A selected assembly fit supplies the default body positions.")
        intro.setWordWrap(True)
        layout.addWidget(intro)
        form = QFormLayout()
        self.fit = QComboBox()
        self.fit.addItem("Use RPL body positions", "")
        self.fit_notice = ""
        try:
            fits = fit_choices(plan_model.workbench_store, plan_model.resolved_rpl_id)
        except Exception:
            log_exception("Burial Planner: could not list assembly fits")
            fits = []
            self.fit_notice = "Assembly fits could not be listed."
        for fit_id, label in fits:
            self.fit.addItem(label, fit_id)
        chosen = config.get("fit_id") or ""
        if self.fit.findData(chosen) < 0:
            self.fit.addItem("Unavailable assembly fit", chosen)
        self.fit.setCurrentIndex(self.fit.findData(chosen))
        form.addRow("Body positions", self.fit)
        layout.addLayout(form)
        self.search = QLineEdit()
        self.search.setPlaceholderText("Filter by name, classification, position, KP or remarks")
        layout.addWidget(self.search)
        self.model = EventTable([], groups, config.get("overrides") or {}, self)
        self.proxy = QSortFilterProxyModel(self)
        self.proxy.setSourceModel(self.model)
        self.proxy.setFilterKeyColumn(-1)
        self.proxy.setFilterCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        self.search.textChanged.connect(self.proxy.setFilterFixedString)
        self.table = QTableView()
        self.table.setAlternatingRowColors(True)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.setModel(self.proxy)
        self.table.verticalHeader().hide()
        self.table.horizontalHeader().setStretchLastSection(True)
        for i, width in enumerate((90, 92, 125, 145, 115, 120, 74, 78, 76)):
            self.table.setColumnWidth(i, width)
        layout.addWidget(self.table, 1)
        actions = QHBoxLayout()
        for label, choice in (("Show selected", True), ("Hide selected", False), ("Use default for selected rows", None)):
            button = QPushButton(label)
            button.clicked.connect(lambda _checked=False, value=choice: self._set_selected(value))
            actions.addWidget(button)
        actions.addStretch(1)
        layout.addLayout(actions)
        self.status = QLabel()
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.status)
        self.buttons = QDialogButtonBox(BUTTON_BOX_OK | BUTTON_BOX_CANCEL)
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)
        self.fit.currentIndexChanged.connect(self._reload)
        self._reload()

    def _reload(self):
        fit_id = self.fit.currentData()
        extra, issue, failed = [], "", False
        if fit_id:
            try:
                extra, issue = read_fit_bodies(self.plan_model, fit_id)
            except Exception as exc:
                log_exception("Burial Planner: could not read the selected assembly fit")
                issue, failed = str(exc), True
        self.model.beginResetModel()
        self.model.rows = self.rpl_rows + extra
        self.model.fit_id = fit_id
        self.model.endResetModel()
        unlocated = sum(row.event is None for row in self.model.rows)
        offset_count = sum(row.offset_m is not None and abs(row.offset_m) > OFFSET_TOL_M for row in self.model.rows)
        messages = [f"{len(self.rpl_rows)} RPL events or remarks · {len(extra)} fitted bodies · {unlocated} unlocated."]
        if offset_count:
            messages.append(f"{offset_count} over {OFFSET_TOL_M:g} m off route. Tick individually to show.")
        keys = {row.key for row in self.model.rows}
        prefixes = ("rpl:", f"fit:{fit_id}:") if fit_id else ("rpl:",)
        unmatched = sum(key.startswith(prefixes) and key not in keys for key in self.model.overrides)
        if unmatched and not failed:
            messages.append(f"{unmatched} saved display choice(s) no longer match a source row.")
        self.status.setText(" ".join(filter(None, (*messages, issue, self.fit_notice))))
        self.buttons.button(BUTTON_BOX_OK).setEnabled(not failed)

    def _set_selected(self, choice):
        # Changing an override can remove a row from the current search.
        indexes = [self.proxy.mapToSource(i) for i in self.table.selectionModel().selectedRows()]
        for index in indexes:
            row = self.model.rows[index.row()]
            if choice is None:
                self.model.overrides.pop(row.key, None)
            elif row.event:
                self.model.overrides[row.key] = choice
            self.model.dataChanged.emit(index, index)

    def choices(self):
        return {"fit_id": self.fit.currentData(), "overrides": dict(self.model.overrides)}
