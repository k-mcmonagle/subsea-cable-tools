# -*- coding: utf-8 -*-
"""The Route Comments dock: comment set, editable table, and the selected
comment's thread (or details) beside its images.

Layout: the table runs full width on top; below it a header strip (number,
location, quick status and priority, previous / next, follow on the map)
and the review panes, side by side when the dock is wide and stacked when
it is narrow, the image pane shrinking when the comment has no image.

Storage (``store``), route references (``route_ref``), the map display
(``map_layers``), the table/thread widgets (``widgets``) and the image
panel (``pictures``) live elsewhere; this module wires them together.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import html
import json
import os
from contextlib import contextmanager
from typing import Callable, Dict, List, Optional

from qgis.core import (Qgis, QgsApplication, QgsCoordinateReferenceSystem, QgsCoordinateTransform, QgsGeometry,
                       QgsProject, QgsRectangle)
from qgis.PyQt.QtCore import (QBuffer, QByteArray, QIODevice, QItemSelection, QItemSelectionModel, QSettings, Qt,
                              QTimer, QUrl)
from qgis.PyQt.QtGui import QCursor, QDesktopServices, QIcon, QImage, QKeySequence
from qgis.PyQt.QtWidgets import (QAbstractItemView, QApplication, QColorDialog, QComboBox, QDockWidget,
                                 QFileDialog, QFrame, QHBoxLayout, QInputDialog, QLabel, QLineEdit, QMenu,
                                 QMessageBox, QPlainTextEdit, QPushButton, QScrollArea, QSizePolicy, QSplitter,
                                 QTableView, QTabWidget, QToolButton, QVBoxLayout, QWidget)

try:
    from qgis.PyQt.QtGui import QShortcut
except ImportError:  # Qt5: QShortcut is in QtWidgets
    from qgis.PyQt.QtWidgets import QShortcut

from ..plugin_log import log_exception
from ..qgis_compat import (CONTEXT_MENU_POLICY_CUSTOM, MESSAGEBOX_NO, MESSAGEBOX_YES, MESSAGE_INFO, MESSAGE_SUCCESS,
                           MESSAGE_WARNING, SELECTION_BEHAVIOR_SELECT_ROWS, SELECTION_MODE_EXTENDED,
                           TOOLBUTTON_POPUP_MODE_INSTANT, TOOLBUTTON_POPUP_MODE_MENU_BUTTON, WINDOW_HINT_CLOSE,
                           WINDOW_HINT_CUSTOMIZE, WINDOW_HINT_MIN_MAX, WINDOW_HINT_TITLE, WINDOW_TYPE_WINDOW, QAction,
                           qt_exec)
from ..project_lifecycle import project_teardown_slots
from . import map_layers, model
from .dialogs import (SETTINGS, ChoicesDialog, CommentForm, DuplicateSetDialog, EditPositionDialog, ExportDialog,
                      FieldsDialog, ImportDialog, LabelDialog, NewCommentDialog, RenumberDialog, default_author,
                      remember_author, unique_name)
from .place import CommentPlaceTool
from .preview import PositionPreview, TableKpPreview
from .pictures import MAX_PIXELS, PicturePanel, ThumbnailCache, image_size, pictures_from_mime
from .route_ref import POSITION_COLUMNS, CaptureRoute, ReferenceChecker, location_without_route
from .store import CommentStore, CommentStoreError, ConflictError, attachments_dir_for, is_register, parse_wkt
from .widgets import (COND_COLORS, EDITABLE, ID_ROLE, AdaptiveSplitter, CommentDelegate, CommentProxy,
                      CommentTableModel, ThreadView, readable_selection)

MAX_RECENT = 8
RESTORE_VISIBILITY = "subsea_cable_tools/route_comments_restore_on_open"
POLL_MS = 4000
FLOATING_KEY = f"{SETTINGS}/floating"
GEOMETRY_KEY = f"{SETTINGS}/window_geometry"
SPLIT_KEY = f"{SETTINGS}/split_table"           # table / review heights
REVIEW_SPLIT_KEY = f"{SETTINGS}/split_review"   # thread / images, side by side and stacked
FOLLOW_KEY = f"{SETTINGS}/follow_map"
WRITE_ONLY = getattr(getattr(QIODevice, "OpenModeFlag", QIODevice), "WriteOnly")


def _theme_icon(name: str) -> QIcon:
    return QgsApplication.getThemeIcon(name)


def default_register_path(project: Optional[QgsProject] = None) -> str:
    """Suggest ``<project folder>/route_comments/<project>_comments.gpkg``."""
    from ..project_storage import default_gpkg_path
    from ..workbench.schema import gpkg_folder_for, sanitize_slug

    project = project or QgsProject.instance()
    return default_gpkg_path(project.fileName(), project.title(), "route_comments", "comments",
                             gpkg_folder_for, sanitize_slug, prefer_existing=False)


def unused_register_path(path: str) -> str:
    """``path``, or ``<stem>_2.gpkg``, ``_3``… when that file or its attachments
    folder is there already (every unsaved project shares one default name)."""
    stem, ext = os.path.splitext(path)
    candidate, n = path, 1
    while os.path.exists(candidate) or os.path.exists(attachments_dir_for(candidate)):
        n += 1
        candidate = f"{stem}_{n}{ext}"
    return candidate


@contextmanager
def _busy():
    """A wait cursor while copying files or many rows."""
    QApplication.setOverrideCursor(QCursor(Qt.CursorShape.WaitCursor))
    try:
        yield
    finally:
        QApplication.restoreOverrideCursor()


def _numbers_text(numbers: List[int]) -> str:
    """``#5–#7`` for a run, else ``#2, #5, #9`` (shortened past eight)."""
    numbers = sorted(int(n) for n in numbers)
    if not numbers:
        return "nothing"
    if len(numbers) > 1 and numbers == list(range(numbers[0], numbers[-1] + 1)):
        return f"#{numbers[0]}–#{numbers[-1]}"
    text = ", ".join(f"#{n}" for n in numbers[:8])
    return text + (f" and {len(numbers) - 8} more" if len(numbers) > 8 else "")


class RouteCommentsDock(QDockWidget):
    """Route Comments: one register, one comment set at a time."""

    def __init__(self, iface, start_kp_for: Optional[Callable] = None,
                 reference_layer: Optional[Callable] = None, parent=None):
        super().__init__("Route Comments", parent or (iface.mainWindow() if iface else None))
        self.setObjectName("SubseaCableToolsRouteComments")
        self.iface = iface
        self.start_kp_for = start_kp_for
        self.reference_layer = reference_layer or (lambda: None)
        self.store: Optional[CommentStore] = None
        self.set_row: Optional[Dict] = None
        self.fields: List[model.CustomField] = []
        self.comments: List[Dict] = []
        self.by_id: Dict[str, Dict] = {}
        self.replies: Dict[str, List[Dict]] = {}
        self.checker = ReferenceChecker(start_kp_for=start_kp_for)
        self.layers = map_layers.CommentLayers()
        self.highlight = map_layers.Highlight(iface.mapCanvas()) if iface else None
        self.pick_tool = None
        self.place_tool: Optional[CommentPlaceTool] = None
        self._place_target: Optional[str] = None    # a general comment being given a location
        self._tool_before_place = None
        self._kp_preview = None
        self.current_id: Optional[str] = None
        self._loaded_version = None
        self._data_version = None
        self._dirty = False
        self._syncing = False
        self._connected_layers: List = []
        self._header_key = ""
        self._from_map = False
        self._thread_saving = False
        self._editing_position = False
        self._map_suspended = False
        self._unsaved_recent = []
        self.thumb_cache = ThumbnailCache()
        self._build_ui()
        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(POLL_MS)
        self._poll_timer.timeout.connect(self._poll)
        self._header_timer = QTimer(self)
        self._header_timer.setSingleShot(True)
        self._header_timer.setInterval(400)
        self._header_timer.timeout.connect(self._save_header)
        self.topLevelChanged.connect(self._top_level_changed)
        project = QgsProject.instance()
        project.readProject.connect(self._on_project_changed)
        project.cleared.connect(self._on_project_changed)
        project.projectSaved.connect(self._project_saved)
        project.layerTreeRoot().visibilityChanged.connect(self._tree_visibility_changed)
        project.layersWillBeRemoved.connect(self._layers_leaving)
        for signal, slot in project_teardown_slots(project, self._stop_placing):
            signal.connect(slot)
        self._project_connected = True
        self._on_project_changed()

    # ------------------------------------------------------------------ UI
    def _build_ui(self) -> None:
        body = QWidget()
        outer = QVBoxLayout(body)
        outer.setContentsMargins(4, 4, 4, 4)
        outer.setSpacing(4)

        row1 = QHBoxLayout()
        self.register_button = QToolButton()
        self.register_button.setPopupMode(TOOLBUTTON_POPUP_MODE_INSTANT)
        self.register_button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.register_button.setIcon(_theme_icon("/mGeoPackage.svg"))
        self.register_menu = QMenu(self.register_button)
        self.register_menu.aboutToShow.connect(self._fill_register_menu)
        self.register_button.setMenu(self.register_menu)
        row1.addWidget(self.register_button)
        self.set_combo = QComboBox()
        self.set_combo.setToolTip("Comment set")
        self.set_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.set_combo.setMinimumContentsLength(10)
        self.set_combo.currentIndexChanged.connect(self._on_set_changed)
        row1.addWidget(self.set_combo, 1)
        self.set_button = QToolButton()
        self.set_button.setText("Set")
        self.set_button.setToolTip("Comment set: new, duplicate, rename, delete, renumber, custom fields, statuses "
                                   "and priorities")
        self.set_button.setPopupMode(TOOLBUTTON_POPUP_MODE_INSTANT)
        set_menu = QMenu(self.set_button)
        self.act_new_set = set_menu.addAction("New set…", self.new_set)
        self.act_duplicate_set = set_menu.addAction("Duplicate set…", self.duplicate_set)
        self.act_merge_sets = set_menu.addAction("Merge with another set…", self.merge_sets)
        self.act_duplicate_set.setToolTip("A copy of this set: everything, or its statuses, priorities and custom "
                                          "fields only")
        self.act_rename_set = set_menu.addAction("Rename set…", self.rename_set)
        self.act_delete_set = set_menu.addAction("Delete set…", self.delete_set)
        set_menu.addSeparator()
        self.act_renumber = set_menu.addAction("Renumber by KP…", self.renumber_by_kp)
        self.act_renumber.setToolTip("Number the comments 1, 2, 3… in KP order (asks first)")
        set_menu.addSeparator()
        self.act_fields = set_menu.addAction("Custom fields…", self.edit_fields)
        self.act_choices = set_menu.addAction("Statuses and priorities…", self.edit_choices)
        set_menu.setToolTipsVisible(True)
        self.set_button.setMenu(set_menu)
        row1.addWidget(self.set_button)
        outer.addLayout(row1)

        row2 = QHBoxLayout()
        self.add_button = QToolButton()
        self.add_button.setPopupMode(TOOLBUTTON_POPUP_MODE_MENU_BUTTON)
        self.add_button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.act_place = QAction(_theme_icon("/mActionAdd.svg"), "Add", self)
        self.act_place.setCheckable(True)
        self.act_place.setToolTip("Add comments by clicking the map: a click puts one on the route at the nearest "
                                  "KP, Shift+click exactly where you click, a drag along the route over a KP range "
                                  "(Esc stops). The arrow has more ways to add a comment.")
        self.act_place.toggled.connect(self._toggle_place)
        self.add_button.setDefaultAction(self.act_place)
        add_menu = QMenu(self.add_button)
        place_entry = add_menu.addAction("On the map (click, Shift+click or drag along the route)")
        place_entry.triggered.connect(lambda: self.act_place.setChecked(True))
        self.act_add_kp = add_menu.addAction("At a KP…", lambda: self.add_at_kp(model.REF_ROUTE_POINT))
        self.act_add_range = add_menu.addAction("Over a KP range…", lambda: self.add_at_kp(model.REF_KP_RANGE))
        add_menu.addSeparator()
        self.act_add_general = add_menu.addAction("General comment (no location)…", self.add_general)
        self.add_button.setMenu(add_menu)
        row2.addWidget(self.add_button)
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search comments, replies, numbers (#12)…")
        self.search.setClearButtonEnabled(True)
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(200)
        self._search_timer.timeout.connect(self._apply_filter)
        self.search.textChanged.connect(lambda _t: self._search_timer.start())
        row2.addWidget(self.search, 1)
        self.filter_button = QToolButton()
        self.filter_button.setIcon(_theme_icon("/mActionFilter2.svg"))
        self.filter_button.setToolTip("Filter by status, priority, reference condition and type")
        self.filter_button.setPopupMode(TOOLBUTTON_POPUP_MODE_INSTANT)
        self.filter_menu = QMenu(self.filter_button)
        self.filter_button.setMenu(self.filter_menu)
        self._filter_actions: Dict[str, Dict[str, object]] = {}
        row2.addWidget(self.filter_button)
        self.map_button = QToolButton()
        self.map_button.setIcon(_theme_icon("/mActionShowAllLayers.svg"))
        self.map_button.setToolTip("Map: show comments, labels, highlight, pick comments on the map, zoom")
        self.map_button.setPopupMode(TOOLBUTTON_POPUP_MODE_INSTANT)
        map_menu = QMenu(self.map_button)
        self.act_show_map = map_menu.addAction("Show on map")
        self.act_show_map.setCheckable(True)
        self.act_show_map.setChecked(QSettings().value(f"{SETTINGS}/show_map", True, type=bool))
        self.act_show_map.toggled.connect(self._toggle_map)
        self.act_labels = map_menu.addAction("Labels")
        self.act_labels.setCheckable(True)
        self.act_labels.setChecked(QSettings().value(f"{SETTINGS}/labels", True, type=bool))
        self.act_labels.toggled.connect(self._toggle_labels)
        map_menu.addAction("Label contents…", self.edit_labels)
        map_menu.addAction("Highlight colour…", self.edit_highlight_color)
        map_menu.addSeparator()
        self.act_pick = map_menu.addAction(_theme_icon("/mActionIdentify.svg"), "Pick comments on the map")
        self.act_pick.setCheckable(True)
        self.act_pick.toggled.connect(self._toggle_pick)
        self.act_zoom = map_menu.addAction(_theme_icon("/mActionZoomToSelected.svg"), "Zoom to selected",
                                           self.zoom_to_selected)
        map_menu.addSeparator()
        map_menu.addAction(_theme_icon("/mActionRefresh.svg"), "Check route references now",
                           self.check_references)
        self.map_button.setMenu(map_menu)
        row2.addWidget(self.map_button)
        self.pick_button = QToolButton()
        self.pick_button.setDefaultAction(self.act_pick)
        row2.addWidget(self.pick_button)
        self.io_button = QToolButton()
        self.io_button.setIcon(_theme_icon("/mActionFileSave.svg"))
        self.io_button.setToolTip("Import or export comments (CSV / Excel)")
        self.io_button.setPopupMode(TOOLBUTTON_POPUP_MODE_INSTANT)
        io_menu = QMenu(self.io_button)
        self.act_import = io_menu.addAction("Import comments from CSV / Excel…", self.import_comments)
        self.act_export = io_menu.addAction("Export comments…", self.export_comments)
        self.io_button.setMenu(io_menu)
        row2.addWidget(self.io_button)
        outer.addLayout(row2)

        self.banner = QLabel()
        self.banner.setWordWrap(True)
        self.banner.setTextFormat(Qt.TextFormat.RichText)
        self.banner.linkActivated.connect(self._banner_link)
        self.banner.hide()
        outer.addWidget(self.banner)

        self.splitter = QSplitter(Qt.Orientation.Vertical)
        self.table_model = CommentTableModel(self)
        self.table_model.edit_handler = self._inline_edit
        self.proxy = CommentProxy(self)
        self.proxy.setSourceModel(self.table_model)
        self.table = QTableView()
        self.table.setModel(self.proxy)
        delegate = CommentDelegate(self.table_model, self.table)
        delegate.kp_edit_started.connect(self._start_kp_preview)
        delegate.kp_edit_finished.connect(self._stop_kp_preview)
        self.table.setItemDelegate(delegate)
        self.table.setSortingEnabled(True)
        self.table.sortByColumn(0, Qt.SortOrder.AscendingOrder)
        self.table.setSelectionBehavior(SELECTION_BEHAVIOR_SELECT_ROWS)
        self.table.setSelectionMode(SELECTION_MODE_EXTENDED)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.DoubleClicked
                                   | QAbstractItemView.EditTrigger.EditKeyPressed)
        self.table.setWordWrap(False)
        self.table.setAlternatingRowColors(True)
        readable_selection(self.table)
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(self.table.fontMetrics().height() + 6)
        header = self.table.horizontalHeader()
        header.setSectionsMovable(True)
        header.setStretchLastSection(False)
        header.setContextMenuPolicy(CONTEXT_MENU_POLICY_CUSTOM)
        header.customContextMenuRequested.connect(self._header_menu)
        header.sectionMoved.connect(lambda *_a: self._header_timer.start())
        header.sectionResized.connect(lambda *_a: self._header_timer.start())
        header.sortIndicatorChanged.connect(lambda *_a: self._header_timer.start())
        self.table.setContextMenuPolicy(CONTEXT_MENU_POLICY_CUSTOM)
        self.table.customContextMenuRequested.connect(self._table_menu)
        self.table.selectionModel().selectionChanged.connect(self._on_table_selection)
        self.table.doubleClicked.connect(self._on_double_click)
        self.table.setToolTip("Double-click or press F2 to edit a KP, comment or other editable field. "
                              "KP changes ask for confirmation. Double-click a ~ nearest KP to edit coordinates, "
                              "or a comment number to zoom to it.")
        self.splitter.addWidget(self.table)
        self.splitter.addWidget(self._build_review())
        self.splitter.setChildrenCollapsible(False)
        self.splitter.setStretchFactor(0, 2)
        self.splitter.setStretchFactor(1, 3)
        outer.addWidget(self.splitter, 1)

        self.status = QLabel()
        self.status.setStyleSheet("color: palette(mid);")
        outer.addWidget(self.status)
        self.setWidget(body)
        for keys, slot in (("Alt+Up", lambda: self.step(-1)), ("Alt+Down", lambda: self.step(1)),
                           (QKeySequence.StandardKey.Paste, self.paste_image)):
            # Text boxes keep Ctrl+V for text: they take the key before a shortcut.
            QShortcut(QKeySequence(keys), body, activated=slot, context=Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self._restore_splits()
        self._rebuild_filter_menu()
        self._update_enabled()

    def _build_review(self) -> QWidget:
        """The selected comment: a header strip, then its thread (or details)
        beside its images."""
        panel = QWidget()
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(0, 2, 0, 0)
        layout.setSpacing(3)

        head = QHBoxLayout()
        head.setSpacing(3)
        self.editor_title = QLabel()
        self.editor_title.setTextFormat(Qt.TextFormat.RichText)
        self.editor_title.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.editor_title.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        head.addWidget(self.editor_title, 1)
        self.quick_status = QComboBox()
        self.quick_status.setToolTip("Status (saved at once)")
        self.quick_status.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
        self.quick_status.activated.connect(lambda _i: self._quick_set("status"))
        self.quick_priority = QComboBox()
        self.quick_priority.setToolTip("Priority (saved at once)")
        self.quick_priority.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
        self.quick_priority.activated.connect(lambda _i: self._quick_set("priority"))
        head.addWidget(self.quick_status)
        head.addWidget(self.quick_priority)
        self.prev_button = QToolButton()
        self.prev_button.setArrowType(Qt.ArrowType.UpArrow)
        self.prev_button.setAutoRaise(True)
        self.prev_button.setToolTip("Previous comment in the table (Alt+Up)")
        self.prev_button.clicked.connect(lambda: self.step(-1))
        self.next_button = QToolButton()
        self.next_button.setArrowType(Qt.ArrowType.DownArrow)
        self.next_button.setAutoRaise(True)
        self.next_button.setToolTip("Next comment in the table (Alt+Down)")
        self.next_button.clicked.connect(lambda: self.step(1))
        self.follow_button = QToolButton()
        self.follow_button.setIcon(_theme_icon("/mActionPanToSelected.svg"))
        self.follow_button.setAutoRaise(True)
        self.follow_button.setCheckable(True)
        self.follow_button.setChecked(QSettings().value(FOLLOW_KEY, False, type=bool))
        self.follow_button.setToolTip("Follow on the map: pan to each comment you select here, when it is "
                                      "out of view")
        self.follow_button.toggled.connect(lambda on: QSettings().setValue(FOLLOW_KEY, bool(on)))
        for button in (self.prev_button, self.next_button, self.follow_button):
            head.addWidget(button)
        layout.addLayout(head)
        self.condition_label = QLabel()
        self.condition_label.setWordWrap(True)
        self.condition_label.hide()
        layout.addWidget(self.condition_label)

        self.review_split = AdaptiveSplitter()
        self.tabs = QTabWidget()
        self.tabs.setDocumentMode(True)
        self.review_split.addWidget(self.tabs)
        self.pictures = PicturePanel(self.thumb_cache)
        self.pictures.add_requested.connect(self.add_images)
        self.pictures.paste_requested.connect(self.paste_image)
        self.pictures.files_dropped.connect(self.add_image_files)
        self.pictures.image_dropped.connect(self.add_image_data)
        self.pictures.remove_requested.connect(self.remove_image)
        self.pictures.map_image_changed.connect(self.set_map_image)
        self.pictures.open_requested.connect(self._open_file)
        self.review_split.addWidget(self.pictures)
        layout.addWidget(self.review_split, 1)

        # Thread: the comment and its replies, and the reply box.
        thread = QWidget()
        thread_layout = QVBoxLayout(thread)
        thread_layout.setContentsMargins(2, 4, 2, 2)
        self.thread = ThreadView()
        self.thread.delete_requested.connect(self.delete_reply)
        self.thread.reply_edited.connect(self._save_thread_edit)
        self.thread.comment_edited.connect(lambda text: self._save_thread_edit(None, text))
        self.thread.comment_delete_requested.connect(self.delete_selected)
        thread_layout.addWidget(self.thread, 1)
        composer = QHBoxLayout()
        self.reply_text = QPlainTextEdit()
        self.reply_text.setPlaceholderText("Write a reply… (Ctrl+Enter sends)")
        self.reply_text.setTabChangesFocus(True)
        self.reply_text.setMaximumHeight(self.reply_text.fontMetrics().lineSpacing() * 3 + 14)
        for keys in ("Ctrl+Return", "Ctrl+Enter"):
            QShortcut(QKeySequence(keys), self.reply_text, activated=self.add_reply,
                      context=Qt.ShortcutContext.WidgetShortcut)
        self.reply_button = QPushButton("Send")
        self.reply_button.clicked.connect(lambda: self.add_reply())
        self.close_button = QPushButton("Send && close")
        self.close_button.clicked.connect(self.send_and_toggle)
        send = QVBoxLayout()
        send.setSpacing(2)
        send.addWidget(self.reply_button)
        send.addWidget(self.close_button)
        composer.addWidget(self.reply_text, 1)
        composer.addLayout(send)
        thread_layout.addLayout(composer)
        self.tabs.addTab(thread, "Thread")

        # Details: every field of the comment (status and priority are in the header).
        details = QScrollArea()
        details.setWidgetResizable(True)
        details.setFrameShape(QFrame.Shape.NoFrame)
        inner = QWidget()
        form_layout = QVBoxLayout(inner)
        form_layout.setContentsMargins(2, 4, 2, 0)
        self.form = CommentForm(inner, text_lines=3, show_state=False)
        self.form.changed.connect(self._on_form_changed)
        self.coordinates = QLabel()
        self.coordinates.setTextFormat(Qt.TextFormat.PlainText)
        self.coordinates.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse |
                                                 Qt.TextInteractionFlag.TextSelectableByKeyboard)
        self.coordinates.setWordWrap(True)
        form_layout.addWidget(self.coordinates)
        self.position_button = QPushButton("Edit position…")
        self.position_button.setToolTip("Change the KP, KP range or map coordinates and update the map")
        self.position_button.clicked.connect(self.edit_position)
        form_layout.addWidget(self.position_button)
        form_layout.addWidget(self.form)
        buttons = QHBoxLayout()
        self.save_button = QPushButton("Save")
        self.save_button.setToolTip("Save changes to this comment (Ctrl+S)")
        self.save_button.clicked.connect(self.save_current)
        QShortcut(QKeySequence("Ctrl+S"), inner, activated=self.save_current,
                  context=Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self.revert_button = QPushButton("Revert")
        self.revert_button.clicked.connect(self.revert_current)
        self.delete_button = QPushButton("Delete…")
        self.delete_button.clicked.connect(self.delete_selected)
        buttons.addWidget(self.save_button)
        buttons.addWidget(self.revert_button)
        buttons.addStretch(1)
        buttons.addWidget(self.delete_button)
        form_layout.addLayout(buttons)
        self.info = QLabel()
        self.info.setWordWrap(True)
        self.info.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.info.setStyleSheet("color: palette(mid);")
        form_layout.addWidget(self.info)
        form_layout.addStretch(1)
        details.setWidget(inner)
        self.tabs.addTab(details, "Details")
        self.editor_panel = panel
        return panel

    def _restore_splits(self) -> None:
        sizes = QSettings().value(SPLIT_KEY)
        try:
            sizes = [int(v) for v in (sizes or [])]
        except (TypeError, ValueError):
            sizes = []
        if len(sizes) == 2 and all(v > 0 for v in sizes):
            self.splitter.setSizes(sizes)
        else:
            self.splitter.setSizes([240, 480])
        try:
            state = json.loads(str(QSettings().value(REVIEW_SPLIT_KEY, "") or "{}"))
        except ValueError:
            state = {}
        self.review_split.restore(state)

    def _save_splits(self) -> None:
        sizes = self.splitter.sizes()
        if len(sizes) == 2 and all(v > 0 for v in sizes):
            QSettings().setValue(SPLIT_KEY, sizes)
        QSettings().setValue(REVIEW_SPLIT_KEY, json.dumps(self.review_split.state()))

    # ------------------------------------------------------------------ window
    def apply_saved_window_mode(self) -> None:
        """Float as a normal window (with minimise/maximise) if it was floating last time."""
        if QSettings().value(FLOATING_KEY, False, type=bool) and not self.isFloating():
            self.setFloating(True)

    def _top_level_changed(self, floating: bool) -> None:
        QSettings().setValue(FLOATING_KEY, bool(floating))
        if floating:
            self.setWindowFlags(WINDOW_TYPE_WINDOW | WINDOW_HINT_CUSTOMIZE | WINDOW_HINT_TITLE
                                | WINDOW_HINT_MIN_MAX | WINDOW_HINT_CLOSE)
            self.show()
            geometry = QSettings().value(GEOMETRY_KEY)
            restored = False
            if geometry is not None:
                try:
                    restored = bool(self.restoreGeometry(geometry))
                except TypeError:
                    restored = False
            if not restored:
                self.resize(900, 700)

    def _save_window_state(self) -> None:
        if self.isFloating():
            QSettings().setValue(GEOMETRY_KEY, self.saveGeometry())
        self._save_splits()

    # ------------------------------------------------------------------ register
    def _message(self, text: str, level=MESSAGE_INFO, duration: int = 4) -> None:
        try:
            self.iface.messageBar().pushMessage("Route Comments", text, level=level, duration=duration)
        except Exception:  # noqa: BLE001 - no message bar (tests)
            pass

    def _error(self, title: str, exc: BaseException) -> None:
        QMessageBox.warning(self, f"Route Comments — {title}", str(exc))

    def _recent_key(self):
        filename = QgsProject.instance().fileName()
        if not filename:
            return None
        identity = os.path.normcase(os.path.normpath(filename))
        digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()
        return f"{SETTINGS}/project_recent/{digest}"

    def _recent(self) -> List[str]:
        key = self._recent_key()
        if key is None:
            return list(self._unsaved_recent)
        paths = QSettings().value(key, []) or []
        return [paths] if isinstance(paths, str) else list(paths)

    def _remember(self, path: str) -> None:
        recent = [p for p in self._recent() if os.path.normcase(p) != os.path.normcase(path)]
        paths = [path] + recent[: MAX_RECENT - 1]
        key = self._recent_key()
        if key is None:
            self._unsaved_recent = paths
        else:
            QSettings().setValue(key, paths)

    def _project_saved(self):
        if self._recent_key() is not None:
            for path in reversed(self._unsaved_recent):
                self._remember(path)
            self._unsaved_recent = []
            if self.store is not None:
                self._remember(self.store.path)

    @staticmethod
    def _clear_menu(menu) -> None:
        """Clear ``menu`` and delete its submenus (``clear()`` keeps them)."""
        for sub in menu.findChildren(QMenu):
            if sub.parent() is menu:
                sub.deleteLater()
        menu.clear()

    def _fill_register_menu(self) -> None:
        menu = self.register_menu
        self._clear_menu(menu)
        menu.addAction("New register…", self.new_register)
        duplicate = menu.addAction("Duplicate register…", self.duplicate_register)
        duplicate.setEnabled(self.store is not None)
        duplicate.setToolTip("Save a copy of this register, with its images, under a new name")
        menu.addAction("Open register…", lambda: self.open_register())
        recent = [p for p in self._recent()
                  if not self.store or os.path.normcase(p) != os.path.normcase(self.store.path)]
        if recent:
            sub = menu.addMenu("Recent registers")
            for path in recent:
                action = sub.addAction(os.path.basename(path), lambda _checked=False, p=path: self.open_register(p))
                action.setToolTip(path)
                action.setEnabled(os.path.isfile(path))
            sub.setToolTipsVisible(True)
        if self.store is not None:
            menu.addSeparator()
            menu.addAction("Show register folder", self._show_folder)
            menu.addAction("Close register", self.close_register)
        menu.setToolTipsVisible(True)

    def _show_folder(self) -> None:
        if self.store is not None:
            QDesktopServices.openUrl(QUrl.fromLocalFile(os.path.dirname(self.store.path)))

    def new_register(self) -> bool:
        suggested = unused_register_path(default_register_path())
        try:
            os.makedirs(os.path.dirname(os.path.abspath(suggested)), exist_ok=True)
        except OSError:
            pass
        while True:
            # The dialog never confirms an overwrite: a register is never
            # replaced (other projects may use it), picking one is asked below.
            path, _f = QFileDialog.getSaveFileName(self, "New comment register", suggested, "GeoPackage (*.gpkg)",
                                                   options=QFileDialog.Option.DontConfirmOverwrite)
            if not path:
                return False
            if not path.lower().endswith(".gpkg"):
                path += ".gpkg"
            existing = is_register(path)
            if not existing:
                break
            choice = self._ask_existing_register(path)
            if choice == "open":
                break
            if choice != "rename":
                return False
            suggested = unused_register_path(path)
        try:
            store = CommentStore(path).open() if existing else CommentStore.create(path)
        except CommentStoreError as exc:
            self._error("New register", exc)
            return False
        self._use_store(store)
        return True

    def duplicate_register(self) -> Optional[str]:
        """Save a copy of the register (with its images) under a new name, then
        offer to use the copy in this project. Returns the copy's path."""
        if self.store is None or not self._confirm_leave():
            return None
        store = self.store
        suggested = unused_register_path(os.path.join(os.path.dirname(store.path), f"{store.name}_copy.gpkg"))
        while True:
            path, _f = QFileDialog.getSaveFileName(self, "Duplicate comment register", suggested,
                                                   "GeoPackage (*.gpkg)",
                                                   options=QFileDialog.Option.DontConfirmOverwrite)
            if not path:
                return None
            if not path.lower().endswith(".gpkg"):
                path += ".gpkg"
            if not (os.path.exists(path) or os.path.exists(attachments_dir_for(path))):
                break
            QMessageBox.information(self, "Duplicate comment register", f"{os.path.basename(path)} (or its "
                                    "attachments folder) is already there, and a register is never overwritten. "
                                    "Choose another name.")
            suggested = unused_register_path(path)
        try:
            with _busy():
                info = store.save_copy(path)
        except CommentStoreError as exc:
            self._error("Duplicate register", exc)
            return None
        missing = f" ({info['missing']} image file(s) were missing and are not in the copy)" if info["missing"] else ""
        box = QMessageBox(QMessageBox.Icon.Question, "Duplicate comment register",
                          f"Saved a copy of {os.path.basename(store.path)} as {os.path.basename(info['path'])}, with "
                          f"{info['images']} image file(s){missing}.\n\nUse the copy in this project? Its comment "
                          "layers are then pointed at the copy; the original is not changed.", parent=self)
        use = box.addButton("Use the copy", QMessageBox.ButtonRole.AcceptRole)
        box.addButton("Keep the original", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(use)
        qt_exec(box)
        if box.clickedButton() is use:
            self.open_register(info["path"])
        else:
            self._remember(info["path"])
            self._remember(store.path)
            self._message(f"Copy saved: {info['path']} (Register ▸ Recent registers opens it).", MESSAGE_SUCCESS, 6)
        return info["path"]

    def _ask_existing_register(self, path: str) -> str:
        """``"open"``, ``"rename"`` or ``""`` (cancel) for an existing register picked as a new one."""
        box = QMessageBox(QMessageBox.Icon.Question, "New comment register",
                          f"{os.path.basename(path)} is already a comment register, with its own comments. "
                          "A register is never overwritten.", parent=self)
        rename = box.addButton("Choose another name…", QMessageBox.ButtonRole.AcceptRole)
        existing = box.addButton("Open it", QMessageBox.ButtonRole.ActionRole)
        box.addButton(QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(rename)
        qt_exec(box)
        if box.clickedButton() is rename:
            return "rename"
        return "open" if box.clickedButton() is existing else ""

    def open_register(self, path: Optional[str] = None) -> bool:
        if not path:
            start = os.path.dirname(self.store.path) if self.store else os.path.dirname(default_register_path())
            path, _f = QFileDialog.getOpenFileName(self, "Open comment register", start, "GeoPackage (*.gpkg)")
            if not path:
                return False
        try:
            store = CommentStore(path).open()
        except CommentStoreError as exc:
            self._error("Open register", exc)
            return False
        from ..project_storage import repair_project_layers, stored_project_path
        project = QgsProject.instance()
        repair_project_layers(project, stored_project_path(project, "route_comments_register"), path)
        self._use_store(store)
        return True

    def close_register(self) -> None:
        if not self._confirm_leave():
            return
        self._disconnect_layers()
        self.layers.remove()
        if self.store is not None:
            self.store.close()
        self.store = None
        self.thumb_cache.clear()
        map_layers.set_project_register("", "")
        self._reload_sets()

    def _use_store(self, store: CommentStore, set_id: str = "") -> None:
        if self.store is not None and os.path.normcase(self.store.path) != os.path.normcase(store.path):
            self.store.close()
            self.thumb_cache.clear()
        self.store = store
        self._remember(store.path)
        self.checker.clear()
        self._reload_sets(set_id)

    def _on_project_changed(self, *_args) -> None:
        """Open the register the project names (or none)."""
        self._unsaved_recent = []
        self._stop_placing()
        self.act_pick.setChecked(False)
        self._close_previews()
        self._disconnect_layers()
        path, set_id = map_layers.project_register()
        self.current_id = None
        self._dirty = False
        self.checker.clear()
        self.thumb_cache.clear()
        if path and not is_register(path):
            path = self.layers.register_path() or path
        problem = ""
        if path and is_register(path):
            try:
                self._use_store(CommentStore(path).open(), set_id)
                return
            except CommentStoreError as exc:
                log_exception("Route Comments: the project's comment register could not be opened")
                problem = str(exc)
        if self.store is not None:
            self.store.close()
        self.store = None
        self._reload_sets()
        if problem:
            self._show_banner(html.escape(problem))
        elif path:
            self._show_banner(f"This project's comment register was not found: {html.escape(path)}. "
                              "<a href='open'>Open register…</a> (the comment layers will be pointed at it)")

    def ensure_register(self) -> bool:
        """A register is open, or the user creates/opens one now."""
        if self.store is not None and self.set_row is not None:
            return True
        if self.store is None:
            box = QMessageBox(QMessageBox.Icon.Question, "Route Comments",
                              "Comments are kept in a comment register (a GeoPackage you choose, with an "
                              "attachments folder beside it). Create a new register or open an existing one?",
                              parent=self)
            new = box.addButton("New register…", QMessageBox.ButtonRole.AcceptRole)
            existing = box.addButton("Open register…", QMessageBox.ButtonRole.ActionRole)
            box.addButton(QMessageBox.StandardButton.Cancel)
            qt_exec(box)
            if box.clickedButton() is new:
                self.new_register()
            elif box.clickedButton() is existing:
                self.open_register()
        if self.store is not None and self.set_row is None:
            try:
                self.store.create_set("Comments")
            except CommentStoreError as exc:
                self._error("New set", exc)
                return False
            self._reload_sets()
        return self.store is not None and self.set_row is not None

    # ------------------------------------------------------------------ sets
    def _reload_sets(self, select_id: str = "") -> None:
        current = select_id or (self.set_row or {}).get("set_id") or ""
        if not current:
            current = map_layers.project_register()[1]
        sets = []
        if self.store is not None:
            try:
                sets = self.store.list_sets()
            except CommentStoreError as exc:
                self._error("Comment sets", exc)
        self.set_combo.blockSignals(True)
        self.set_combo.clear()
        for row in sets:
            self.set_combo.addItem(row["name"], row["set_id"])
        index = max(0, self.set_combo.findData(current)) if sets else -1
        self.set_combo.setCurrentIndex(index)
        self.set_combo.blockSignals(False)
        self.register_button.setText(self.store.name if self.store else "No register")
        self.register_button.setToolTip(self.store.path if self.store else
                                        "Choose or create a comment register (a GeoPackage)")
        self._on_set_changed()

    def _on_set_changed(self, *_args) -> None:
        set_id = self.set_combo.currentData()
        self.set_row = self.store.get_set(set_id) if (self.store is not None and set_id) else None
        if self.store is not None:
            map_layers.set_project_register(self.store.path, set_id or "")
        self.fields = self.store.list_fields(set_id) if self.set_row else []
        self.form.set_choices(self.statuses(), self.priorities())
        self.form.set_fields(self.fields)
        self.current_id = None
        self._dirty = False
        self._rebuild_filter_menu()
        self.reload(keep_selection=False)
        self._update_enabled()
        if self.store is None:
            self._show_banner("No comment register is open. <a href='new'>New register…</a> or "
                              "<a href='open'>Open register…</a> Add comments with Add, or from the KP Mouse "
                              "Tool's right-click menu.")
        else:
            self._show_banner("This register's image folder is missing. Move its _attachments folder beside "
                              "the GeoPackage as well." if self.store.attachments_folder_missing() else "")

    def statuses(self) -> List[str]:
        return model.status_names(CommentStore.statuses_of(self.set_row))

    def priorities(self) -> List[str]:
        return CommentStore.priorities_of(self.set_row)

    def new_set(self) -> None:
        if self.store is None and not self.ensure_register():
            return
        name, ok = QInputDialog.getText(self, "New comment set", "Name")
        if not ok or not name.strip():
            return
        try:
            row = self.store.create_set(name.strip())
        except CommentStoreError as exc:
            self._error("New set", exc)
            return
        self._reload_sets(row["set_id"])

    def duplicate_set(self) -> Optional[Dict]:
        """Copy the current set (everything, or its set-up only) and show the copy."""
        if self.set_row is None or self.store is None or not self._confirm_leave():
            return None
        source = self.set_row
        try:
            names = [s["name"] for s in self.store.list_sets()]
        except CommentStoreError as exc:
            self._error("Duplicate set", exc)
            return None
        images = sum(int(c.get("attachment_count") or 0) for c in self.comments)
        dialog = DuplicateSetDialog(self, source["name"], names, len(self.comments), images)
        if not qt_exec(dialog):
            return None
        choice = dialog.choices()
        try:
            with _busy():
                new, info = self.store.duplicate_set(source["set_id"], choice["name"], comments=choice["comments"],
                                                     replies=choice["replies"], images=choice["images"])
        except CommentStoreError as exc:
            self._error("Duplicate set", exc)
            return None
        self._reload_sets(new["set_id"])
        missing = (f" {len(info['missing_images'])} image file(s) were missing and were not copied."
                   if info.get("missing_images") else "")
        self._show_banner(f"'{html.escape(source['name'])}' duplicated as '{html.escape(new['name'])}'.{missing} "
                          f"<a href='set:{source['set_id']}'>Back to '{html.escape(source['name'])}'</a>")
        return new

    def merge_sets(self) -> None:
        if self.store is None or not self.set_row or not self._confirm_leave():
            return
        try:
            others = [row for row in self.store.list_sets() if row["set_id"] != self.set_row["set_id"]]
            if not others:
                return
            selected, ok = QInputDialog.getItem(
                self, "Merge comment sets", f"Combine '{self.set_row['name']}' with which set?",
                [row["name"] for row in others], 0, False)
            if not ok:
                return
            other = next(row for row in others if row["name"] == selected)
            name, ok = QInputDialog.getText(
                self, "Merge comment sets", "Name for the new combined set. Both originals are kept. "
                "All comments, replies and images are copied, with new IDs and consecutive comment numbers.",
                text=unique_name("Merged comments", [self.set_row["name"]] + [row["name"] for row in others]))
            if not ok or not name.strip():
                return
            with _busy():
                merged = self.store.merge_sets(self.set_row["set_id"], other["set_id"], name)
        except CommentStoreError as exc:
            self._error("Merge comment sets", exc)
            return
        self._reload_sets(merged["set_id"])

    def renumber_by_kp(self) -> bool:
        """Number the set's comments 1, 2, 3… in KP order, after a preview and confirmation."""
        if self.set_row is None or self.store is None or not self._confirm_leave():
            return False
        plan = model.renumber_plan(self.comments)
        if all(old == new for _c, old, new in plan):
            QMessageBox.information(self, "Renumber by KP", "The comments are already numbered in KP order.")
            return False
        dialog = RenumberDialog(self, self.set_row["name"], plan)
        if not qt_exec(dialog):
            return False
        keep = dialog.keep_previous()
        try:
            result = self.store.renumber_by_kp(self.set_row["set_id"], keep_previous=keep)
        except CommentStoreError as exc:
            self._error("Renumber by KP", exc)
            return False
        self._reload_sets(self.set_row["set_id"])
        if keep:
            self._show_column(f"cf:{next((f.field_id for f in self.fields if f.name == model.PREVIOUS_NUMBER_FIELD), '')}")
        changed = sum(1 for _i, old, new in result if old != new)
        self._message(f"Renumbered {changed} comment(s) in KP order"
                      + (f"; their previous numbers are in '{model.PREVIOUS_NUMBER_FIELD}'." if keep else "."),
                      MESSAGE_SUCCESS, 6)
        return True

    def _show_column(self, key: str) -> None:
        keys = self.table_model.column_keys()
        if key in keys:
            self._set_column_shown(keys.index(key), True)

    def rename_set(self) -> None:
        if self.set_row is None:
            return
        name, ok = QInputDialog.getText(self, "Rename comment set", "Name", text=self.set_row["name"])
        if not ok or not name.strip():
            return
        try:
            self.store.update_set(self.set_row["set_id"], name=name.strip())
        except CommentStoreError as exc:
            self._error("Rename set", exc)
            return
        self._reload_sets(self.set_row["set_id"])

    def delete_set(self) -> None:
        if self.set_row is None:
            return
        answer = QMessageBox.question(
            self, "Delete comment set",
            f"Delete the set '{self.set_row['name']}' with its {len(self.comments)} comment(s), their replies "
            "and images? This cannot be undone.", MESSAGEBOX_YES | MESSAGEBOX_NO, MESSAGEBOX_NO)
        if answer != MESSAGEBOX_YES:
            return
        try:
            self.store.delete_set(self.set_row["set_id"])
        except CommentStoreError as exc:
            self._error("Delete set", exc)
            return
        self.set_row = None
        self._reload_sets()
        if self.set_row is None:   # that was the last set: nothing left to show
            self._refresh_map(remove=True)

    def edit_fields(self) -> None:
        if self.set_row is None:
            return
        dialog = FieldsDialog(self, self.set_row["name"], self.fields)
        if not qt_exec(dialog):
            return
        try:
            self.store.save_fields(self.set_row["set_id"], dialog.result_fields())
        except CommentStoreError as exc:
            self._error("Custom fields", exc)
            return
        self._reload_sets(self.set_row["set_id"])

    def edit_choices(self) -> None:
        if self.set_row is None:
            return
        dialog = ChoicesDialog(self, self.set_row["name"], CommentStore.statuses_of(self.set_row), self.priorities())
        if not qt_exec(dialog):
            return
        statuses, priorities = dialog.result_choices()
        try:
            self.store.update_set(self.set_row["set_id"], statuses=statuses, priorities=priorities)
        except CommentStoreError as exc:
            self._error("Statuses and priorities", exc)
            return
        self._reload_sets(self.set_row["set_id"])

    # ------------------------------------------------------------------ data
    def reload(self, keep_selection: bool = True) -> None:
        """Read the set from the register, re-check references, refresh table and map."""
        self._stop_kp_preview()
        selected = self.selected_ids() if keep_selection else []
        self.comments, self.replies = [], {}
        if self.store is not None and self.set_row is not None:
            try:
                self.comments = self.store.list_comments(self.set_row["set_id"])
                self.replies = self.store.replies_by_comment(self.set_row["set_id"])
                self._data_version = self.store.data_version()
            except CommentStoreError as exc:
                self._error("Read", exc)
        self.by_id = {c["comment_id"]: c for c in self.comments}
        conditions = self.checker.check_all(self.comments)
        closed = model.closed_statuses(CommentStore.statuses_of(self.set_row))
        self.proxy.blobs = {c["comment_id"]: model.search_blob(c, self.fields, self.replies.get(c["comment_id"], ()))
                            for c in self.comments}
        self.table_model.reset(self.comments, self.fields, conditions, closed, self.statuses(), self.priorities())
        self._configure_header()
        self._refresh_map()
        self._select_ids([cid for cid in selected if cid in self.by_id], scroll=False)
        if self.current_id not in self.by_id:
            self.current_id = None
        self._show_comment(self.current_id if len(self.selected_ids()) == 1 else None)
        self._update_status()

    def check_references(self) -> None:
        self.checker.clear()
        self.reload()
        attention = sum(1 for c in self.comments if self.table_model.condition(c) in model.ATTENTION_CONDITIONS)
        self._message(f"Route references checked: {attention} comment(s) need attention." if attention else
                      "Route references checked: all unchanged.")

    def _refresh_map(self, remove: bool = False) -> None:
        """Show the current set on the map.

        The comment layers belong to the (often shared) project, so they are
        taken out only when ``remove`` (the user hid them or deleted the
        last set), never because this user keeps the map off, has no
        register open or cannot reach it (another drive mapping, no access,
        a newer plugin version's register).
        """
        if self._map_suspended or not self.act_show_map.isChecked() or self.set_row is None or self.store is None:
            self._disconnect_layers()
            if remove:
                self.layers.remove()
            if self.highlight:
                self.highlight.clear()
            return
        attention = [c["comment_id"] for c in self.comments
                     if self.table_model.condition(c) in model.ATTENTION_CONDITIONS]
        self.layers.show(self.store.path, self.set_row["set_id"], self.set_row["name"], self.table_model.closed,
                         attention, labels_on=self.act_labels.isChecked())
        self._connect_layers()

    def _connect_layers(self) -> None:
        current = self.layers.layers()
        if [id(x) for x in current] == [id(x) for x in self._connected_layers]:
            return
        self._disconnect_layers()
        for layer in current:
            layer.selectionChanged.connect(self._on_layer_selection)
            layer.willBeDeleted.connect(self._disconnect_layers)
        self._connected_layers = current

    def _disconnect_layers(self, *_args) -> None:
        for layer in self._connected_layers:
            try:
                layer.selectionChanged.disconnect(self._on_layer_selection)
                layer.willBeDeleted.disconnect(self._disconnect_layers)
            except (TypeError, RuntimeError):
                pass
        self._connected_layers = []

    def _toggle_map(self, on: bool) -> None:
        QSettings().setValue(f"{SETTINGS}/show_map", bool(on))
        if not on:
            self._close_previews()
            self._stop_placing()
            self.act_pick.setChecked(False)
        self._refresh_map(remove=not on)
        self._update_highlight()

    def _layers_leaving(self, layer_ids):
        if any(layer.id() in layer_ids for layer in self._connected_layers):
            self._close_previews()
            if self.highlight is not None:
                self.highlight.clear()

    def _tree_visibility_changed(self, node):
        if self._map_suspended and node.customProperty(RESTORE_VISIBILITY, False):
            node.removeCustomProperty(RESTORE_VISIBILITY)
        if self._kp_preview is not None and not self._comment_layer_visible(self._kp_preview.comment):
            self._stop_kp_preview()
        self._update_highlight()

    @staticmethod
    def _layer_kind(comment):
        return "ranges" if str(comment.get("wkt") or "").upper().startswith("LINESTRING") else "points"

    def _comment_layer_visible(self, comment):
        kind = self._layer_kind(comment)
        return (self.act_show_map.isChecked() and
                any(layer.customProperty(map_layers.LAYER_PROP) == kind for layer in self.layers.visible_layers()))

    def _update_highlight(self):
        if self.highlight is None:
            return
        if self._map_suspended or not self.isVisible() or not self.act_show_map.isChecked():
            self.highlight.clear()
            return
        kinds = {layer.customProperty(map_layers.LAYER_PROP) for layer in self.layers.visible_layers()}
        wkts = []
        for cid in self.selected_ids()[:200]:
            comment = self.by_id.get(cid, {})
            if self._layer_kind(comment) in kinds and comment.get("wkt"):
                wkts.append(comment["wkt"])
        self.highlight.show(wkts)

    def _toggle_labels(self, on: bool) -> None:
        QSettings().setValue(f"{SETTINGS}/labels", bool(on))
        self.layers.set_labels(on)

    def edit_labels(self) -> None:
        if self.set_row is None:
            return
        if not self.act_show_map.isChecked():
            self.act_show_map.setChecked(True)
        points = self.layers.find("points")
        dialog = LabelDialog(self, map_layers.label_settings_of(points), points)
        if qt_exec(dialog):
            self.act_labels.setChecked(True)
            map_layers.apply_labels(self.layers.layers(), dialog.result_settings(), True)

    def edit_highlight_color(self) -> None:
        color = QColorDialog.getColor(map_layers.highlight_color(), self, "Highlight colour")
        if color.isValid():
            QSettings().setValue(map_layers.HIGHLIGHT_KEY, color.name())
            self._after_selection(sync_map=False)

    # ------------------------------------------------------------------ table
    def _configure_header(self) -> None:
        keys = self.table_model.column_keys()
        digest = hashlib.sha1("\x1f".join(keys).encode("utf-8")).hexdigest()[:12]
        key = f"{SETTINGS}/header_{digest}"
        if key == self._header_key:
            return
        self._header_key = key
        header = self.table.horizontalHeader()
        header.blockSignals(True)
        try:
            state = QSettings().value(key)
            restored = False
            if state is not None:
                try:
                    restored = bool(header.restoreState(state))
                except (TypeError, ValueError):
                    restored = False
            if not restored:
                self._default_columns()
        finally:
            header.blockSignals(False)
        self.table.sortByColumn(header.sortIndicatorSection(), header.sortIndicatorOrder())

    def _default_columns(self) -> None:
        header = self.table.horizontalHeader()
        for logical, (key, _label, shown) in enumerate(self.table_model.columns):
            header.moveSection(header.visualIndex(logical), logical)
            self.table.setColumnHidden(logical, not shown)
            width = {"ref": 46, "status": 82, "priority": 66, "kp": 104, "text": 230, "author": 80,
                     "date": 82, "condition": 108, "replies": 56}.get(key, 90)
            self.table.setColumnWidth(logical, width)
        header.setSortIndicator(0, Qt.SortOrder.AscendingOrder)

    def _save_header(self) -> None:
        if self._header_key:
            QSettings().setValue(self._header_key, self.table.horizontalHeader().saveState())

    def _header_menu(self, pos) -> None:
        menu = QMenu(self)
        for logical, (_key, label, _shown) in enumerate(self.table_model.columns):
            action = menu.addAction(label)
            action.setCheckable(True)
            action.setChecked(not self.table.isColumnHidden(logical))
            action.toggled.connect(lambda on, c=logical: self._set_column_shown(c, on))
        menu.addSeparator()
        menu.addAction("Reset columns", self._reset_columns)
        qt_exec(menu, self.table.horizontalHeader().mapToGlobal(pos))
        menu.deleteLater()

    def _set_column_shown(self, logical: int, on: bool) -> None:
        self.table.setColumnHidden(logical, not on)
        if on and self.table.columnWidth(logical) < 20:
            self.table.setColumnWidth(logical, 90)
        self._save_header()

    def _reset_columns(self) -> None:
        self._default_columns()
        self._save_header()

    def selected_ids(self) -> List[str]:
        rows = self.table.selectionModel().selectedRows() if self.table.selectionModel() else []
        return [self.proxy.data(index, ID_ROLE) for index in rows]

    def visible_ids(self) -> List[str]:
        return [self.proxy.data(self.proxy.index(row, 0), ID_ROLE) for row in range(self.proxy.rowCount())]

    def show_comment(self, comment_id: str) -> bool:
        """Select a comment (another tool asked); False when it is not in the set shown."""
        if comment_id not in self.by_id:
            self.reload()
        if comment_id not in self.by_id:
            return False
        self._select_ids([comment_id])
        return True

    def _select_ids(self, ids: List[str], scroll: bool = True) -> None:
        selection = QItemSelection()
        first = None
        for cid in ids:
            row = self.table_model.row_of(cid)
            if row < 0:
                continue
            index = self.proxy.mapFromSource(self.table_model.index(row, 0))
            if not index.isValid():
                continue
            selection.select(index, index)
            first = first or index
        selection_model = self.table.selectionModel()
        self._syncing = True
        try:
            selection_model.select(selection, QItemSelectionModel.SelectionFlag.ClearAndSelect
                                   | QItemSelectionModel.SelectionFlag.Rows)
            if first is not None:
                selection_model.setCurrentIndex(first, QItemSelectionModel.SelectionFlag.NoUpdate)
                if scroll:
                    self.table.scrollTo(first)
        finally:
            self._syncing = False
        self._after_selection(sync_map=True)

    def _on_table_selection(self, *_args) -> None:
        if not self._syncing:
            self._after_selection(sync_map=True)

    def _after_selection(self, sync_map: bool) -> None:
        ids = self.selected_ids()
        new_current = ids[0] if len(ids) == 1 else None
        if new_current != self.current_id and not self._confirm_leave():
            return
        if sync_map and not self._map_suspended and self.act_show_map.isChecked():
            self._syncing = True
            try:
                self.layers.select(ids)
            finally:
                self._syncing = False
        self._update_highlight()
        if new_current != self.current_id or new_current is None:
            self._show_comment(new_current)
            if new_current is not None and not self._from_map and self.follow_button.isChecked():
                self._follow(new_current)
        self._update_enabled()
        self._update_status()

    def _on_layer_selection(self, *_args) -> None:
        if self._syncing or self._map_suspended:
            return
        ids = self.layers.selected_ids()
        hidden = self._hidden(ids)
        if hidden:
            self._show_banner(f"{len(hidden)} selected comment(s) are hidden by the search or filters. "
                              "<a href='clear'>Clear filters</a>")
        self._from_map = True
        try:
            self._select_ids(ids)
        finally:
            self._from_map = False

    def _hidden(self, ids: List[str]) -> List[str]:
        """Those of ``ids`` in the set but filtered out of the table."""
        out = []
        for cid in ids:
            row = self.table_model.row_of(cid)
            if row >= 0 and not self.proxy.mapFromSource(self.table_model.index(row, 0)).isValid():
                out.append(cid)
        return out

    def _on_double_click(self, index) -> None:
        key = self.table_model.key(self.proxy.mapToSource(index).column())
        comment = self.by_id.get(index.data(ID_ROLE), {})
        if key == "kp" and comment.get("ref_kind") == model.REF_GENERAL:
            self.place_on_map(comment.get("comment_id"))
        elif key == "kp" and comment.get("ref_kind") == model.REF_LOCATION:
            self.edit_position()
        elif not self.table_model.is_editable(key, comment):
            self.zoom_to_selected()

    def _inline_edit(self, cid: str, key: str, value) -> Optional[Dict]:
        """Save one cell edited in the table (with the same conflict check as Save)."""
        if key == "kp":
            return self._inline_kp_edit(cid, value)
        comment = self.by_id.get(cid)
        if comment is None or self.store is None:
            return None
        if cid == self.current_id and self._dirty and not self._confirm_leave():
            return None
        comment = self.by_id.get(cid, comment)
        if key.startswith("cf:"):
            fld = self.table_model.field_for(key)
            coerced, problem = model.coerce_custom(fld, value)
            if coerced is None and problem:
                QMessageBox.warning(self, "Route Comments", problem)
                return None
            values = model.load_custom(comment)
            if coerced is None:
                values.pop(fld.field_id, None)
            else:
                values[fld.field_id] = coerced
            changes = {"custom_json": model.dump_custom(values)}
        else:
            if key == "text" and not str(value or "").strip():
                QMessageBox.warning(self, "Route Comments", "A comment needs some text.")
                return None
            changes = {EDITABLE[key]: value}
        try:
            saved = self.store.update_comment(cid, changes, expected_version=comment.get("version"))
        except CommentStoreError as exc:
            self._error("Edit", exc)
            QTimer.singleShot(0, self.reload)
            return None
        self.by_id[cid] = saved
        QTimer.singleShot(0, self.reload)   # map, search text, details (not inside the editor's commit)
        return saved

    def _start_kp_preview(self, cid, editor):
        self._stop_kp_preview()
        comment = self.by_id.get(cid)
        if self.iface is None or comment is None or not self._comment_layer_visible(comment):
            return
        try:
            capture = self.checker.capture_for_edit(comment)
            self._kp_preview = TableKpPreview(self.iface.mapCanvas(), editor, comment, capture)
        except (ValueError, RuntimeError) as exc:
            editor.setToolTip(f"Map preview unavailable: {exc}")

    def _stop_kp_preview(self, editor=None):
        session = self._kp_preview
        if session is not None and (editor is None or session.editor is editor):
            session.dispose()
            self._kp_preview = None

    def _close_previews(self):
        self._stop_kp_preview()
        for preview in self.findChildren(PositionPreview):
            preview.dispose()

    def _inline_kp_edit(self, cid: str, value) -> Optional[Dict]:
        """Validate a table KP edit, confirm the move, and save geometry atomically."""
        store = self.store
        comment = dict(self.by_id.get(cid, {}))
        if store is None or not comment or self._editing_position:
            return None
        self._editing_position = True
        try:
            kp, end = model.parse_kp_edit(comment, value)
            if (kp, end) == (comment.get("kp_km"), comment.get("kp_end_km")):
                return None
            capture = self.checker.capture_for_edit(comment)
            proposed = capture.values_at_kps(comment["ref_kind"], kp, end)
            if (proposed["kp_km"], proposed["kp_end_km"]) == (comment.get("kp_km"), comment.get("kp_end_km")):
                return None
            if self._kp_preview is not None and self._kp_preview.comment.get("comment_id") == cid:
                self._kp_preview.show_values(proposed)
            answer = QMessageBox.question(
                self, "Move route comment",
                f"Move comment {model.ref_label(comment.get('ref_no'))}?\n\n"
                f"From: {model.location_text(comment)}\nTo: {model.location_text(proposed)}\n\n"
                "The map position and labels will update. The comment's route and KP convention stay the same.",
                MESSAGEBOX_YES | MESSAGEBOX_NO, MESSAGEBOX_NO)
            if answer != MESSAGEBOX_YES or self.store is not store:
                return None
            pending = cid == self.current_id and (self._dirty or self.thread.is_editing())
            if pending and not self._confirm_leave():
                return None
            if self.store is not store:
                return None
            if pending:
                # Our own Details/thread save may advance the row version. A
                # position changed elsewhere must still invalidate this move.
                current = self.by_id.get(cid, comment)
                if any(current.get(key) != comment.get(key) for key in POSITION_COLUMNS):
                    raise ConflictError("The comment's position changed elsewhere. Reload before editing its KP.")
                comment = dict(current)
            self.checker.capture_for_edit(comment)
            changes = {key: proposed[key] for key in POSITION_COLUMNS}
            saved = store.update_comment(cid, changes, expected_version=comment.get("version") or 0)
        except (ValueError, CommentStoreError) as exc:
            self._error("Edit KP", exc)
            return None
        finally:
            self._editing_position = False
        self.by_id[cid] = saved
        self.checker.clear()
        QTimer.singleShot(0, self.reload)  # Commit the table editor before refreshing the map and details.
        return saved

    def _table_menu(self, pos) -> None:
        ids = self.selected_ids()
        if not ids:
            return
        menu = QMenu(self)
        menu.addAction(_theme_icon("/mActionZoomToSelected.svg"), "Zoom to", self.zoom_to_selected)
        if len(ids) == 1:
            if self.by_id.get(ids[0], {}).get("ref_kind") == model.REF_GENERAL:
                menu.addAction("Place on the map…", lambda: self.place_on_map(ids[0]))
            else:
                menu.addAction("Edit position…", self.edit_position)
        status_menu = menu.addMenu("Set status")
        for name in self.statuses():
            status_menu.addAction(name, lambda n=name: self.bulk_update({"status": n}))
        prio_menu = menu.addMenu("Set priority")
        for name in self.priorities():
            prio_menu.addAction(name, lambda n=name: self.bulk_update({"priority": n}))
        menu.addSeparator()
        what = "comment" if len(ids) == 1 else f"{len(ids)} comments"
        others = []
        try:
            others = [s for s in self.store.list_sets() if s["set_id"] != (self.set_row or {}).get("set_id")]
        except CommentStoreError:
            pass
        for title, move in ((f"Copy {what} to set", False), (f"Move {what} to set", True)):
            sub = menu.addMenu(title)
            for row in others:
                sub.addAction(row["name"], lambda s=row["set_id"], m=move: self.copy_to_set(s, move=m))
            if others:
                sub.addSeparator()
            sub.addAction("New set…", lambda m=move: self.copy_to_set(None, move=m))
        menu.addSeparator()
        menu.addAction("Copy comment ID" + ("s" if len(ids) > 1 else ""),
                       lambda: QApplication.clipboard().setText("\n".join(ids)))
        menu.addAction("Delete…", self.delete_selected)
        qt_exec(menu, self.table.viewport().mapToGlobal(pos))
        menu.deleteLater()

    def copy_to_set(self, target_set_id: Optional[str], move: bool = False, ids: Optional[List[str]] = None,
                    new_name: Optional[str] = None) -> Optional[Dict]:
        """Copy (or move) the selected comments to another set, or to a new set
        (``target_set_id`` None) with this set's statuses, priorities and
        custom fields. Copies get new IDs and copies of the replies and
        images; moved comments keep theirs. Both are numbered after the
        target's last comment."""
        ids = list(ids if ids is not None else self.selected_ids())
        if not ids or self.store is None or self.set_row is None:
            return None
        if not self._confirm_leave():
            return None
        source = self.set_row
        verb = "Move" if move else "Copy"
        created = None
        try:
            if target_set_id is None:
                if new_name is None:
                    names = [s["name"] for s in self.store.list_sets()]
                    new_name, ok = QInputDialog.getText(
                        self, f"{verb} to a new set", f"{verb} {len(ids)} comment(s) to a new set (with the statuses, "
                        f"priorities and custom fields of '{source['name']}'), named:",
                        text=unique_name(f"{source['name']} (selection)", names))
                    if not ok or not new_name.strip():
                        return None
                created, _info = self.store.duplicate_set(source["set_id"], new_name.strip(), comments=False)
                target_set_id = created["set_id"]
            target = self.store.get_set(target_set_id)
            if target is None:
                raise CommentStoreError("That comment set no longer exists.")
            if move and created is None:
                labels = ", ".join(model.ref_label(self.by_id.get(c, {}).get("ref_no")) for c in ids[:8])
                more = f" and {len(ids) - 8} more" if len(ids) > 8 else ""
                answer = QMessageBox.question(
                    self, "Move comments", f"Move {labels}{more} from '{source['name']}' to '{target['name']}'?\n\n"
                    "They keep their replies, images and IDs, and are numbered after the last comment there.",
                    MESSAGEBOX_YES | MESSAGEBOX_NO, MESSAGEBOX_YES)
                if answer != MESSAGEBOX_YES:
                    return None
            with _busy():
                result = (self.store.move_comments(ids, target_set_id) if move
                          else self.store.copy_comments(ids, target_set_id))
        except CommentStoreError as exc:
            if created is not None:
                try:
                    self.store.delete_set(created["set_id"])
                except CommentStoreError:
                    pass
            self._error(f"{verb} comments", exc)
            if created is not None:
                self._reload_sets(source["set_id"])
            return None
        if created is not None:
            self._reload_sets(source["set_id"])
        else:
            self.reload(keep_selection=not move)
        numbers = [new for _old, new, _id in result["numbers"]]
        notes = []
        if result.get("fields_added"):
            notes.append("Custom field(s) added there: " + ", ".join(html.escape(n) for n in result["fields_added"])
                         + ".")
        if result.get("missing_images"):
            notes.append(f"{len(result['missing_images'])} image file(s) were missing and were not copied.")
        self._show_banner(f"{'Moved' if move else 'Copied'} {len(numbers)} comment(s) to "
                          f"'{html.escape(target['name'])}' as {_numbers_text(numbers)}. " + " ".join(notes)
                          + f" <a href='set:{target_set_id}'>Show '{html.escape(target['name'])}'</a>")
        return result

    def bulk_update(self, changes: Dict) -> None:
        ids = self.selected_ids()
        if self.current_id in ids and not self._confirm_leave():
            return
        failed = []
        for cid in ids:
            try:
                self.store.update_comment(cid, changes)
            except CommentStoreError as exc:
                failed.append(str(exc))
        self.reload()
        if failed:
            QMessageBox.warning(self, "Route Comments", "\n".join(sorted(set(failed))))

    def zoom_to_selected(self) -> None:
        ids = self.selected_ids()
        if not ids or self.iface is None:
            return
        rect = None
        for cid in ids:
            geom = QgsGeometry.fromWkt(self.by_id.get(cid, {}).get("wkt") or "")
            if geom is None or geom.isNull():
                continue
            box = geom.boundingBox()
            if rect is None:
                rect = QgsRectangle(box)
            else:
                rect.combineExtentWith(box)
        if rect is None:
            return
        canvas = self.iface.mapCanvas()
        box = self._canvas_box(rect)
        if box is None:
            return
        if box.width() <= 0 and box.height() <= 0:
            canvas.setCenter(box.center())
        else:
            box.scale(1.4)
            canvas.setExtent(box)
        canvas.refresh()

    def _canvas_box(self, rect: QgsRectangle) -> Optional[QgsRectangle]:
        """``rect`` (EPSG:4326) in the map canvas CRS, or None."""
        xform = QgsCoordinateTransform(QgsCoordinateReferenceSystem("EPSG:4326"),
                                       self.iface.mapCanvas().mapSettings().destinationCrs(), QgsProject.instance())
        try:
            return xform.transformBoundingBox(rect)
        except Exception:  # noqa: BLE001 - outside the map CRS
            return None

    def _follow(self, cid: str) -> None:
        """Bring the comment into view when it is out of (or at the edge of) the map."""
        if self.iface is None:
            return
        geom = QgsGeometry.fromWkt(self.by_id.get(cid, {}).get("wkt") or "")
        if geom is None or geom.isNull():
            return
        box = self._canvas_box(geom.boundingBox())
        if box is None:
            return
        canvas = self.iface.mapCanvas()
        inner = QgsRectangle(canvas.extent())
        inner.scale(0.8)
        if inner.contains(box):
            return
        if box.width() > inner.width() or box.height() > inner.height():
            box.scale(1.4)
            canvas.setExtent(box)
        else:
            canvas.setCenter(box.center())
        canvas.refresh()

    def _current_row(self) -> int:
        """The table row (as sorted and filtered) of the comment shown, or -1."""
        if self.current_id is None or self.table.selectionModel() is None:
            return -1
        index = self.table.selectionModel().currentIndex()
        return index.row() if index.isValid() and self.proxy.data(index, ID_ROLE) == self.current_id else -1

    def step(self, delta: int) -> None:
        """Select the previous / next comment in the table's order."""
        count = self.proxy.rowCount()
        if not count:
            return
        here = self._current_row()
        row = here + delta if here >= 0 else (0 if delta > 0 else count - 1)
        if 0 <= row < count:
            self._select_ids([self.proxy.data(self.proxy.index(row, 0), ID_ROLE)])

    # ------------------------------------------------------------------ filters
    def _rebuild_filter_menu(self) -> None:
        menu = self.filter_menu
        self._clear_menu(menu)
        self._filter_actions = {}

        def group(title: str, key: str, items):
            sub = menu.addMenu(title)
            self._filter_actions[key] = {}
            for value, label in items:
                action = sub.addAction(label)
                action.setCheckable(True)
                action.setChecked(True)
                action.toggled.connect(self._apply_filter)
                self._filter_actions[key][value] = action

        group("Status", "status", [(n.casefold(), n) for n in self.statuses()] + [("", "(other)")])
        group("Priority", "priority", [(n.casefold(), n) for n in self.priorities()] + [("", "(other)")])
        group("Reference", "condition", [(c, model.COND_LABELS[c]) for c in
                                         (model.COND_OK, model.COND_SUPERSEDED, model.COND_CHANGED,
                                          model.COND_UNAVAILABLE, model.COND_NONE)])
        group("Type", "kind", [(k, model.REF_LABELS[k]) for k in model.REF_KINDS])
        menu.addSeparator()
        self.act_hide_closed = menu.addAction("Hide closed")
        self.act_hide_closed.setCheckable(True)
        self.act_hide_closed.toggled.connect(self._apply_filter)
        menu.addAction("Show all", self.clear_filters)
        self._apply_filter()

    def _checked(self, key: str, known: List[str]) -> Optional[set]:
        actions = self._filter_actions.get(key, {})
        if all(a.isChecked() for a in actions.values()):
            return None
        chosen = {value for value, action in actions.items() if action.isChecked() and value}
        if "" in actions and actions[""].isChecked():
            return _OtherSet(chosen, set(known))   # "(other)": values outside the set's choices
        return chosen

    def _apply_filter(self, *_args) -> None:
        flt = model.Filter(text=self.search.text(),
                           statuses=self._checked("status", [n.casefold() for n in self.statuses()]),
                           priorities=self._checked("priority", [n.casefold() for n in self.priorities()]),
                           conditions=self._checked("condition", []), kinds=self._checked("kind", []),
                           hide_closed=getattr(self, "act_hide_closed", None) is not None
                           and self.act_hide_closed.isChecked())
        self.proxy.set_filter(flt)
        active = any(v is not None for v in (flt.statuses, flt.priorities, flt.conditions, flt.kinds)) \
            or flt.hide_closed
        self.filter_button.setText("●" if active else "")
        self.filter_button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon if active
                                              else Qt.ToolButtonStyle.ToolButtonIconOnly)
        self._update_status()

    def clear_filters(self) -> None:
        for actions in self._filter_actions.values():
            for action in actions.values():
                action.blockSignals(True)
                action.setChecked(True)
                action.blockSignals(False)
        self.act_hide_closed.blockSignals(True)
        self.act_hide_closed.setChecked(False)
        self.act_hide_closed.blockSignals(False)
        self.search.clear()
        self._apply_filter()
        self._show_banner("")

    def _update_status(self) -> None:
        total = len(self.comments)
        shown = self.proxy.rowCount()
        attention = sum(1 for c in self.comments if self.table_model.condition(c) in model.ATTENTION_CONDITIONS)
        text = f"{shown} of {total} comments" if shown != total else f"{total} comments"
        selected = len(self.selected_ids())
        if selected > 1:
            text += f" · {selected} selected"
        general = sum(1 for c in self.comments if c.get("ref_kind") == model.REF_GENERAL)
        if general:
            text += f" · {general} general (not on the map)"
        if attention:
            text += f" · {attention} with a changed or unavailable route"
        self.status.setText(text if self.set_row is not None else "")

    # ------------------------------------------------------------------ details
    def _on_form_changed(self) -> None:
        if self.current_id is not None:
            self._dirty = True
            self._update_enabled()

    def _confirm_leave(self) -> bool:
        """Save or discard unsaved edits (Details, or a message being edited
        in the thread) before moving on (True: carry on)."""
        pending = None if self._thread_saving else self.thread.pending_edit()
        if pending is not None and self.current_id is not None:
            what = "comment" if pending[0] is None else "reply"
            answer = QMessageBox.question(self, "Route Comments", f"Save your edit to the {what}?",
                                          QMessageBox.StandardButton.Save | QMessageBox.StandardButton.Discard,
                                          QMessageBox.StandardButton.Save)
            if answer == QMessageBox.StandardButton.Save and not self._save_thread_edit(*pending):
                return False
            self.thread.cancel_edit()
        elif self.thread.is_editing() and not self._thread_saving:
            self.thread.cancel_edit()
        if not self._dirty or self.current_id is None:
            return True
        label = model.ref_label(self.by_id.get(self.current_id, {}).get("ref_no"))
        answer = QMessageBox.question(self, "Route Comments", f"Save the changes to comment {label}?",
                                      QMessageBox.StandardButton.Save | QMessageBox.StandardButton.Discard,
                                      QMessageBox.StandardButton.Save)
        if answer == QMessageBox.StandardButton.Save:
            return self.save_current()
        self._dirty = False
        return True

    def _show_comment(self, cid: Optional[str], keep_image: str = "") -> None:
        same = cid is not None and cid == self.current_id
        self.current_id = cid
        self._dirty = False
        comment = self.by_id.get(cid) if cid else None
        self.coordinates.setText(self._coordinate_text(comment))
        self.coordinates.setVisible(bool(self.coordinates.text()))
        if comment is None:
            n = len(self.selected_ids())
            self.editor_title.setText(f"{n} comments selected — right-click the table to set their status or "
                                      "priority, or copy or move them to another set." if n > 1 else
                                      "Select a comment, or add one with Add (or the KP Mouse Tool's right-click "
                                      "menu, Add Comment).")
            self.condition_label.hide()
            self._set_quick(None)
            self.position_button.setText("Edit position…")
            self.form.load({})
            self.form.setEnabled(False)
            self.thread.set_thread(None, [], "")
            self.info.setText("")
            self.tabs.setTabText(0, "Thread")
            self.pictures.set_pictures([], False)
            self.review_split.set_compact(True)
            self._loaded_version = None
            self._update_enabled()
            return
        self.form.setEnabled(True)
        general = comment.get("ref_kind") == model.REF_GENERAL
        self.position_button.setText("Place on the map…" if general else "Edit position…")
        self.position_button.setToolTip("Give this general comment a location by clicking the map" if general else
                                        "Change the KP, KP range or map coordinates and update the map")
        title = (f"<b>{model.ref_label(comment.get('ref_no'))}</b> · "
                 f"{model.location_text(comment) if general else model.REF_LABELS.get(comment.get('ref_kind'), '')}"
                 + ("" if general else f" · {model.location_text(comment)}"))
        self.editor_title.setText(title)
        self.editor_title.setToolTip(model.location_text(comment))
        code, notes = self.table_model.conditions.get(cid) or (model.COND_NONE, [])
        if code in (model.COND_CHANGED, model.COND_UNAVAILABLE, model.COND_SUPERSEDED):
            self.condition_label.setText(f"<span style='color:{COND_COLORS[code]}'><b>{model.COND_LABELS[code]}."
                                         "</b></span> " + " ".join(notes))
            self.condition_label.show()
        else:
            self.condition_label.hide()
        self._set_quick(comment)
        self.form.load(comment)
        self._loaded_version = comment.get("version")
        replies = self.replies.get(cid, [])
        self.thread.set_thread(comment, replies, default_author())
        self.tabs.setTabText(0, f"Thread ({len(replies)})" if replies else "Thread")
        closed = str(comment.get("status") or "").casefold() in self.table_model.closed
        target = model.first_status(CommentStore.statuses_of(self.set_row), closed=not closed)
        self.close_button.setText("Send && reopen" if closed else "Send && close")
        self.close_button.setToolTip(f"Send the reply (if any) and set the status to {target}" if target else
                                     "The set has no status to change to (Set ▸ Statuses and priorities)")
        self.close_button.setProperty("target_status", target)
        try:
            attachments = self.store.list_attachments(cid)
        except CommentStoreError as exc:
            self._error("Images", exc)
            attachments = []
        shown = str(comment.get("map_image") or "")
        items = [{"attachment_id": row.get("attachment_id"), "path": self.store.attachment_path(row),
                  "name": row.get("original_name") or "", "on_map": bool(shown) and row.get("file_name") == shown}
                 for row in attachments]
        self.pictures.set_pictures(items, True, keep_image or (self.pictures.current_id() if same else ""))
        self.review_split.set_compact(not items)
        self.info.setText(f"Created {str(comment.get('created_utc') or '')[:16].replace('T', ' ')} UTC · updated "
                          f"{str(comment.get('updated_utc') or '')[:16].replace('T', ' ')} UTC · "
                          f"{comment.get('kp_basis') or ''}<br>ID {comment.get('comment_id')}"
                          + (f" · external ID {comment.get('ext_id')}" if comment.get("ext_id") else ""))
        self._update_enabled()

    @staticmethod
    def _coordinate_text(comment):
        if not comment or comment.get("ref_kind") == model.REF_GENERAL:
            return ""
        # The register geometry is always WGS84, even after the project CRS
        # or original route changes. geom_wkt is in the original capture CRS.
        geometry = parse_wkt(comment.get("wkt"))
        if geometry:
            kind, points = geometry
            def pair(point):
                return f"{point[1]:.8f}, {point[0]:.8f}"
            if kind == "LineString":
                return (f"WGS84 (latitude, longitude)\nStart   {pair(points[0])}\n"
                        f"End     {pair(points[-1])}")
            return f"WGS84 (latitude, longitude)\n{pair(points[0])}"
        if comment.get("lat") is not None and comment.get("lon") is not None:
            label = "Start   " if comment.get("ref_kind") == model.REF_KP_RANGE else ""
            return f"WGS84 (latitude, longitude)\n{label}{comment['lat']:.8f}, {comment['lon']:.8f}"
        return ""

    def _set_quick(self, comment: Optional[Dict]) -> None:
        """The header's status and priority choices, showing ``comment``'s."""
        for combo, key, choices in ((self.quick_status, "status", self.statuses()),
                                    (self.quick_priority, "priority", self.priorities())):
            combo.blockSignals(True)
            combo.clear()
            if comment is not None:
                value = str(comment.get(key) or "")
                # An empty or unlisted value is shown as it is, never as the first choice.
                combo.addItems(([""] if not value else []) + list(choices)
                               + ([value] if value and value not in choices else []))
                combo.setCurrentIndex(max(0, combo.findText(value)))
            combo.blockSignals(False)
            combo.setEnabled(comment is not None)

    def _quick_set(self, key: str) -> None:
        combo = self.quick_status if key == "status" else self.quick_priority
        cid = self.current_id
        comment = self.by_id.get(cid) if cid else None
        if comment is None or combo.currentText() == str(comment.get(key) or ""):
            return
        if self._inline_edit(cid, key, combo.currentText()) is None:
            self._set_quick(self.by_id.get(cid))

    def save_current(self) -> bool:
        cid = self.current_id
        if cid is None or self.store is None or not self._dirty:
            return True
        problems = self.form.problems()
        if problems:
            QMessageBox.warning(self, "Route Comments", "\n".join(problems))
            return False
        values = self.form.values(model.load_custom(self.by_id.get(cid, {})))
        try:
            saved = self.store.update_comment(cid, values, expected_version=self._loaded_version)
        except ConflictError as exc:
            answer = QMessageBox.question(self, "Route Comments", f"{exc}\n\nOverwrite with your version?",
                                          MESSAGEBOX_YES | MESSAGEBOX_NO, MESSAGEBOX_NO)
            if answer != MESSAGEBOX_YES or self.store.get_comment(cid) is None:
                return False
            try:
                saved = self.store.update_comment(cid, values)
            except CommentStoreError as exc2:
                self._error("Save", exc2)
                return False
        except CommentStoreError as exc:
            self._error("Save", exc)
            return False
        remember_author(values.get("author") or "")
        self._dirty = False
        self.by_id[cid] = saved
        self.reload()
        self._message(f"Comment {model.ref_label(saved.get('ref_no'))} saved.", MESSAGE_SUCCESS, 2)
        return True

    def edit_position(self) -> bool:
        """Move one comment with its saved route basis, then refresh map and labels."""
        if self.current_id is None or self.store is None or not self._confirm_leave():
            return False
        cid, store = self.current_id, self.store
        comment = dict(self.by_id.get(cid, {}))
        if not comment:
            return False
        if comment.get("ref_kind") == model.REF_GENERAL:
            self.place_on_map(cid)      # a general comment has no position to edit: give it one
            return False
        self._show_comment(cid)  # Reflect any Details/thread edits saved or discarded above.
        dialog = None
        self._editing_position = True
        try:
            capture = self.checker.capture_for_edit(comment)
            dialog = EditPositionDialog(self, comment, capture,
                                        canvas=self.iface.mapCanvas() if self.iface else None)
            if not qt_exec(dialog):
                return False
            changes = dialog.result_values()
            if not changes:
                return True
            if self.store is not store or self.current_id != cid:
                return False  # The project/register changed while the dialog was open.
            self.checker.capture_for_edit(comment)  # Recheck the route before writing.
            saved = store.update_comment(cid, changes, expected_version=comment.get("version") or 0)
        except (ValueError, CommentStoreError) as exc:
            self._error("Edit position", exc)
            return False
        finally:
            self._editing_position = False
            if dialog is not None:
                if dialog.map_preview is not None:
                    dialog.map_preview.dispose()
                dialog.deleteLater()
        self.checker.clear()
        self.reload()
        if self.follow_button.isChecked():
            self._follow(cid)
        self._message(f"Position of comment {model.ref_label(saved.get('ref_no'))} saved.", MESSAGE_SUCCESS, 2)
        return True

    def revert_current(self) -> None:
        self._dirty = False
        self._show_comment(self.current_id)

    def delete_selected(self) -> None:
        ids = self.selected_ids()
        if not ids or self.store is None:
            return
        labels = ", ".join(model.ref_label(self.by_id.get(c, {}).get("ref_no")) for c in ids[:10])
        more = f" and {len(ids) - 10} more" if len(ids) > 10 else ""
        answer = QMessageBox.question(self, "Delete comments",
                                      f"Delete {labels}{more} with their replies and images? This cannot be undone.",
                                      MESSAGEBOX_YES | MESSAGEBOX_NO, MESSAGEBOX_NO)
        if answer != MESSAGEBOX_YES:
            return
        try:
            self.store.delete_comments(ids)
        except CommentStoreError as exc:
            self._error("Delete", exc)
            return
        self._dirty = False
        self.current_id = None
        self.reload(keep_selection=False)

    # ------------------------------------------------------------------ thread & images
    def _keep_edits_and_reload(self) -> None:
        """Reload, keeping unsaved Details edits of the current comment."""
        if not self._dirty:
            self.reload()
            return
        cid, keep = self.current_id, self.form.values()
        self.reload()
        if cid in self.by_id:
            self.form.load(dict(self.by_id[cid], **keep))
            self._dirty = True
            self._update_enabled()

    def add_reply(self, status_to: str = "") -> None:
        """Send the reply; with ``status_to`` also set the comment's status (one save)."""
        text = self.reply_text.toPlainText().strip()
        if (not text and not status_to) or self.current_id is None or self.store is None:
            return
        if status_to and not self._confirm_leave():
            return
        try:
            self.store.add_reply(self.current_id, default_author(), text, status_to)
        except CommentStoreError as exc:
            self._error("Reply", exc)
            return
        self.reply_text.clear()
        self._keep_edits_and_reload()
        self.tabs.setCurrentIndex(0)

    def send_and_toggle(self) -> None:
        """*Send & close* (or *Send & reopen* on a closed comment)."""
        target = str(self.close_button.property("target_status") or "")
        if target:
            self.add_reply(status_to=target)

    def _save_thread_edit(self, reply_id: Optional[str], text: str) -> bool:
        """Save a message edited in the thread: the comment's text (``reply_id``
        None, with the same check against changes made elsewhere as a table
        edit) or a reply's. The edit stays open when it cannot be saved."""
        cid = self.current_id
        if cid is None or self.store is None:
            return False
        if reply_id is None and not str(text or "").strip():
            QMessageBox.warning(self, "Route Comments", "A comment needs some text.")
            return False
        self._thread_saving = True
        try:
            if reply_id is None:
                if self._inline_edit(cid, "text", text) is None:
                    return False
            else:
                try:
                    saved = self.store.update_reply(reply_id, text)
                except CommentStoreError as exc:
                    self._error("Reply", exc)
                    return False
                for reply in self.replies.get(cid, []):
                    if reply.get("reply_id") == reply_id:
                        reply.update(saved)
                QTimer.singleShot(0, self._keep_edits_and_reload)
        finally:
            self._thread_saving = False
        self.thread.cancel_edit()
        return True

    def delete_reply(self, reply_id: str) -> None:
        """Delete a reply. One that changed the status (*Send & close*) can
        take that change with it, while the status is still the one it set."""
        cid = self.current_id
        replies = self.replies.get(cid, []) if cid else []
        reply = next((r for r in replies if r.get("reply_id") == reply_id), None)
        comment = self.by_id.get(cid) if cid else None
        if reply is None or comment is None or self.store is None:
            return
        current = str(comment.get("status") or "")
        restore = model.status_to_restore(reply, replies, current, CommentStore.statuses_of(self.set_row))
        choice = self._ask_reply_delete(str(reply.get("status_to") or ""), restore, current)
        if not choice:
            return
        try:
            self.store.delete_reply(reply_id, restore if choice == "restore" else None)
        except CommentStoreError as exc:
            self._error("Delete reply", exc)
            return
        self._keep_edits_and_reload()

    def _ask_reply_delete(self, status_to: str, restore: str, current: str) -> str:
        """``"restore"`` (delete, status back to ``restore``), ``"keep"`` (delete,
        status unchanged) or ``""`` (cancel)."""
        if not status_to:
            answer = QMessageBox.question(self, "Delete reply", "Delete this reply?", MESSAGEBOX_YES | MESSAGEBOX_NO,
                                          MESSAGEBOX_NO)
            return "keep" if answer == MESSAGEBOX_YES else ""
        if not restore:
            answer = QMessageBox.question(
                self, "Delete reply", f"Delete this reply? It set the status to {status_to}; the status has changed "
                f"since and stays {current}.", MESSAGEBOX_YES | MESSAGEBOX_NO, MESSAGEBOX_NO)
            return "keep" if answer == MESSAGEBOX_YES else ""
        box = QMessageBox(QMessageBox.Icon.Question, "Delete reply",
                          f"This reply also set the status to {status_to}.", parent=self)
        back = box.addButton(f"Delete it, status back to {restore}", QMessageBox.ButtonRole.AcceptRole)
        keep = box.addButton(f"Delete it, keep {current}", QMessageBox.ButtonRole.ActionRole)
        box.addButton(QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(back)
        qt_exec(box)
        if box.clickedButton() is back:
            return "restore"
        return "keep" if box.clickedButton() is keep else ""

    def _reload_keeping_image(self, attachment_id: str) -> None:
        self._keep_edits_and_reload()
        if self.current_id is not None and attachment_id:
            self._show_image(attachment_id)

    def _show_image(self, attachment_id: str) -> None:
        for row, item in enumerate(self.pictures.items):
            if item.get("attachment_id") == attachment_id:
                self.pictures.strip.setCurrentRow(row)
                return

    def add_images(self) -> None:
        if self.current_id is None:
            return
        folder = str(QSettings().value(f"{SETTINGS}/image_dir", "") or "")
        paths, _f = QFileDialog.getOpenFileNames(
            self, "Add images", folder, "Images (" + " ".join("*" + e for e in model.IMAGE_EXTENSIONS) + ")")
        if not paths:
            return
        QSettings().setValue(f"{SETTINGS}/image_dir", os.path.dirname(paths[0]))
        self.add_image_files(paths)

    def add_image_files(self, paths: List[str]) -> None:
        """Copy image files into the register for the selected comment (unreadable ones are left out)."""
        if self.current_id is None or self.store is None:
            return
        good = [p for p in paths if model.is_image_name(p) and image_size(p).isValid()]
        skipped = [os.path.basename(p) for p in paths if p not in good]
        if skipped:
            QMessageBox.warning(self, "Route Comments", "Not added (not a readable image): " + ", ".join(skipped))
        if not good:
            return
        try:
            rows = self.store.add_attachments(self.current_id, good)
        except CommentStoreError as exc:
            self._error("Images", exc)
            return
        self._reload_keeping_image(rows[-1]["attachment_id"])

    def add_image_data(self, image: QImage) -> None:
        """Save an image (pasted or dropped as data) as a PNG in the register."""
        if self.current_id is None or self.store is None or image is None or image.isNull():
            return
        if image.width() * image.height() > MAX_PIXELS:
            QMessageBox.warning(self, "Route Comments", "The image is too large to add.")
            return
        data = QByteArray()
        buffer = QBuffer(data)
        buffer.open(WRITE_ONLY)
        image.save(buffer, "PNG")
        buffer.close()
        name = "Pasted image " + _dt.datetime.now().strftime("%Y-%m-%d %H%M%S") + ".png"
        try:
            row = self.store.add_image_bytes(self.current_id, bytes(data), name)
        except CommentStoreError as exc:
            self._error("Images", exc)
            return
        self._reload_keeping_image(row["attachment_id"])

    def paste_image(self) -> None:
        """Ctrl+V outside text boxes: add the clipboard's image (or image files)."""
        if self.current_id is None:
            self._message("Select one comment to paste an image into.")
            return
        paths, image = pictures_from_mime(QApplication.clipboard().mimeData())
        if paths:
            self.add_image_files(paths)
        elif image is not None:
            self.add_image_data(image)
        else:
            self._message("The clipboard holds no image.")

    def remove_image(self, attachment_id: str) -> None:
        item = next((i for i in self.pictures.items if i.get("attachment_id") == attachment_id), None)
        if item is None or self.store is None:
            return
        if QMessageBox.question(self, "Remove image", f"Remove {item.get('name')} from this comment (the copy in "
                                "the register's attachments folder is deleted)?", MESSAGEBOX_YES | MESSAGEBOX_NO,
                                MESSAGEBOX_NO) != MESSAGEBOX_YES:
            return
        try:
            self.store.delete_attachment(attachment_id)
        except CommentStoreError as exc:
            self._error("Remove image", exc)
            return
        self._keep_edits_and_reload()

    def set_map_image(self, attachment_id: str, on: bool) -> None:
        """Show (or stop showing) an image in the comment's map label."""
        if self.current_id is None or self.store is None:
            return
        try:
            if on:
                image = next((row for row in self.store.list_attachments(self.current_id)
                              if row["attachment_id"] == attachment_id), None)
                if image is None or not os.path.isfile(self.store.attachment_path(image)):
                    raise CommentStoreError("The image file is missing. Restore it in the register's "
                                            "attachments folder or attach the picture again.")
            self.store.set_map_image(self.current_id, attachment_id if on else None)
        except CommentStoreError as exc:
            self._error("Map image", exc)
            self._keep_edits_and_reload()
            return
        if on:
            self._prepare_map_images(self.by_id.get(self.current_id))
        self._reload_keeping_image(attachment_id)

    def _prepare_map_images(self, comment=None) -> None:
        """Make sure an image chosen for the map can be seen: the map and its
        labels on, labels that can hold images, and a word on the scale."""
        if Qgis.QGIS_VERSION_INT < 34000:
            self._message("The image is saved. Map label images require QGIS 3.40 or later.", MESSAGE_WARNING)
            return
        if comment is not None and not comment.get("wkt"):
            self._message("The image is saved. Use Place on the map to give this comment a position.",
                          MESSAGE_WARNING)
            return
        if not self.act_show_map.isChecked():
            self.act_show_map.setChecked(True)
        if not self.act_labels.isChecked():
            self.act_labels.setChecked(True)
        self.layers.set_labels(True)       # also labels turned off in Layer Properties
        layers = self.layers.layers()
        if comment is not None:
            if not self._comment_layer_visible(comment):
                self._message("The comment layer is hidden. Enable it and its group in the Layers panel "
                              "to see the image.", MESSAGE_WARNING)
                return
            layers = [self.layers.find(self._layer_kind(comment))]
        settings = map_layers.label_settings_of(layers[0] if layers else None)
        repair = [layer for layer in layers if not map_layers.labels_show_images(layer)
                  or map_layers.labels_predate_images(layer) or not map_layers.label_settings_of(layer).images]
        if repair:
            answer = QMessageBox.question(
                self, "Route Comments", "The comment labels are not set to show images. Update them now? This "
                "replaces label changes made in Layer Properties (Label contents… sets them again).",
                MESSAGEBOX_YES | MESSAGEBOX_NO, MESSAGEBOX_YES)
            if answer != MESSAGEBOX_YES:
                return
            for layer in repair:
                layer_settings = map_layers.label_settings_of(layer)
                layer_settings.images = True
                map_layers.apply_labels([layer], layer_settings, True)
        canvas = self.iface.mapCanvas() if self.iface is not None else None
        if canvas is not None and canvas.scale() > settings.detail_scale * 1.001:
            scale = int(settings.detail_scale)
            self._message_with_button(
                f"Images show in the comment labels from 1:{scale:,} (zoomed in further); the map is at "
                f"1:{int(round(canvas.scale())):,}. Label contents… changes that scale.", "Zoom in",
                lambda: canvas.zoomScale(scale))

    def _message_with_button(self, text: str, button_text: str, slot, duration: int = 10) -> None:
        """A message bar note with one button (falls back to a plain note)."""
        try:
            bar = self.iface.messageBar()
            item = bar.createMessage("Route Comments", text)
            button = QPushButton(button_text, item)
            button.clicked.connect(slot)
            button.clicked.connect(lambda: bar.popWidget(item))
            item.layout().addWidget(button)
            bar.pushWidget(item, MESSAGE_INFO, duration)
        except Exception:  # noqa: BLE001 - no message bar (tests)
            self._message(text)

    def _open_file(self, path: str) -> None:
        if path and os.path.isfile(path):
            QDesktopServices.openUrl(QUrl.fromLocalFile(path))

    # ------------------------------------------------------------------ capture
    def _capture_values(self, kind: str, capture: Optional[CaptureRoute], data: Dict) -> Dict:
        """The location columns for a captured position (``data`` as the KP Mouse
        Tool's hook gives it). Without a route a map position has no KP."""
        if kind == model.REF_GENERAL:
            return model.general_values()
        if kind == model.REF_LOCATION and "wgs84" in data:
            lat, lon = data["wgs84"]
            return capture.location_from_wgs84(lat, lon) if capture else location_without_route(lat, lon)
        if capture is None:
            if kind != model.REF_LOCATION:
                raise ValueError("A KP needs a route: set the KP Mouse Tool's reference line.")
            lat, lon = self._wgs84(data["point"])
            return location_without_route(lat, lon)
        if kind == model.REF_ROUTE_POINT:
            return capture.point_values(data["kp_km"])
        if kind == model.REF_KP_RANGE:
            return capture.range_values(*data["kps"])
        return capture.location_values(data["point"])

    def _wgs84(self, map_point):
        """``(lat, lon)`` of a point in the map CRS."""
        crs = self.iface.mapCanvas().mapSettings().destinationCrs()
        xform = QgsCoordinateTransform(crs, QgsCoordinateReferenceSystem("EPSG:4326"), QgsProject.instance())
        point = xform.transform(map_point)
        if not (abs(point.y()) <= 90.0 and abs(point.x()) <= 180.0):
            raise ValueError("That position is outside latitude/longitude limits.")
        return float(point.y()), float(point.x())

    def add_comment_from_capture(self, kind: str, capture: Optional[CaptureRoute], data: Dict) -> Optional[Dict]:
        """Add a comment captured with the KP Mouse Tool, the map (Add) or typed
        (asks for its text). ``capture`` None: a map position without a route,
        or a general comment."""
        if not self._confirm_leave() or not self.ensure_register():
            return None
        try:
            values = self._capture_values(kind, capture, data)
            if data.get("text"):
                values["text"] = data["text"]
        except (ValueError, KeyError, RuntimeError) as exc:
            self._error("New comment", exc)
            return None
        return self._new_comment(values, capture)

    def _new_comment(self, values: Dict, capture: Optional[CaptureRoute]) -> Optional[Dict]:
        statuses, priorities = self.statuses(), self.priorities()
        dialog = NewCommentDialog(self, values, capture, statuses, priorities, self.fields,
                                  statuses[0] if statuses else "", model.default_priority(priorities),
                                  self.set_row["name"], canvas=self.iface.mapCanvas() if self.iface else None)
        try:
            if not qt_exec(dialog):
                return None
            comment = self.store.add_comment(self.set_row["set_id"], dialog.result_values())
        except CommentStoreError as exc:
            self._error("New comment", exc)
            return None
        finally:
            if dialog.map_preview is not None:
                dialog.map_preview.dispose()
            dialog.deleteLater()
        self.checker.clear()  # the routes may have been edited since the last check
        self.reload()
        self._select_ids([comment["comment_id"]])
        self._message(f"Comment {model.ref_label(comment.get('ref_no'))} added to '{self.set_row['name']}'.",
                      MESSAGE_SUCCESS, 3)
        return comment

    def add_at_kp(self, kind: str = model.REF_ROUTE_POINT) -> Optional[Dict]:
        """A new comment at a KP (or over a KP range) typed in the form, starting
        from the route position nearest the map centre."""
        if not self._confirm_leave() or not self.ensure_register():
            return None
        try:
            capture = self._route_capture()
            if capture is None:
                QMessageBox.information(self, "Route Comments", "A comment at a KP needs a route: choose the "
                                        "reference line in the KP Mouse Tool's settings first. Without one you can "
                                        "still add a comment on the map, or a general comment.")
                return None
            try:
                kp = capture.nearest(self.iface.mapCanvas().center())[0]
            except Exception:  # noqa: BLE001 - start at the beginning of the route instead
                kp = capture.start_kp_km
            if kind == model.REF_KP_RANGE:
                lo = capture.clamp(kp - 0.05)
                hi = capture.clamp(lo + 0.1)
                lo = capture.clamp(hi - 0.1)
                values = capture.range_values(lo, hi)
            else:
                values = capture.point_values(kp)
        except (ValueError, RuntimeError) as exc:
            self._error("New comment", exc)
            return None
        return self._new_comment(values, capture)

    def add_general(self) -> Optional[Dict]:
        """A new comment with no location (listed, not drawn on the map)."""
        if not self._confirm_leave() or not self.ensure_register():
            return None
        return self._new_comment(model.general_values(), None)

    # ------------------------------------------------------------------ add on the map
    def _route_capture(self) -> Optional[CaptureRoute]:
        """The KP Mouse Tool's reference line, measured as it measures it, in
        the map CRS (None when there is none; ValueError when unmeasurable)."""
        layer = self.reference_layer() if self.reference_layer else None
        if layer is None or self.iface is None:
            return None
        start = self.start_kp_for(layer) if self.start_kp_for else None
        return CaptureRoute.from_layer(layer, self.iface.mapCanvas().mapSettings().destinationCrs(), start)

    def _status_hint(self, text: str) -> None:
        try:
            bar = self.iface.mainWindow().statusBar()
            if text:
                bar.showMessage(text)
            else:
                bar.clearMessage()
        except Exception:  # noqa: BLE001 - no status bar (tests)
            pass

    def _connect_map_tool_signal(self) -> None:
        if not getattr(self, "_map_tool_connected", False) and self.iface is not None:
            self.iface.mapCanvas().mapToolSet.connect(self._on_map_tool_set)
            self._map_tool_connected = True

    def _toggle_place(self, on: bool) -> None:
        """The Add button: the map tool that adds comments where you click."""
        if self.iface is None:
            return
        canvas = self.iface.mapCanvas()
        if on:
            if not self._confirm_leave() or not self.ensure_register():
                self._set_place_checked(False)
                self._place_target = None      # the next Add is an ordinary one
                return
            if not self.act_show_map.isChecked():
                self.act_show_map.setChecked(True)
            if self.place_tool is None:
                self.place_tool = CommentPlaceTool(canvas, self._route_capture, self._status_hint)
                self.place_tool.placed.connect(self._on_placed)
                self.place_tool.stopped.connect(self._stop_placing)
                self._connect_map_tool_signal()
            if canvas.mapTool() is not self.place_tool:
                self._tool_before_place = canvas.mapTool()
                canvas.setMapTool(self.place_tool)
            self._place_banner()
            if self.place_tool.capture is None and not self._place_target:
                self._message("There is no KP reference line" + (f" ({self.place_tool.problem})"
                              if self.place_tool.problem else "") + ": comments go where you click, without a KP. "
                              "Set the reference line in the KP Mouse Tool to place them by KP.", MESSAGE_WARNING, 6)
            return
        self._place_target = None
        if self.place_tool is not None and canvas.mapTool() is self.place_tool:
            previous = self._tool_before_place
            from ..qgis_compat import is_deleted
            if previous is not None and not is_deleted(previous) and previous is not self.place_tool:
                canvas.setMapTool(previous)
            else:
                canvas.unsetMapTool(self.place_tool)
        self._tool_before_place = None
        if self.banner.property("placing"):
            self._show_banner("")

    def _place_banner(self) -> None:
        target = self.by_id.get(self._place_target or "")
        what = f"comment {model.ref_label(target.get('ref_no'))}" if target else "comments"
        self._show_banner(f"<b>Click the map to place {what}</b>: a click puts it on the route at the nearest KP, "
                          "Shift+click exactly where you click, a drag along the route over a KP range. "
                          "<a href='stop'>Stop</a> (Esc)")
        self.banner.setProperty("placing", True)

    def _set_place_checked(self, on: bool) -> None:
        self.act_place.blockSignals(True)
        self.act_place.setChecked(bool(on))
        self.act_place.blockSignals(False)

    def _stop_placing(self, *_args) -> None:
        if self.act_place.isChecked():
            self.act_place.setChecked(False)
        else:
            self._place_target = None

    def place_on_map(self, comment_id: Optional[str] = None) -> None:
        """Give a general comment a location: the next click on the map places it."""
        cid = comment_id or self.current_id
        if cid not in self.by_id:
            return
        self._place_target = cid
        if self.act_place.isChecked():
            self._place_banner()
        else:
            self.act_place.setChecked(True)

    def _on_placed(self, kind: str, data) -> None:
        capture = self.place_tool.capture if self.place_tool is not None else None
        if not self.isVisible():
            self.show()
        if self._place_target:
            self._assign_location(self._place_target, kind, capture, data)
        else:
            self.add_comment_from_capture(kind, capture, data)

    def _assign_location(self, cid: str, kind: str, capture, data) -> bool:
        """Place a (general) comment where the map was clicked, after asking."""
        comment = self.by_id.get(cid)
        if comment is None or self.store is None:
            self._stop_placing()
            return False
        try:
            values = self._capture_values(kind, capture, data)
        except (ValueError, KeyError, RuntimeError) as exc:
            self._error("Place comment", exc)
            return False
        label = model.ref_label(comment.get("ref_no"))
        answer = QMessageBox.question(self, "Place comment", f"Place comment {label} here?\n\n"
                                      f"{model.location_text(values)}", MESSAGEBOX_YES | MESSAGEBOX_NO, MESSAGEBOX_YES)
        if answer != MESSAGEBOX_YES:
            return False
        changes = {key: values.get(key) for key in set(model.ROUTE_COLUMNS) | set(POSITION_COLUMNS)}
        try:
            self.store.update_comment(cid, changes, expected_version=comment.get("version"))
        except CommentStoreError as exc:
            self._error("Place comment", exc)
            return False
        self._stop_placing()
        self.checker.clear()
        self.reload()
        self._select_ids([cid])
        self._message(f"Comment {label} placed: {model.location_text(values)}.", MESSAGE_SUCCESS, 4)
        return True

    # ------------------------------------------------------------------ import / export
    def import_comments(self) -> None:
        if not self.ensure_register():
            return
        routes: Dict[str, CaptureRoute] = {}

        def route_for(layer) -> CaptureRoute:
            if layer.id() not in routes:
                start = self.start_kp_for(layer) if self.start_kp_for else None
                routes[layer.id()] = CaptureRoute.from_layer(layer, layer.crs(), start)
            return routes[layer.id()]

        def kp_range(layer):
            try:
                route = route_for(layer)
                return route.start_kp_km, route.end_kp_km
            except Exception:  # noqa: BLE001 - shown as row errors ("KPs need a route")
                log_exception("Route Comments: the import route could not be measured")
                return None

        def build(rows, layer):
            route = route_for(layer) if layer is not None and any(r.kind != model.REF_GENERAL for r in rows) \
                else None
            out = []
            for row in rows:
                values = dict(row.values)
                if row.kind == model.REF_GENERAL:
                    ref = model.general_values()
                elif row.kind == model.REF_LOCATION:
                    ref = route.location_from_wgs84(values["lat"], values["lon"]) if route else \
                        location_without_route(values["lat"], values["lon"])
                elif row.kind == model.REF_KP_RANGE:
                    ref = route.range_values(values["kp_km"], values["kp_end_km"])
                else:
                    ref = route.point_values(values["kp_km"])
                values.update(ref)
                out.append(values)
            return out

        dialog = ImportDialog(self, self.set_row["name"], self.fields, CommentStore.statuses_of(self.set_row),
                              self.priorities(), {i.casefold() for i in self.store.known_ids()},
                              self.reference_layer(), kp_range, build)
        if not qt_exec(dialog):
            return
        try:
            with _busy():
                added = self.store.add_comments(self.set_row["set_id"], dialog.result_rows)
        except CommentStoreError as exc:
            self._error("Import", exc)
            return
        self.reload(keep_selection=False)
        self._select_ids([c["comment_id"] for c in added])
        skipped = sum(1 for r in dialog.checked if not r.ok)
        images = sum(int(c.get("attachment_count") or 0) for c in added)
        self._message(f"Imported {len(added)} comment(s) into '{self.set_row['name']}'"
                      + (f" with {images} image(s)" if images else "")
                      + (f"; {skipped} row(s) skipped." if skipped else "."), MESSAGE_SUCCESS, 5)
        if any(c.get("map_image") for c in added):
            # The same checks as ticking Show on map: labels on and able to hold images, and the scale.
            self._prepare_map_images()

    def export_comments(self) -> None:
        if self.store is None or self.set_row is None:
            return
        try:
            total = len(self.store.list_comments())
        except CommentStoreError as exc:
            self._error("Export", exc)
            return
        dialog = ExportDialog(self, {"visible": self.proxy.rowCount(), "set": len(self.comments), "register": total},
                              self.set_row["name"])
        if not qt_exec(dialog):
            return
        scope = dialog.scope()
        folder = str(QSettings().value(f"{SETTINGS}/export_dir", "") or os.path.dirname(self.store.path))
        stem = self.set_row["name"] if scope != "register" else self.store.name
        from ..workbench.schema import sanitize_slug
        path, chosen = QFileDialog.getSaveFileName(self, "Export comments",
                                                   os.path.join(folder, f"{sanitize_slug(stem)}_comments.xlsx"),
                                                   "Excel workbook (*.xlsx);;CSV (*.csv)")
        if not path:
            return
        if not os.path.splitext(path)[1]:
            path += ".csv" if "CSV" in chosen else ".xlsx"
        QSettings().setValue(f"{SETTINGS}/export_dir", os.path.dirname(path))
        try:
            headers, rows, about = self.export_data(scope)
            from .exchange import write_table
            write_table(path, headers, rows, about)
        except (CommentStoreError, OSError, ValueError) as exc:
            self._error("Export", exc)
            return
        self._message(f"Exported {len(rows)} comment(s) to {path}.", MESSAGE_SUCCESS, 5)

    def export_data(self, scope: str):
        """``(headers, rows, about)`` for ``scope``: visible / set / register."""
        sets = {s["set_id"]: s for s in self.store.list_sets()}
        if scope == "register":
            comments = sorted(self.store.list_comments(),
                              key=lambda c: (str(sets.get(c["set_id"], {}).get("name") or "").casefold(),
                                             int(c.get("ref_no") or 0)))
            replies = self.store.replies_by_comment()
            fields = {sid: self.store.list_fields(sid) for sid in sets}
            conditions = {cid: cond for cid, (cond, _n) in self.checker.check_all(comments).items()}
            label = "The whole register (every set)"
        else:
            ids = self.visible_ids() if scope == "visible" else [c["comment_id"] for c in self.comments]
            comments = [self.by_id[cid] for cid in ids if cid in self.by_id]
            replies = self.replies
            fields = {self.set_row["set_id"]: self.fields}
            conditions = {cid: cond for cid, (cond, _n) in self.table_model.conditions.items()}
            label = (f"Visible rows of '{self.set_row['name']}' (search: '{self.search.text()}')"
                     if scope == "visible" else f"All of '{self.set_row['name']}'")
        headers, rows = model.export_rows(comments, {k: v["name"] for k, v in sets.items()}, fields, conditions,
                                          replies)
        about = [("Register", self.store.path), ("Exported", _dt.datetime.now().strftime("%Y-%m-%d %H:%M")),
                 ("Scope", label), ("Rows", str(len(rows))), ("Contents", model.EXPORT_NOTE),
                 ("KPs", "As captured on the route named in each row, with that route's start KP and KP "
                         "convention. They are not recomputed; 'Reference condition' says whether the route "
                         "has changed since."),
                 ("Coordinates", "Latitude/Longitude (WGS84): the comment's point, or the start of a KP range. "
                                 "The geometry column has the full point or range line.")]
        return headers, rows, about

    # ------------------------------------------------------------------ map pick
    def _toggle_pick(self, on: bool) -> None:
        if self.iface is None:
            return
        canvas = self.iface.mapCanvas()
        if on:
            if not self.act_show_map.isChecked():
                self.act_show_map.setChecked(True)
            if self.pick_tool is None:
                self.pick_tool = map_layers.CommentPickTool(canvas, self.layers.visible_layers, self._describe)
                self.pick_tool.picked.connect(self._on_picked)
                self._connect_map_tool_signal()
            canvas.setMapTool(self.pick_tool)
        elif self.pick_tool is not None and canvas.mapTool() is self.pick_tool:
            canvas.unsetMapTool(self.pick_tool)

    def _on_map_tool_set(self, new_tool, _old=None) -> None:
        if self.pick_tool is not None and new_tool is not self.pick_tool and self.act_pick.isChecked():
            self.act_pick.blockSignals(True)
            self.act_pick.setChecked(False)
            self.act_pick.blockSignals(False)
        if self.place_tool is not None and new_tool is not self.place_tool and self.act_place.isChecked():
            # Another map tool took over: adding on the map has stopped.
            self._set_place_checked(False)
            self._place_target = None
            self._tool_before_place = None
            if self.banner.property("placing"):
                self._show_banner("")

    def _describe(self, cid: str) -> str:
        comment = self.by_id.get(cid, {})
        return (f"{model.ref_label(comment.get('ref_no'))} · {comment.get('status') or ''} · "
                f"{model.summary(comment.get('text'), 50)}")

    def _on_picked(self, ids: List[str]) -> None:
        if self._hidden(ids):
            self.clear_filters()
        self._from_map = True
        try:
            self._select_ids(ids)
        finally:
            self._from_map = False
        if ids and not self.isVisible():
            self.show()

    # ------------------------------------------------------------------ misc
    def _show_banner(self, markup: str) -> None:
        self.banner.setProperty("placing", False)
        self.banner.setText(markup)
        self.banner.setVisible(bool(markup))

    def _banner_link(self, link: str) -> None:
        if link == "new":
            self.new_register()
        elif link == "open":
            self.open_register()
        elif link == "clear":
            self.clear_filters()
        elif link == "stop":
            self._stop_placing()
        elif link.startswith("set:"):
            index = self.set_combo.findData(link[4:])
            if index >= 0 and self._confirm_leave():
                self._show_banner("")
                self.set_combo.setCurrentIndex(index)
        elif link == "reload":
            self._dirty = False
            self._show_banner("")
            self.reload()

    def _poll(self) -> None:
        """Pick up changes another project or QGIS committed to the register."""
        if self.store is None or not self.isVisible() or self._editing_position:
            return
        version = self.store.data_version()
        if version == self._data_version or version < 0:
            return
        if self._dirty or self.thread.is_editing() or self.table.state() == QAbstractItemView.State.EditingState:
            self._data_version = version
            self._show_banner("The register was changed elsewhere (another project or QGIS). Saving checks for "
                              "conflicts. <a href='reload'>Reload now</a> (discards your unsaved edits)")
            return
        self.checker.clear()
        self.reload()

    def _update_enabled(self) -> None:
        has_set = self.set_row is not None
        has_comment = self.current_id is not None
        for widget in (self.search, self.filter_button, self.map_button, self.pick_button):
            widget.setEnabled(has_set)
        for action in (self.act_rename_set, self.act_delete_set, self.act_fields, self.act_choices,
                       self.act_export, self.act_duplicate_set):
            action.setEnabled(has_set)
        self.act_renumber.setEnabled(has_set and len(self.comments) > 1)
        self.act_merge_sets.setEnabled(has_set and self.set_combo.count() > 1)
        self.act_import.setEnabled(self.store is not None)
        self.set_combo.setEnabled(self.store is not None)
        self.position_button.setEnabled(has_comment)
        self.save_button.setEnabled(has_comment and self._dirty)
        self.revert_button.setEnabled(has_comment and self._dirty)
        self.delete_button.setEnabled(bool(self.selected_ids()))
        for widget in (self.reply_text, self.reply_button):
            widget.setEnabled(has_comment)
        self.close_button.setEnabled(has_comment and bool(self.close_button.property("target_status")))
        count = self.proxy.rowCount() if has_set else 0
        here = self._current_row()
        self.prev_button.setEnabled(count > 0 and here != 0)
        self.next_button.setEnabled(count > 0 and (here < 0 or here < count - 1))

    def showEvent(self, event):  # noqa: N802 - Qt API
        super().showEvent(event)
        self._map_suspended = False
        root = QgsProject.instance().layerTreeRoot()
        for layer in self.layers.layers():
            node = root.findLayer(layer.id())
            if node is not None and node.customProperty(RESTORE_VISIBILITY, False):
                node.removeCustomProperty(RESTORE_VISIBILITY)
                node.setItemVisibilityChecked(True)
        self._refresh_map()
        if self.act_show_map.isChecked() and self.store is not None and self.selected_ids():
            self._syncing = True
            try:
                self.layers.select(self.selected_ids())
            finally:
                self._syncing = False
        self._update_highlight()
        if not self._poll_timer.isActive():
            self._poll_timer.start()

    def hideEvent(self, event):  # noqa: N802 - Qt API
        self._map_suspended = True
        self._stop_placing()
        self.act_pick.setChecked(False)
        self._update_highlight()
        if self._project_connected and self.store is not None and self.act_show_map.isChecked():
            root = QgsProject.instance().layerTreeRoot()
            for layer in self.layers.layers():
                layer.removeSelection()
                node = root.findLayer(layer.id())
                if node is not None and node.itemVisibilityChecked():
                    node.setItemVisibilityChecked(False)
                    node.setCustomProperty(RESTORE_VISIBILITY, True)
        self._close_previews()
        self._poll_timer.stop()
        self._save_window_state()
        super().hideEvent(event)

    def shutdown(self) -> None:
        """Plugin unload: stop timers, release the map tool and canvas items,
        disconnect from the project and close the register (the map layers
        stay in the project: they read the register directly)."""
        self._close_previews()
        self._save_window_state()
        self._poll_timer.stop()
        self._header_timer.stop()
        self._search_timer.stop()
        if self._project_connected:
            project = QgsProject.instance()
            for signal, slot in ((project.readProject, self._on_project_changed),
                                 (project.layerTreeRoot().visibilityChanged, self._tree_visibility_changed),
                                 (project.layersWillBeRemoved, self._layers_leaving),
                                 (project.cleared, self._on_project_changed),
                                 (project.projectSaved, self._project_saved),
                                 *project_teardown_slots(project, self._stop_placing)):
                try:
                    signal.disconnect(slot)
                except (TypeError, RuntimeError):
                    pass
            self._project_connected = False
        self._disconnect_layers()
        if self.iface is not None and getattr(self, "_map_tool_connected", False):
            try:
                self.iface.mapCanvas().mapToolSet.disconnect(self._on_map_tool_set)
            except (TypeError, RuntimeError):
                pass
            self._map_tool_connected = False
        if self.iface is not None and self.place_tool is not None:
            canvas = self.iface.mapCanvas()
            if canvas.mapTool() is self.place_tool:
                canvas.unsetMapTool(self.place_tool)
            self.place_tool.dispose()
            self.place_tool.deleteLater()
            self.place_tool = None
            self._status_hint("")
        if self.iface is not None and self.pick_tool is not None:
            canvas = self.iface.mapCanvas()
            if canvas.mapTool() is self.pick_tool:
                canvas.unsetMapTool(self.pick_tool)
            self.pick_tool.deleteLater()
            self.pick_tool = None
        if self.highlight is not None:
            self.highlight.clear()
        self.pictures.shutdown()
        self.thumb_cache.clear()
        if self.store is not None:
            self.store.close()


class _OtherSet(set):
    """Chosen values plus "(other)": any value outside the set's own choices."""

    def __init__(self, chosen: set, known: set):
        super().__init__(chosen)
        self.known = known

    def __contains__(self, value) -> bool:
        return set.__contains__(self, value) or value not in self.known
