# -*- coding: utf-8 -*-
"""Cable Route Workbench unified dock.

The workbench is system-first: cable systems contain cable segments; segments
contain an ordered physical make-up plus RPL revisions, while fits and
assessments remain under the RPL they analyse. Reusable assembly definitions
are managed in a secondary catalogue and placed into one or more segments.
"""

from __future__ import annotations

import logging
import os
from typing import Dict, Optional

from ..project_lifecycle import project_teardown_signal_names

from qgis.PyQt.QtCore import QSettings, Qt
from qgis.PyQt.QtGui import QBrush, QColor
from qgis.PyQt.QtWidgets import (
    QDockWidget,
    QFileDialog,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QMenu,
    QMessageBox,
    QPushButton,
    QSplitter,
    QStackedWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)
from qgis.core import QgsProject, QgsVectorLayer

from ..geopackage_health import damage_help
from ..plugin_log import log_exception
from ..qgis_compat import (
    WINDOW_HINT_CLOSE,
    WINDOW_HINT_CUSTOMIZE,
    WINDOW_HINT_MIN_MAX,
    WINDOW_HINT_TITLE,
    WINDOW_TYPE_WINDOW,
)
from .assembly_manager_dock import AssemblyManagerPanel
from .assessment_panel import AssessmentPanel
from .overview_panels import SegmentOverviewPanel, SystemOverviewPanel
from .rpl_manager_dock import RplManagerPanel
from . import schema
from .store import WorkbenchNewerError, WorkbenchStore

KIND_ASSEMBLY = "assembly"
KIND_RPL = "rpl"
KIND_FIT = "fit"
KIND_ASSESSMENT = "assessment"
KIND_GROUP = "group"
KIND_SYSTEM = "system"
KIND_ROUTE = "route"
KIND_MAKEUP = "makeup"
KIND_PLACEMENT = "placement"
KIND_MAKEUP_ITEM = "makeup_item"
KIND_RPL_GROUP = "rpl_group"            # payload: route_id
KIND_ASSEMBLY_GROUP = "assembly_group"  # payload: route_id

GROUP_UNASSIGNED_SEGMENTS = "unassigned_segments"

AMBER = QBrush(QColor(200, 120, 0))

_FLOATING_GEOMETRY_KEY = "SubseaCableTools/Workbench/floating_geometry"
_FLOATING_MODE_KEY = "SubseaCableTools/Workbench/floating"


class WorkbenchDock(QDockWidget):
    def __init__(self, iface, parent=None):
        super().__init__("Cable Route Workbench", parent)
        self.iface = iface
        self._project_layer_sync_muted = False
        self._teardown_muted = False
        self._pending_removed_workbench_layers = set()
        self._migrated_store_path = ""
        self._newer_store_warned = ""   # registry from a newer plugin version, said once
        self._damaged_store_warned = ""  # registry SQLite reports as damaged, said once
        self._compare_dialogs = set()   # open RplCompareDialogs (kept alive)
        self.setObjectName("CableRouteWorkbenchDock")
        self.setAllowedAreas(
            Qt.DockWidgetArea.LeftDockWidgetArea
            | Qt.DockWidgetArea.RightDockWidgetArea
            | Qt.DockWidgetArea.BottomDockWidgetArea
        )
        # Floating on a second monitor is the intended way to use the
        # workbench; give the floating window real minimise/maximise buttons
        # (same pattern as the Planner and Burial Planner docks).
        self.topLevelChanged.connect(self._top_level_changed)

        container = QWidget()
        outer = QVBoxLayout(container)
        splitter = QSplitter(Qt.Orientation.Horizontal)
        outer.addWidget(splitter)

        left = QWidget()
        left_layout = QVBoxLayout(left)

        file_row = QHBoxLayout()
        file_row.addWidget(QLabel("Workbench file:"))
        self.store_label = QLabel("Not connected")
        self.store_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        file_row.addWidget(self.store_label, 1)
        store_btn = QPushButton("File...")
        store_menu = QMenu(store_btn)
        store_menu.addAction("Open existing Workbench...", self._open_existing_workbench)
        store_menu.addAction("Create new Workbench...", self._create_new_workbench)
        store_menu.addAction("Check / recover GeoPackages...", self._check_geopackages)
        store_menu.addSeparator()
        store_menu.addAction("Manage assemblies...", self._manage_assemblies)
        store_menu.addSeparator()
        store_menu.addAction("Cable type colours...", self._edit_cable_type_colours)
        store_menu.addAction("Organise map layers", self._organise_map_layers)
        store_btn.setMenu(store_menu)
        file_row.addWidget(store_btn)
        left_layout.addLayout(file_row)

        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["Workbench", "Detail"])
        self.tree.setColumnWidth(0, 240)
        self.tree.currentItemChanged.connect(self._on_tree_selection)
        policy = getattr(Qt, "CustomContextMenu", None)
        if policy is None:
            policy = Qt.ContextMenuPolicy.CustomContextMenu
        self.tree.setContextMenuPolicy(policy)
        self.tree.customContextMenuRequested.connect(self._show_context_menu)
        left_layout.addWidget(self.tree)

        buttons = QHBoxLayout()
        new_btn = QPushButton("New")
        new_menu = QMenu(new_btn)
        new_menu.addAction("New system...", self._new_system)
        new_menu.addAction("New cable segment...", self._new_route)
        new_menu.addSeparator()
        new_menu.addAction("Import RPL (Excel/CSV)...", self._import_rpl)
        new_menu.addAction("Import path file (.pthmdb)...", self._import_path_file)
        new_menu.addAction("New RPL from route line or points (KML...)...", self._import_rpl_from_line)
        new_menu.addAction("Add RPL from layers...", self._register_rpl)
        new_menu.addSeparator()
        new_menu.addAction("New assembly...", self._new_assembly)
        new_menu.addAction("Manage assemblies...", self._manage_assemblies)
        new_menu.addAction("New assessment...", self._new_assessment)
        new_btn.setMenu(new_menu)
        refresh_btn = QPushButton("Refresh")
        refresh_btn.clicked.connect(lambda: self.refresh_tree(reload_store=True))
        delete_btn = QPushButton("Delete")
        delete_btn.clicked.connect(self._delete_selected)
        buttons.addWidget(new_btn)
        buttons.addWidget(refresh_btn)
        buttons.addWidget(delete_btn)
        left_layout.addLayout(buttons)
        splitter.addWidget(left)

        self.stack = QStackedWidget()
        self.placeholder = QLabel(
            "Select a cable system, cable segment, RPL revision, assembly, fit, or assessment."
        )
        self.placeholder.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.stack.addWidget(self.placeholder)

        self.system_overview = SystemOverviewPanel()
        self.stack.addWidget(self.system_overview)
        self.segment_overview = SegmentOverviewPanel()
        self.stack.addWidget(self.segment_overview)

        self.rpl_panel = RplManagerPanel(iface, embedded=True)
        self.stack.addWidget(self.rpl_panel)
        self.assembly_panel = AssemblyManagerPanel(iface, embedded=True)
        self.stack.addWidget(self.assembly_panel)
        self.assembly_panel.ensure_store_file = self._ensure_workbench_file
        self.rpl_panel.ensure_store_file = self._ensure_workbench_file
        self.assessment_panel = AssessmentPanel(iface, embedded=True)
        self.stack.addWidget(self.assessment_panel)

        # All embedded panels operate on the same registry cache.  Apart from
        # avoiding duplicate OGR reads, this means a save in one panel is
        # immediately visible when the entity tree refreshes.
        self.assembly_panel.store = self.rpl_panel.store
        self.assembly_panel.store_provider = self._store
        self.assessment_panel.set_store(self.rpl_panel.store)

        splitter.addWidget(self.stack)
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([320, 900])
        self.setWidget(container)

        self.rpl_panel.rpls_changed.connect(self.refresh_tree)
        self.rpl_panel.fits_changed.connect(self.refresh_tree)
        self.rpl_panel.model_changed.connect(self.assembly_panel.invalidate_rpl_cache)
        self.rpl_panel.extract_assembly_requested.connect(self._extract_assembly_from_rpl)
        self.assembly_panel.assemblies_changed.connect(self.refresh_tree)
        self.assembly_panel.assembly_saved.connect(lambda _id: self._refresh_labels())
        self.assessment_panel.assessments_changed.connect(self.refresh_tree)
        self.system_overview.importSegmentRequested.connect(self._import_for_system)
        self.system_overview.topologyChanged.connect(self._on_topology_changed)
        self.system_overview.componentActivated.connect(self._open_schematic_component)
        self.segment_overview.openRevisionRequested.connect(self._open_rpl_id)
        self.segment_overview.importRevisionRequested.connect(self._import_for_route)
        self.segment_overview.extractAssemblyRequested.connect(self._extract_assembly_from_rpl)
        self.segment_overview.fitAssemblyRequested.connect(self._fit_rpl_id)
        self.segment_overview.assessmentRequested.connect(self._assess_rpl_id)
        self.segment_overview.topologyRequested.connect(self._open_topology_for_route)
        self.segment_overview.addAssemblyRequested.connect(self._add_assembly_to_segment)
        self.segment_overview.createAssemblyRequested.connect(self._create_assembly_for_segment)
        self.segment_overview.removeMakeupItemRequested.connect(self._remove_makeup_item)
        self.segment_overview.openAssemblyRequested.connect(self._open_assembly_id)
        self.segment_overview.zoomToPositionRequested.connect(self._zoom_to_position)
        self._connect_project_layer_sync()

        self.refresh_tree()

    # ------------------------------------------------- window management --
    def apply_saved_window_mode(self) -> None:
        """Open as a floating window by default.

        Honours the user's last choice (same pattern as the Burial Planner):
        re-docking it and closing makes the next open docked again; floating
        (the default) restores the saved monitor/size via
        ``_top_level_changed``.
        """
        if bool(QSettings().value(_FLOATING_MODE_KEY, True, type=bool))                 and not self.isFloating():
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
                except (TypeError, RuntimeError):  # unreadable saved geometry
                    log_exception("Workbench: saved window geometry ignored",
                                  level=logging.DEBUG)
            else:
                self.resize(1200, 780)

    def _save_window_state(self) -> None:
        try:
            settings = QSettings()
            settings.setValue(_FLOATING_MODE_KEY, self.isFloating())
            if self.isFloating():
                settings.setValue(_FLOATING_GEOMETRY_KEY, self.saveGeometry())
        except RuntimeError:  # dock already being destroyed
            log_exception("Workbench: window state not saved", level=logging.DEBUG)

    # ------------------------------------------------------ layer sync --
    def _project_sync_signal_slots(self):
        project = QgsProject.instance()
        pairs = [
            *((project, name, self._on_project_teardown_starts)
              for name in project_teardown_signal_names(project)),
            (project, "cleared", self._on_project_teardown_done),
            (project, "layerWillBeRemoved", self._on_project_layers_will_be_removed),
            (project, "layersWillBeRemoved", self._on_project_layers_will_be_removed),
            (project, "layersRemoved", self._on_project_layers_removed),
        ]
        if self.iface is not None:
            pairs.append((self.iface, "projectRead", self._on_project_switched))
            pairs.append((self.iface, "newProjectCreated", self._on_project_switched))
        return pairs

    def _connect_project_layer_sync(self):
        for obj, signal_name, slot in self._project_sync_signal_slots():
            try:
                getattr(obj, signal_name).connect(slot)
            except (AttributeError, TypeError, RuntimeError):
                # The Workbench would silently stop tracking layer removal /
                # project switches: record why.
                log_exception(f"Workbench: cannot follow the project's {signal_name} signal")

    def _disconnect_project_layer_sync(self):
        for obj, signal_name, slot in self._project_sync_signal_slots():
            try:
                getattr(obj, signal_name).disconnect(slot)
            except (AttributeError, TypeError, RuntimeError):
                pass  # never connected, or the sender is already gone

    def _on_project_teardown_starts(self, *_args):
        # The project is being cleared (New, Close, or opening another
        # project): every layer goes away, and that must NOT be treated as the
        # user deleting workbench layers.
        self._teardown_muted = True
        self._pending_removed_workbench_layers.clear()
        # Its layers still exist: hand the map back and forget its registry
        # now. Nothing is opened or written here; the next project's registry
        # is resolved once that project is ready (projectRead /
        # newProjectCreated). After Close the dock stays empty.
        self._release_project()

    def _on_project_teardown_done(self, *_args):
        self._teardown_muted = False
        self._pending_removed_workbench_layers.clear()

    def _on_project_switched(self, *_args):
        # A different project is now active: drop any stale state and rebuild
        # the tree from that project's workbench store. A project that has
        # never used the Workbench only lists the registry found for it.
        self._teardown_muted = False
        self._pending_removed_workbench_layers.clear()
        self._release_project()  # in case aboutToBeCleared was not seen
        self.refresh_tree()

    def _release_project(self) -> None:
        """Drop everything shown or held for the current project (idempotent):
        runs, edit mode, the panels' registry and the open views."""
        self.assessment_panel.release_project()
        self.rpl_panel.release_project()
        self.assembly_panel.release_project()
        self.system_overview.load_system(None, "")
        self.segment_overview.load_segment(None, "")
        dialogs, self._compare_dialogs = list(self._compare_dialogs), set()
        for dialog in dialogs:
            dialog.close()
            dialog.deleteLater()
        self.tree.blockSignals(True)
        self.tree.clear()
        self.tree.blockSignals(False)
        self.stack.setCurrentWidget(self.placeholder)
        self._migrated_store_path = ""
        self._update_store_label(None)

    @staticmethod
    def _is_project_teardown(args) -> bool:
        """True when this removal covers every layer in the project.

        ``QgsProject.clear()`` removes all layers in one batch; a user delete
        never does. Belt-and-braces for QGIS builds without the
        ``aboutToBeCleared`` signal.
        """
        project = QgsProject.instance()
        all_ids = set(project.mapLayers().keys())
        if not all_ids:
            return False
        removed_ids = set()
        for item in _flatten_signal_args(args):
            if isinstance(item, str):
                removed_ids.add(item)
            elif hasattr(item, "id"):
                try:
                    removed_ids.add(item.id())
                except RuntimeError:
                    pass  # layer object already deleted
        return all_ids <= removed_ids

    def _on_project_layers_will_be_removed(self, *args):
        if self._project_layer_sync_muted or self._teardown_muted:
            return
        if self._is_project_teardown(args):
            self._teardown_muted = True
            self._pending_removed_workbench_layers.clear()
            return
        store = self._store()
        if store is None or not store.exists():
            return
        for layer_name in _workbench_layer_names_from_signal(args, store.gpkg_path):
            self._pending_removed_workbench_layers.add(layer_name)

    def _on_project_layers_removed(self, *_args):
        # Whatever else this removal means, an edit session bound to deleted
        # layers (e.g. of an issued revision, whose registry row is kept) must
        # not linger — its C++ objects are gone.
        self.rpl_panel.drop_dead_sync()
        if self._teardown_muted:
            # Teardown flagged from the will-be-removed heuristic; the project
            # signals (cleared/projectRead) reset the flag too, but do it here
            # so a lone removeAllMapLayers() cannot leave the sync muted.
            self._teardown_muted = False
            self._pending_removed_workbench_layers.clear()
            return
        if self._project_layer_sync_muted:
            self._pending_removed_workbench_layers.clear()
            return
        if not self._pending_removed_workbench_layers:
            return
        layer_names = set(self._pending_removed_workbench_layers)
        self._pending_removed_workbench_layers.clear()
        self._delete_registry_for_removed_project_layers(layer_names)

    def _delete_registry_for_removed_project_layers(self, layer_names):
        store = self._store()
        if store is None or not store.exists():
            return
        removed_rpl_ids = set()
        removed_fit_ids = set()
        removed_assessment_ids = set()
        sibling_layers = set()

        rpls = store.list_rpls()
        for rpl in rpls:
            if rpl.get("points_layer") in layer_names or rpl.get("lines_layer") in layer_names:
                if rpl.get("status") == schema.STATUS_ISSUED:
                    # Issued revisions are read-only records: removing their
                    # layers from the project must never destroy the registry
                    # entry. The layers stay in the gpkg and can be re-added.
                    continue
                rpl_id = rpl.get("rpl_id") or ""
                sibling_layers.update(self._rpl_project_layer_names(store, rpl_id))
                removed_rpl_ids.add(rpl_id)

        for fit in store.list_fits():
            fit_id = fit.get("fit_id") or ""
            if fit_id in removed_fit_ids:
                continue
            names = set(self._fit_project_layer_names(store, fit))
            if names.intersection(layer_names):
                sibling_layers.update(names)
                removed_fit_ids.add(fit_id)

        for assessment in store.list_assessments():
            assessment_id = assessment.get("assessment_id") or ""
            if assessment.get("ranges_layer") in layer_names:
                sibling_layers.add(assessment.get("ranges_layer"))
                removed_assessment_ids.add(assessment_id)

        for rpl_id in removed_rpl_ids:
            store.delete_rpl(rpl_id)
        for fit_id in removed_fit_ids:
            store.delete_fit(fit_id)
        for assessment_id in removed_assessment_ids:
            store.delete_assessment(assessment_id)

        sibling_layers.difference_update(layer_names)
        if sibling_layers:
            self._remove_project_layers(sibling_layers)
        self._clear_deleted_panel_state(removed_rpl_ids, removed_fit_ids, removed_assessment_ids)
        self.refresh_tree()

    def _remove_project_layers(self, layer_names):
        store = self._store()
        if store is None:
            return
        layer_ids = _project_layer_ids_for_names(store.gpkg_path, layer_names)
        if not layer_ids:
            return
        self._project_layer_sync_muted = True
        try:
            QgsProject.instance().removeMapLayers(layer_ids)
        finally:
            self._project_layer_sync_muted = False

    def _clear_deleted_panel_state(self, removed_rpl_ids, removed_fit_ids=None, removed_assessment_ids=None):
        removed_fit_ids = removed_fit_ids or set()
        removed_assessment_ids = removed_assessment_ids or set()
        current_id = self.rpl_panel.current_rpl.get("rpl_id") if self.rpl_panel.current_rpl else None
        if current_id in removed_rpl_ids:
            if self.rpl_panel.edit_btn.isChecked():
                self.rpl_panel.edit_btn.setChecked(False)
            self.rpl_panel.current_rpl = None
            self.rpl_panel.model = None
            self.rpl_panel.sync = None
            self.rpl_panel._refresh_tables()
            self.stack.setCurrentWidget(self.placeholder)
        current_fit_id = (
            self.assembly_panel._fit_row.get("fit_id")
            if self.assembly_panel._fit_row else None
        )
        if current_fit_id in removed_fit_ids:
            self.assembly_panel.set_fit_context(None)
            if self.stack.currentWidget() is self.assembly_panel:
                self.stack.setCurrentWidget(self.placeholder)
        current_assessment_id = (
            self.assessment_panel.assessment.get("assessment_id")
            if self.assessment_panel.assessment else None
        )
        if current_assessment_id in removed_assessment_ids:
            self.assessment_panel.abandon_run()
            self.assessment_panel.assessment = None
            self.assessment_panel.rpl_id = None
            if self.stack.currentWidget() is self.assessment_panel:
                self.stack.setCurrentWidget(self.placeholder)

    def _rpl_project_layer_names(self, store, rpl_id: str):
        rpl = store.get_rpl(rpl_id) or {}
        names = [rpl.get("points_layer"), rpl.get("lines_layer")]
        for fit in store.list_fits(rpl_id=rpl_id):
            names.extend(self._fit_project_layer_names(store, fit))
        for assessment in store.list_assessments(rpl_id):
            names.append(assessment.get("ranges_layer"))
        return [name for name in names if name]

    def _assembly_project_layer_names(self, store, assembly_id: str):
        names = []
        for fit in store.list_fits(assembly_id=assembly_id):
            names.extend(self._fit_project_layer_names(store, fit))
        return [name for name in names if name]

    def _fit_project_layer_names(self, store, fit):
        assembly, _items = store.get_assembly(fit.get("assembly_id") or "")
        rpl = store.get_rpl(fit.get("rpl_id") or "")
        if not assembly or not rpl:
            return []
        fit_name = f"{assembly.get('name')}_{rpl.get('name')}"
        return [
            schema.fit_bodies_layer_name(fit_name),
            schema.fit_sections_layer_name(fit_name),
        ]

    # ------------------------------------------------------------- tree --
    def _store(self):
        self.rpl_panel._open_store()
        store = self.rpl_panel.store
        if store is not None and store.exists():
            path = os.path.normcase(os.path.abspath(store.gpkg_path))
            if path != self._migrated_store_path:
                from .system_topology import assign_system_ids

                # Housekeeping, not the user's work: it must not record the
                # registry in a project that only lists it.
                try:
                    with store.quiet_commits():
                        store.migrate()
                        assign_system_ids(store)
                    self._migrated_store_path = path
                except WorkbenchNewerError as exc:
                    # Listed but never written (the store refuses writes).
                    if path != self._newer_store_warned:
                        self._newer_store_warned = path
                        QMessageBox.warning(self, "Cable Route Workbench", str(exc))
        self._share_store(store)
        return store

    def _share_store(self, store) -> None:
        """Point every embedded panel at the dock's registry (see __init__)."""
        if self.assembly_panel.store is not store:
            self.assembly_panel.store = store
            self.assembly_panel.invalidate_rpl_cache()
        if self.assessment_panel.store is not store:
            self.assessment_panel.set_store(store)

    def _check_geopackages(self):
        from ..geopackage_health_dialog import GeoPackageHealthDialog

        store = self.rpl_panel.store
        path = store.gpkg_path if store is not None else self._workbench_dialog_folder()
        GeoPackageHealthDialog(path, self, tool="Cable Route Workbench",
                               open_hint="File → Open existing Workbench").exec()

    def _warn_if_damaged(self, store) -> bool:
        """Say once per file why a damaged registry shows as not connected."""
        damage = getattr(store, "damage", "") if store is not None else ""
        if not damage:
            return False
        path = os.path.normcase(os.path.abspath(store.gpkg_path))
        if path != self._damaged_store_warned:
            self._damaged_store_warned = path
            QMessageBox.warning(
                self, "Cable Route Workbench",
                f"The Workbench file could not be read.\n{store.gpkg_path}\n\n{damage}\n\n"
                + damage_help("File"))
        return True

    def _update_store_label(self, store, rpl_count=None):
        if self._warn_if_damaged(store):
            self.store_label.setText(f"{os.path.basename(store.gpkg_path)} (damaged)")
            self.store_label.setToolTip(
                f"{os.path.abspath(store.gpkg_path)}\nSQLite reports this file as damaged. "
                "Use File → Check / recover GeoPackages.")
            return
        if store is None or not store.exists():
            self.store_label.setText("Not connected")
            self.store_label.setToolTip(
                "No Workbench registry was found. Use File to open an existing GeoPackage."
            )
            return
        try:
            count = len(store.list_rpls()) if rpl_count is None else int(rpl_count)
        except Exception:
            log_exception(f"Workbench: could not read the registry in {store.gpkg_path}")
            count = 0
        suffix = "RPL" if count == 1 else "RPLs"
        self.store_label.setText(f"{os.path.basename(store.gpkg_path)} ({count} {suffix})")
        self.store_label.setToolTip(os.path.abspath(store.gpkg_path))

    def _workbench_dialog_folder(self) -> str:
        store = self.rpl_panel.store
        if store is not None and store.gpkg_path:
            return os.path.dirname(os.path.abspath(store.gpkg_path))
        project_file = QgsProject.instance().fileName() or ""
        return os.path.dirname(os.path.abspath(project_file)) if project_file else ""

    def _open_existing_workbench(self):
        if not self._can_switch_workbench():
            return
        path, _selected_filter = QFileDialog.getOpenFileName(
            self,
            "Open existing Cable Route Workbench",
            self._workbench_dialog_folder(),
            "GeoPackage (*.gpkg);;All files (*.*)",
        )
        if not path:
            return
        self._activate_workbench(path)

    def _create_new_workbench(self):
        if not self._can_switch_workbench():
            return
        from ..project_storage import choose_new_gpkg
        from .store import default_project_gpkg_path

        path = choose_new_gpkg(self, "Create Cable Route Workbench",
                               default_project_gpkg_path(prefer_existing=False))
        if not path:
            return False
        try:
            store = self._prepare_workbench(path, create=True)
        except Exception as exc:
            QMessageBox.warning(self, "Create Workbench", f"Could not create the Workbench:\n{exc}")
            return False
        return self._switch_workbench(store)

    def _ensure_workbench_file(self):
        """First write chooses a file; a missing saved file must be located."""
        from .store import project_gpkg_path

        store = self._store()
        if store is not None and store.exists():
            return True
        if project_gpkg_path():
            QMessageBox.information(self, "Cable Route Workbench", "The saved Workbench file is unavailable. "
                                    "Use File → Open existing Workbench to select its new location.")
            return False
        return bool(self._create_new_workbench())

    @staticmethod
    def _prepare_workbench(path: str, create: bool = False):
        """Validate before migration so an unrelated GeoPackage is untouched."""
        store = WorkbenchStore(os.path.abspath(path))
        if create:
            store.ensure_created()
        elif not store.exists():
            if store.damage:
                raise ValueError(f"{os.path.basename(path)} could not be read ({store.damage}).\n\n"
                                 + damage_help("File"))
            raise ValueError(
                "This GeoPackage is not a Cable Route Workbench registry. "
                "Choose the Workbench file containing its registry tables, not an exported layer."
            )
        store.migrate()
        return store

    def _activate_workbench(self, path: str):
        if not self._can_switch_workbench():
            return False
        try:
            store = self._prepare_workbench(path)
        except Exception as exc:
            QMessageBox.warning(self, "Open Workbench", str(exc))
            return False
        return self._switch_workbench(store)

    def _can_switch_workbench(self) -> bool:
        self.rpl_panel.drop_dead_sync()
        if self.rpl_panel.sync is None or not self.rpl_panel.sync.is_dirty():
            return True
        QMessageBox.information(
            self,
            "Open Workbench",
            "Save or discard the open RPL edits before switching Workbench files.",
        )
        return False

    def _switch_workbench(self, store) -> bool:
        if not self._can_switch_workbench():
            return False

        old_store = self.rpl_panel.store
        old_path = old_store.gpkg_path if old_store is not None else ""
        new_path = store.gpkg_path
        from ..project_storage import repair_project_layers, stored_project_path
        project = QgsProject.instance()
        previous = stored_project_path(project, "workbench_gpkg") or old_path
        repair_project_layers(project, previous, new_path)

        # Remove only layers registered by the old Workbench, and mute the
        # normal layer-removal synchroniser so switching files never deletes
        # registry records.
        if old_store is not None and old_store.exists() \
                and os.path.normcase(os.path.abspath(old_path)) != os.path.normcase(os.path.abspath(new_path)):
            old_names = set()
            for rpl in old_store.list_rpls():
                old_names.update(
                    name for name in (rpl.get("points_layer"), rpl.get("lines_layer")) if name
                )
            for fit in old_store.list_fits():
                old_names.update(self._fit_project_layer_names(old_store, fit))
            old_names.update(
                row.get("ranges_layer") for row in old_store.list_assessments()
                if row.get("ranges_layer")
            )
            self._remove_project_layers(old_names)

        from .project_layers import restore_workbench_layers
        from .store import set_project_gpkg_path

        set_project_gpkg_path(new_path)
        self._release_project()
        self.rpl_panel.set_store(store)
        self._migrated_store_path = os.path.normcase(os.path.abspath(new_path))
        self._share_store(store)

        restore_workbench_layers(QgsProject.instance())
        self.refresh_tree()
        return True

    def refresh_tree(self, reload_store: bool = False):
        current = self._current_ref()
        self.tree.blockSignals(True)
        self.tree.clear()

        store = self._store()
        if reload_store and store is not None:
            store.clear_cache()
            from .rpl_summary import invalidate_rpl_summary
            invalidate_rpl_summary()
            if not store.newer_version_message():
                from .system_topology import assign_system_ids
                with store.quiet_commits():
                    assign_system_ids(store)
        rpl_rows = store.list_rpls() if store is not None and store.exists() else []
        self._update_store_label(store, len(rpl_rows))
        assemblies = {}

        if store is not None and store.exists():
            assemblies = {r.get("assembly_id"): r for r in store.list_assemblies()}
            assessments = store.list_assessments()
            routes = store.list_routes()
            systems = {r.get("system_id"): r for r in store.list_systems()}
            makeups = store.list_makeups()
            makeup_items = store.read_table(schema.TABLE_MAKEUP_ITEM)
            makeups_by_route: Dict[str, list] = {}
            for makeup in makeups:
                makeups_by_route.setdefault(
                    makeup.get("route_id") or "", []).append(makeup)
            for rows in makeups_by_route.values():
                rows.sort(key=schema.revision_sort_key)
            makeup_items_by_id: Dict[str, list] = {}
            for makeup_item in makeup_items:
                makeup_items_by_id.setdefault(
                    makeup_item.get("makeup_id") or "", []).append(makeup_item)
            for items in makeup_items_by_id.values():
                items.sort(key=lambda row: int(row.get("seq") or 0))
            revisions_by_route: Dict[str, list] = {}
            for rpl in rpl_rows:
                revisions_by_route.setdefault(rpl.get("route_id") or "", []).append(rpl)
            for revisions in revisions_by_route.values():
                revisions.sort(key=schema.revision_sort_key)
            assessments_by_rpl: Dict[str, list] = {}
            for assessment in assessments:
                assessments_by_rpl.setdefault(
                    assessment.get("rpl_id") or "", []).append(assessment)
            segment_counts: Dict[str, int] = {}
            for route in routes:
                system_id = route.get("system_id") or ""
                segment_counts[system_id] = segment_counts.get(system_id, 0) + 1
            system_nodes: Dict[str, QTreeWidgetItem] = {}

            for system in sorted(systems.values(), key=lambda r: r.get("name") or ""):
                system_id = system.get("system_id") or ""
                count = segment_counts.get(system_id, 0)
                detail = f"{count} cable segment" + ("" if count == 1 else "s")
                item = QTreeWidgetItem([system.get("name") or "System", detail])
                item.setData(0, Qt.ItemDataRole.UserRole, (KIND_SYSTEM, system_id))
                self.tree.addTopLevelItem(item)
                item.setExpanded(True)
                system_nodes[system_id] = item

            unassigned_item = None
            for route in routes:
                system_id = route.get("system_id") or ""
                parent = system_nodes.get(system_id)
                if parent is None:
                    if unassigned_item is None:
                        count = segment_counts.get("", 0)
                        detail = f"{count} cable segment" + ("" if count == 1 else "s")
                        unassigned_item = QTreeWidgetItem(["Unassigned cable segments", detail])
                        unassigned_item.setData(
                            0, Qt.ItemDataRole.UserRole,
                            (KIND_GROUP, GROUP_UNASSIGNED_SEGMENTS),
                        )
                        self.tree.addTopLevelItem(unassigned_item)
                        unassigned_item.setExpanded(True)
                    parent = unassigned_item
                self._add_route_item(
                    parent, route, assemblies,
                    revisions_by_route.get(route.get("route_id") or "", []),
                    assessments_by_rpl,
                    makeups_by_route.get(route.get("route_id") or "", []),
                    makeup_items_by_id)

        self.tree.blockSignals(False)

        self.rpl_panel.refresh_rpl_list(rpl_rows)
        self.assembly_panel.refresh_assembly_list(list(assemblies.values()) if store and store.exists() else [])
        if current is not None:
            self._select_ref(current)

    def _add_route_item(self, parent, route, assemblies, revisions,
                        assessments_by_rpl, makeups, makeup_items_by_id):
        route_id = route.get("route_id") or ""
        current_makeup = makeups[-1] if makeups else None
        current_items = (makeup_items_by_id.get(
            current_makeup.get("makeup_id") or "", []) if current_makeup else [])
        placement_count = sum(
            1 for item in current_items if item.get("kind") == "assembly")
        detail = (
            f"{len(revisions)} RPL revision" + ("" if len(revisions) == 1 else "s")
            + f" · {placement_count} assembl"
            + ("y" if placement_count == 1 else "ies"))
        route_item = QTreeWidgetItem([route.get("name") or "Cable segment", detail])
        route_item.setData(0, Qt.ItemDataRole.UserRole, (KIND_ROUTE, route_id))
        parent.addChild(route_item)

        rpl_group = QTreeWidgetItem(
            ["RPL", f"{len(revisions)} revision" + ("" if len(revisions) == 1 else "s")])
        rpl_group.setData(0, Qt.ItemDataRole.UserRole, (KIND_RPL_GROUP, route_id))
        route_item.addChild(rpl_group)

        assembly_group = QTreeWidgetItem(
            ["Assembly",
             f"{len(makeups)} revision" + ("" if len(makeups) == 1 else "s")])
        assembly_group.setData(
            0, Qt.ItemDataRole.UserRole, (KIND_ASSEMBLY_GROUP, route_id))
        route_item.addChild(assembly_group)

        for makeup in makeups:
            makeup_items = makeup_items_by_id.get(makeup.get("makeup_id") or "", [])
            count = sum(1 for item in makeup_items if item.get("kind") == "assembly")
            total_m = sum(
                _placement_length_m(
                    item, assemblies.get(item.get("assembly_id")) or {})
                for item in makeup_items if item.get("kind") == "assembly")
            status = makeup.get("status") or schema.STATUS_DRAFT
            if status == schema.STATUS_ISSUED:
                status = "issued [locked]"
            makeup_node = QTreeWidgetItem([
                makeup.get("rev_label") or makeup.get("name") or "Make-up",
                f"{count} assembl{'y' if count == 1 else 'ies'}"
                f" · {total_m / 1000.0:.3f} km · {status}",
            ])
            makeup_node.setData(
                0, Qt.ItemDataRole.UserRole,
                (KIND_MAKEUP, makeup.get("makeup_id") or ""))
            assembly_group.addChild(makeup_node)
            for makeup_item in makeup_items:
                if makeup_item.get("kind") == "assembly":
                    assembly = assemblies.get(makeup_item.get("assembly_id")) or {}
                    direction = "A→B" if int(makeup_item.get("direction") or 1) >= 0 else "B→A"
                    length_km = _placement_length_m(makeup_item, assembly) / 1000.0
                    child = QTreeWidgetItem([
                        assembly.get("name") or makeup_item.get("name") or "Assembly",
                        f"{length_km:.3f} km · {direction}",
                    ])
                    child.setData(
                        0, Qt.ItemDataRole.UserRole,
                        (KIND_PLACEMENT, makeup_item.get("makeup_item_id") or ""))
                else:
                    child = QTreeWidgetItem([
                        makeup_item.get("name") or "Joint", "assembly joint"])
                    child.setData(
                        0, Qt.ItemDataRole.UserRole,
                        (KIND_MAKEUP_ITEM, makeup_item.get("makeup_item_id") or ""))
                makeup_node.addChild(child)
            makeup_node.setExpanded(True)
        rpl_group.setExpanded(True)
        assembly_group.setExpanded(True)

        for rpl in revisions:
            status = rpl.get("status") or schema.STATUS_DRAFT
            kind = (rpl.get("kind") or "").replace("_", " ")
            if status == schema.STATUS_ISSUED:
                status = "issued [locked]"
            revision = rpl.get("rev_label") or "unlabelled"
            rpl_item = QTreeWidgetItem([
                rpl.get("name") or "?", f"{revision} - {kind} - {status}"])
            rpl_item.setData(0, Qt.ItemDataRole.UserRole, (KIND_RPL, rpl.get("rpl_id")))
            rpl_group.addChild(rpl_item)

            for assessment in assessments_by_rpl.get(rpl.get("rpl_id") or "", []):
                status = assessment.get("status") or "not run"
                a_item = QTreeWidgetItem([assessment.get("name") or "Assessment", status])
                a_item.setData(0, Qt.ItemDataRole.UserRole,
                               (KIND_ASSESSMENT, assessment.get("assessment_id")))
                if status in ("", "not run", "stale"):
                    a_item.setForeground(1, AMBER)
                rpl_item.addChild(a_item)

    def _refresh_labels(self):
        self.refresh_tree()

    def _current_ref(self):
        item = self.tree.currentItem()
        if item is None:
            return None
        return item.data(0, Qt.ItemDataRole.UserRole)

    def _select_ref(self, ref):
        def walk(item):
            if item.data(0, Qt.ItemDataRole.UserRole) == ref:
                return item
            for i in range(item.childCount()):
                found = walk(item.child(i))
                if found is not None:
                    return found
            return None

        for i in range(self.tree.topLevelItemCount()):
            found = walk(self.tree.topLevelItem(i))
            if found is not None:
                self.tree.setCurrentItem(found)
                return

    # -------------------------------------------------------- selection --
    def _on_tree_selection(self, current, _previous=None):
        self.assembly_panel.browser.setVisible(False)
        ref = current.data(0, Qt.ItemDataRole.UserRole) if current is not None else None
        if not ref or ref[0] == KIND_GROUP:
            self.stack.setCurrentWidget(self.placeholder)
            return
        kind, entity_id = ref[0], ref[1]

        if kind == KIND_SYSTEM:
            store = self._store()
            self.system_overview.load_system(store, entity_id)
            self.stack.setCurrentWidget(self.system_overview)
        elif kind == KIND_ROUTE:
            store = self._store()
            self.segment_overview.load_segment(store, entity_id)
            self.stack.setCurrentWidget(self.segment_overview)
        elif kind == KIND_RPL_GROUP:
            store = self._store()
            if store:
                self.segment_overview.load_segment(store, entity_id)
                self.stack.setCurrentWidget(self.segment_overview)
        elif kind in (KIND_ASSEMBLY_GROUP, KIND_MAKEUP, KIND_MAKEUP_ITEM):
            store = self._store()
            if kind == KIND_ASSEMBLY_GROUP:
                route_id = entity_id
            elif kind == KIND_MAKEUP:
                route_id = self._route_for_makeup(entity_id)
            else:
                route_id = self._route_for_makeup_item(entity_id)
            if store and route_id:
                self.segment_overview.load_segment(store, route_id)
                self.segment_overview.views.setCurrentIndex(0)
                self.segment_overview.detail_tables.setCurrentIndex(0)
                self.stack.setCurrentWidget(self.segment_overview)
        elif kind == KIND_PLACEMENT:
            item = self._makeup_item(entity_id)
            if item and item.get("assembly_id"):
                self._open_assembly_id(item.get("assembly_id") or "")
        elif kind == KIND_RPL:
            self.rpl_panel.select_rpl(entity_id)
            self.stack.setCurrentWidget(self.rpl_panel)
        elif kind == KIND_ASSEMBLY:
            self._open_assembly_id(entity_id)
        elif kind == KIND_FIT:
            store = self._store()
            fit_row = next(
                (f for f in store.list_fits() if f.get("fit_id") == entity_id), None
            ) if store else None
            if fit_row is not None:
                self.assembly_panel.select_assembly(fit_row.get("assembly_id") or "")
                self.assembly_panel.set_fit_context(fit_row)
                self.rpl_panel.select_rpl(fit_row.get("rpl_id") or "")
            self.stack.setCurrentWidget(self.assembly_panel)
        elif kind == KIND_ASSESSMENT:
            store = self._store()
            row = store.get_assessment(entity_id) if store else None
            if row is not None:
                self.assessment_panel.load_assessment(store, row)
                self.stack.setCurrentWidget(self.assessment_panel)

    # ----------------------------------------------------- context menu --
    def _show_context_menu(self, pos):
        item = self.tree.itemAt(pos)
        ref = item.data(0, Qt.ItemDataRole.UserRole) if item is not None else None
        menu = QMenu(self)
        if not ref:
            menu.addAction("New system...", self._new_system)
            menu.addAction("New cable segment...", self._new_route)
            menu.addAction("Import RPL (Excel/CSV)...", self._import_rpl)
            menu.addAction("Import path file (.pthmdb)...", self._import_path_file)
        elif ref[0] == KIND_GROUP and ref[1] == GROUP_UNASSIGNED_SEGMENTS:
            menu.addAction("New system...", self._new_system)
            menu.addAction("New cable segment...", self._new_route)
            menu.addAction("Import RPL (Excel/CSV)...", self._import_rpl)
            menu.addAction("Import path file (.pthmdb)...", self._import_path_file)
            menu.addAction("Add RPL from layers...", self._register_rpl)
        elif ref[0] == KIND_SYSTEM:
            menu.addAction("New cable segment...", self._new_route)
            menu.addAction("Import RPL (Excel/CSV)...", self._import_rpl)
            menu.addAction("Import path file (.pthmdb)...", self._import_path_file)
            menu.addSeparator()
            menu.addAction("Add BU / node...",
                           lambda _checked=False, sid=ref[1]: self._add_node_for_system(sid))
            menu.addAction("Connect endpoints...",
                           lambda _checked=False, sid=ref[1]: self._connect_for_system(sid))
            menu.addAction("Show schematic",
                           lambda _checked=False, sid=ref[1]: self._show_system_schematic(sid))
            menu.addSeparator()
            menu.addAction("Rename system...", self._rename_system)
            menu.addAction("Delete system", self._delete_selected)
        elif ref[0] == KIND_ROUTE:
            menu.addAction("Add existing assembly...", self._add_assembly_to_selected_segment)
            menu.addAction("Create assembly for segment...", self._create_assembly_for_selected_segment)
            menu.addSeparator()
            menu.addAction("New RPL revision...", self._new_rpl_revision)
            menu.addAction("Import RPL (Excel/CSV)...", self._import_rpl)
            menu.addAction("Import path file (.pthmdb)...", self._import_path_file)
            menu.addAction("New RPL from route line or points (KML...)...", self._import_rpl_from_line)
            menu.addAction("Add RPL from layers...", self._register_rpl)
            menu.addAction("Fit assembly...", self._fit_selected_rpl)
            menu.addAction("New assessment...", self._new_assessment)
            self._add_assign_system_menu(menu)
            menu.addAction("Rename cable segment...", self._rename_route)
            menu.addAction("Delete cable segment", self._delete_selected)
        elif ref[0] == KIND_RPL_GROUP:
            menu.addAction("New RPL revision...", self._new_rpl_revision)
            menu.addAction("Import RPL (Excel/CSV)...", self._import_rpl)
            menu.addAction("Import path file (.pthmdb)...", self._import_path_file)
            menu.addAction("New RPL from route line or points (KML...)...", self._import_rpl_from_line)
            menu.addAction("Add RPL from layers...", self._register_rpl)
        elif ref[0] == KIND_ASSEMBLY_GROUP:
            menu.addAction("Add existing assembly...", self._add_assembly_to_selected_segment)
            menu.addAction("Create assembly for segment...", self._create_assembly_for_selected_segment)
            menu.addAction("New make-up revision...", self._new_makeup_revision)
        elif ref[0] == KIND_MAKEUP:
            menu.addAction("Add existing assembly...", self._add_assembly_to_selected_segment)
            menu.addAction("Create assembly for segment...", self._create_assembly_for_selected_segment)
            menu.addAction("New make-up revision...", self._new_makeup_revision)
            menu.addAction("Delete make-up revision", self._delete_selected)
        elif ref[0] == KIND_PLACEMENT:
            menu.addAction("Open assembly", lambda: self._on_tree_selection(item))
            menu.addAction("Remove from cable make-up", self._delete_selected)
        elif ref[0] == KIND_MAKEUP_ITEM:
            menu.addAction("Remove joint", self._delete_selected)
        elif ref[0] == KIND_RPL:
            store = self._store()
            rpl = store.get_rpl(ref[1]) if store else None
            menu.addAction("Zoom to on map", self._zoom_to_selected_rpl)
            menu.addAction("Export RPL sheet...", self._export_selected_rpl_sheet)
            menu.addAction("Export KML...", self._export_selected_rpl_kml)
            menu.addSeparator()
            menu.addAction("Duplicate as new revision...", self._new_rpl_revision)
            menu.addAction("Edit revision label...", self._edit_rpl_revision_label)
            label = "Reopen" if rpl and rpl.get("status") == schema.STATUS_ISSUED else "Mark issued"
            menu.addAction(label, self._mark_issued)
            menu.addSeparator()
            menu.addAction("Fit assembly...", self._fit_selected_rpl)
            menu.addAction("New assessment...", self._new_assessment)
            menu.addAction("Compare with...", self._compare_selected_rpl)
            menu.addSeparator()
            menu.addAction("Delete RPL", self._delete_selected)
        elif ref[0] == KIND_ASSEMBLY:
            assembly = self._assembly_row(ref[1])
            menu.addAction("New revision...", self._new_assembly_revision)
            label = "Reopen" if assembly and assembly.get("status") == schema.STATUS_ISSUED else "Mark issued"
            menu.addAction(label, self._mark_issued)
            menu.addAction("Duplicate", self._duplicate_assembly)
            menu.addAction("Export JSON", self._export_assembly_json)
            menu.addAction("Delete assembly", self._delete_selected)
        elif ref[0] in (KIND_FIT, KIND_ASSESSMENT):
            menu.addAction("Open", lambda: self._on_tree_selection(self.tree.currentItem()))
            menu.addAction("Delete", self._delete_selected)
        _exec_menu(menu, self.tree.viewport().mapToGlobal(pos))

    def _add_assign_system_menu(self, menu):
        store = self._store()
        submenu = menu.addMenu("Move cable segment to system")
        submenu.addAction("(ungrouped)", lambda: self._assign_route_to_system(""))
        if store and store.exists():
            for system in sorted(store.list_systems(), key=lambda r: r.get("name") or ""):
                submenu.addAction(
                    system.get("name") or "System",
                    lambda _checked=False, sid=system.get("system_id"): self._assign_route_to_system(sid or ""),
                )

    # ---------------------------------------------------------- actions --
    def _new_route(self):
        if not self._ensure_workbench_file():
            return
        store = self._store()
        if store is None:
            return
        if not store.exists():
            store.migrate()
        system_id = self._selected_system_id()
        name, ok = QInputDialog.getText(
            self, "New cable segment", "Cable segment name:")
        if not ok or not name.strip():
            return
        route_id = store.create_route(name.strip())
        if system_id is not None:
            store.assign_route_to_system(route_id, system_id)
        self.refresh_tree()
        self._select_ref((KIND_ROUTE, route_id))

    def _new_system(self):
        if not self._ensure_workbench_file():
            return
        store = self._store()
        if store is None:
            return
        if not store.exists():
            store.migrate()
        name, ok = QInputDialog.getText(self, "New system", "System name:")
        if not ok or not name.strip():
            return
        system_id = store.create_system(name.strip())
        self.refresh_tree()
        self._select_ref((KIND_SYSTEM, system_id))

    def _new_assembly(self):
        if not self._ensure_workbench_file():
            return
        self.assembly_panel.browser.setVisible(True)
        self.stack.setCurrentWidget(self.assembly_panel)
        self.assembly_panel._new_assembly()
        self.refresh_tree()

    def _edit_cable_type_colours(self):
        """Edit the user's cable-type palette and restyle the map layers."""
        from .cable_type_dialog import edit_cable_type_colours

        store = self._store()
        restyled = edit_cable_type_colours(store, self)
        if restyled is None:
            return
        self.iface.messageBar().pushInfo(
            "Cable Route Workbench",
            (f"Cable type palette saved and {restyled} line layer{'' if restyled == 1 else 's'} updated."
             if restyled else "Cable type palette saved."))

    def _organise_map_layers(self):
        """Rename and regroup the project's workbench layers by hand."""
        moved = self._organise_layers()
        self.iface.messageBar().pushInfo(
            "Cable Route Workbench",
            f"Organised {moved} workbench layer{'' if moved == 1 else 's'}."
            if moved else "Workbench layers are already organised.")

    def _organise_layers(self) -> int:
        """File the project's workbench layers under system / segment / revision."""
        from .project_layers import organise_workbench_layers

        store = self._store()
        if store is None or not store.exists():
            return 0
        return organise_workbench_layers(QgsProject.instance(), store)

    def _manage_assemblies(self):
        """Open the secondary assembly catalogue without restoring a tree root."""
        self.assembly_panel.browser.setVisible(True)
        self.assembly_panel.refresh_assembly_list()
        self.assembly_panel.set_fit_context(None)
        self.stack.setCurrentWidget(self.assembly_panel)

    def _open_assembly_id(self, assembly_id: str):
        if not assembly_id:
            return
        self.assembly_panel.browser.setVisible(False)
        self.assembly_panel.set_fit_context(None)
        self.assembly_panel.select_assembly(assembly_id)
        self.stack.setCurrentWidget(self.assembly_panel)

    def _add_assembly_to_selected_segment(self):
        route_id = self._selected_route_id()
        if route_id:
            self._add_assembly_to_segment(route_id)

    def _create_assembly_for_selected_segment(self):
        route_id = self._selected_route_id()
        if route_id:
            self._create_assembly_for_segment(route_id)

    def _add_assembly_to_segment(self, route_id: str):
        if not route_id:
            return
        store = self._store()
        assemblies = store.list_assemblies() if store else []
        if not assemblies:
            QMessageBox.information(
                self, "Cable make-up",
                "No assemblies exist yet. Create the first assembly for this segment.")
            self._create_assembly_for_segment(route_id)
            return
        labels = []
        by_label = {}
        for index, assembly in enumerate(assemblies, 1):
            length_km = float(assembly.get("total_cable_len_m") or 0.0) / 1000.0
            label = (
                f"{assembly.get('name') or 'Assembly'} · {length_km:.3f} km · "
                f"{assembly.get('status') or schema.STATUS_DRAFT}")
            if label in by_label:
                label += f" · {index}"
            labels.append(label)
            by_label[label] = assembly
        selected, ok = QInputDialog.getItem(
            self, "Add assembly to cable segment", "Assembly:", labels, 0, False)
        if not ok:
            return
        assembly = by_label.get(selected)
        if not assembly:
            return
        try:
            item_id = store.add_makeup_assembly(
                route_id, assembly.get("assembly_id") or "")
        except Exception as exc:
            QMessageBox.warning(self, "Cable make-up", str(exc))
            return
        self.refresh_tree()
        self._select_ref((KIND_PLACEMENT, item_id))

    def _create_assembly_for_segment(self, route_id: str):
        if not route_id:
            return
        before = self.assembly_panel.assembly.assembly_id \
            if self.assembly_panel.assembly is not None else ""
        self.assembly_panel.browser.setVisible(False)
        self.stack.setCurrentWidget(self.assembly_panel)
        self.assembly_panel._new_assembly()
        assembly = self.assembly_panel.assembly
        if assembly is None or assembly.assembly_id == before:
            return
        store = self._store()
        try:
            item_id = store.add_makeup_assembly(route_id, assembly.assembly_id)
        except Exception as exc:
            QMessageBox.warning(self, "Cable make-up", str(exc))
            return
        self.refresh_tree()
        self._select_ref((KIND_PLACEMENT, item_id))

    def _remove_makeup_item(self, route_id: str, item_id: str):
        if not item_id:
            return
        item = self._makeup_item(item_id) or {}
        label = item.get("name") or (
            "assembly placement" if item.get("kind") == "assembly" else "joint")
        answer = QMessageBox.question(
            self, "Cable make-up", f"Remove '{label}' from this cable make-up?")
        if answer != QMessageBox.StandardButton.Yes:
            return
        store = self._store()
        try:
            store.delete_makeup_item(item_id)
        except Exception as exc:
            QMessageBox.warning(self, "Cable make-up", str(exc))
            return
        self.refresh_tree()
        if route_id:
            self._select_ref((KIND_ASSEMBLY_GROUP, route_id))

    def _extract_assembly_from_rpl(self, rpl_id: str):
        if not self.assembly_panel.extract_from_rpl_id(rpl_id):
            return
        assembly = self.assembly_panel.assembly
        placement_id = None
        if assembly is not None:
            rpl = self._store().get_rpl(rpl_id) or {}
            route_id = rpl.get("route_id") or ""
            if route_id:
                placement_id = self._store().add_makeup_assembly(
                    route_id, assembly.assembly_id)
            self.rpl_panel.select_rpl(rpl_id)
            self.rpl_panel.fit_assembly_to_current(assembly.assembly_id)
        self.refresh_tree()
        if placement_id is not None:
            self._select_ref((KIND_PLACEMENT, placement_id))
        elif assembly is not None:
            self._open_assembly_id(assembly.assembly_id)

    def _import_rpl(self):
        """Open the guided Import RPL wizard from the workbench tree."""
        if not self._ensure_workbench_file():
            return
        self.stack.setCurrentWidget(self.rpl_panel)
        store = self._store()
        route_id = self._selected_route_id()
        route = store.get_route(route_id) if store and route_id else None
        self.rpl_panel._run_import_wizard(
            route_name=(route or {}).get("name") or "",
            system_id=self._selected_system_id() or "",
        )
        self.refresh_tree()

    def _import_rpl_from_line(self):
        """Register a bare route line or point sequence as an RPL revision."""
        if not self._ensure_workbench_file():
            return
        store = self._store()
        if store is None:
            QMessageBox.information(
                self, "New RPL from route line",
                "Open or create a Workbench file first (File...).")
            return
        from .rpl_from_line import RplFromLineDialog
        from ..qgis_compat import DIALOG_ACCEPTED, qt_exec

        route_id = self._selected_route_id()
        route = store.get_route(route_id) if route_id else None
        dialog = RplFromLineDialog(
            store, parent=self, route_name=(route or {}).get("name") or "")
        if qt_exec(dialog) != DIALOG_ACCEPTED or not dialog.rpl_id:
            return
        system_id = self._selected_system_id() or ""
        if system_id:
            row = store.get_rpl(dialog.rpl_id) or {}
            store.assign_route_to_system(row.get("route_id") or "", system_id)
        self.rpl_panel.refresh_rpl_list()
        self.refresh_tree()
        self._select_ref((KIND_RPL, dialog.rpl_id))
        self.rpl_panel.select_rpl(dialog.rpl_id)

    def _import_path_file(self):
        """Import a path file (.pthmdb) as an RPL revision."""
        if not self._ensure_workbench_file():
            return
        store = self._store()
        if store is None:
            QMessageBox.information(
                self, "Import path file",
                "Open or create a Workbench file first (File...).")
            return
        from .pthmdb_import import PthmdbImportDialog
        from ..qgis_compat import DIALOG_ACCEPTED, qt_exec

        route_id = self._selected_route_id()
        route = store.get_route(route_id) if route_id else None
        dialog = PthmdbImportDialog(
            store, parent=self, route_name=(route or {}).get("name") or "")
        if qt_exec(dialog) != DIALOG_ACCEPTED or not dialog.rpl_id:
            return
        system_id = self._selected_system_id() or ""
        if system_id:
            row = store.get_rpl(dialog.rpl_id) or {}
            store.assign_route_to_system(row.get("route_id") or "", system_id)
        if dialog.extract_assembly:
            try:
                self.assembly_panel.extract_from_rpl_id(dialog.rpl_id)
            except Exception as exc:  # RPL committed; extraction is best-effort
                QMessageBox.warning(
                    self, "Import path file",
                    f"RPL imported, but assembly extraction failed: {exc}")
        self.rpl_panel.refresh_rpl_list()
        self.refresh_tree()
        self._select_ref((KIND_RPL, dialog.rpl_id))
        self.rpl_panel.select_rpl(dialog.rpl_id)

    def _show_system_schematic(self, system_id: str):
        self._select_ref((KIND_SYSTEM, system_id))
        self.stack.setCurrentWidget(self.system_overview)
        self.system_overview.show_schematic()

    def _import_for_system(self, system_id: str):
        self._select_ref((KIND_SYSTEM, system_id))
        self._import_rpl()

    def _import_for_route(self, route_id: str):
        self._select_ref((KIND_ROUTE, route_id))
        self._import_rpl()

    def _open_rpl_id(self, rpl_id: str):
        if not rpl_id:
            return
        self._select_ref((KIND_RPL, rpl_id))
        self.rpl_panel.select_rpl(rpl_id)
        self.stack.setCurrentWidget(self.rpl_panel)

    def _fit_rpl_id(self, rpl_id: str):
        self._open_rpl_id(rpl_id)
        self.rpl_panel._fit_assembly()
        self.refresh_tree()

    def _assess_rpl_id(self, rpl_id: str):
        self._open_rpl_id(rpl_id)
        store = self._store()
        if store and rpl_id:
            self.assessment_panel.new_assessment(store, rpl_id)
            self.stack.setCurrentWidget(self.assessment_panel)
            self.refresh_tree()

    def _open_topology_for_system(self, system_id: str):
        self._select_ref((KIND_SYSTEM, system_id))
        self.stack.setCurrentWidget(self.rpl_panel)
        index = next((i for i in range(self.rpl_panel.tabs.count())
                      if self.rpl_panel.tabs.tabText(i) == "Cable systems"), -1)
        if index >= 0:
            self.rpl_panel.tabs.setCurrentIndex(index)
        self.rpl_panel.select_topology_system(system_id)

    def _add_node_for_system(self, system_id: str):
        self._select_ref((KIND_SYSTEM, system_id))
        self.stack.setCurrentWidget(self.system_overview)
        self.system_overview.add_node("", "bu")

    def _connect_for_system(self, system_id: str):
        self._select_ref((KIND_SYSTEM, system_id))
        self.stack.setCurrentWidget(self.system_overview)
        self.system_overview.connect_dialog("")

    def _on_topology_changed(self):
        """A topology edit on the system page: refresh the tree, keep the page."""
        store = self._store()
        if store is not None:
            store.clear_cache()
        self.refresh_tree()
        if self.tree.currentItem() is not None:
            ref = self._current_ref()
            if ref and ref[0] == KIND_SYSTEM:
                self.stack.setCurrentWidget(self.system_overview)

    def _open_topology_for_route(self, route_id: str):
        """Show the segment's system schematic (the place to make connections)."""
        store = self._store()
        route = store.get_route(route_id) if store else None
        system_id = (route or {}).get("system_id") or ""
        if not system_id:
            QMessageBox.information(
                self, "Cable-system topology",
                "This cable segment is not in a system yet. Use 'Move cable "
                "segment to system' on the segment, or create a system first.")
            return
        self._select_ref((KIND_SYSTEM, system_id))
        self.stack.setCurrentWidget(self.system_overview)
        self.system_overview.show_schematic()

    def _open_schematic_component(self, kind: str, subject_id: str):
        if kind == "route":
            self._select_ref((KIND_ROUTE, subject_id))
        elif kind in ("node", "connection"):
            # Nodes are edited in place on the system schematic; nothing to open.
            return
        else:
            system_id = self._selected_system_id() or ""
            self._open_topology_for_system(system_id)

    def _register_rpl(self):
        if not self._ensure_workbench_file():
            return
        self.stack.setCurrentWidget(self.rpl_panel)
        self.rpl_panel._run_register_algorithm(self._register_rpl_defaults())
        self.refresh_tree()

    def _register_rpl_defaults(self):
        store = self._store()
        route_id = self._selected_route_id()
        if store is None or not route_id:
            return {}
        route = store.get_route(route_id)
        if not route:
            return {}
        return {
            "ROUTE_NAME": route.get("name") or "",
            "REV_LABEL": schema.next_rev_label(store.revisions_of_route(route_id)),
        }

    def _new_rpl_revision(self):
        store = self._store()
        rpl_id = self._selected_rpl_id()
        if store is None or rpl_id is None:
            QMessageBox.information(
                self, "New RPL revision", "Select an RPL or cable segment first.")
            return
        self.rpl_panel.drop_dead_sync()
        if self.rpl_panel.sync is not None and self.rpl_panel.sync.is_dirty():
            QMessageBox.information(
                self, "New RPL revision",
                "Save or discard the open RPL edits before creating a revision.")
            return
        rpl = store.get_rpl(rpl_id)
        route_id = rpl.get("route_id") if rpl else ""
        default = schema.next_rev_label(store.revisions_of_route(route_id)) if route_id else "Rev 1"
        label, ok = QInputDialog.getText(self, "New RPL revision", "Revision label:", text=default)
        if not ok or not label.strip():
            return
        try:
            new_id = store.new_rpl_revision(rpl_id, label.strip())
        except Exception as exc:
            QMessageBox.warning(self, "New RPL revision", str(exc))
            return
        self.refresh_tree()
        self._select_ref((KIND_RPL, new_id))
        self.rpl_panel.select_rpl(new_id)
        self.rpl_panel._refresh_stored_fits()

    def _new_assembly_revision(self):
        store = self._store()
        assembly_id = self._selected_assembly_id()
        if store is None or assembly_id is None:
            QMessageBox.information(self, "New assembly revision", "Select an assembly first.")
            return
        assembly = self._assembly_row(assembly_id)
        base = (assembly or {}).get("name") or "Assembly"
        default = schema.next_rev_label([assembly] if assembly else [])
        label, ok = QInputDialog.getText(self, "New assembly revision", "Revision label:", text=default)
        if not ok or not label.strip():
            return
        try:
            new_id = store.new_assembly_revision(assembly_id, label.strip())
        except Exception as exc:
            QMessageBox.warning(self, "New assembly revision", f"{base}: {exc}")
            return
        self.refresh_tree()
        self._select_ref((KIND_ASSEMBLY, new_id))

    def _new_assessment(self):
        rpl_id = self._selected_rpl_id()
        if rpl_id is None:
            QMessageBox.information(
                self, "New assessment",
                "Select a cable segment, RPL, fit, or assessment first.")
            return
        store = self._store()
        if store is None:
            return
        self.assessment_panel.new_assessment(store, rpl_id)
        self.stack.setCurrentWidget(self.assessment_panel)
        self.refresh_tree()

    def _fit_selected_rpl(self):
        rpl_id = self._selected_rpl_id()
        if rpl_id is None:
            QMessageBox.information(
                self, "Fit assembly", "Select a cable segment or RPL first.")
            return
        self.rpl_panel.select_rpl(rpl_id)
        self.stack.setCurrentWidget(self.rpl_panel)
        self.rpl_panel._fit_assembly()
        self.refresh_tree()

    def _mark_issued(self):
        store = self._store()
        ref = self._current_ref()
        if store is None or not ref:
            return
        kind, entity_id = ref[0], ref[1]
        if kind == KIND_ROUTE:
            latest = store.latest_revision(entity_id)
            kind, entity_id = KIND_RPL, latest.get("rpl_id") if latest else ""
        if kind == KIND_RPL:
            self.rpl_panel.drop_dead_sync()
            if self.rpl_panel.sync is not None and self.rpl_panel.sync.is_dirty():
                QMessageBox.information(self, "Issue RPL", "Save or discard open RPL edits first.")
                return
            row = store.get_rpl(entity_id)
            if not row:
                return
            if row.get("status") == schema.STATUS_ISSUED:
                store.reopen_rpl(entity_id)
            else:
                answer = QMessageBox.question(
                    self, "Issue RPL",
                    f"Mark '{row.get('name')}' issued and read-only?")
                if answer != QMessageBox.StandardButton.Yes:
                    return
                store.issue_rpl(entity_id)
        elif kind == KIND_ASSEMBLY:
            row = self._assembly_row(entity_id)
            if not row:
                return
            if row.get("status") == schema.STATUS_ISSUED:
                store.reopen_assembly(entity_id)
            else:
                answer = QMessageBox.question(
                    self, "Issue assembly",
                    f"Mark '{row.get('name')}' issued and read-only?")
                if answer != QMessageBox.StandardButton.Yes:
                    return
                store.issue_assembly(entity_id)
        self.refresh_tree()
        self._select_ref((kind, entity_id))

    def _assign_route_to_system(self, system_id: str):
        store = self._store()
        route_id = self._selected_route_id()
        if store is None or route_id is None:
            return
        store.assign_route_to_system(route_id, system_id)
        self._organise_layers()
        self.refresh_tree()
        self._select_ref((KIND_ROUTE, route_id))

    def _rename_route(self):
        store = self._store()
        route_id = self._selected_route_id()
        if store is None or route_id is None:
            return
        route = store.get_route(route_id)
        if not route:
            return
        name, ok = QInputDialog.getText(
            self, "Rename cable segment", "Cable segment name:",
            text=route.get("name") or "")
        if not ok or not name.strip():
            return
        route["name"] = name.strip()
        store.save_route(route)
        self._organise_layers()
        self.refresh_tree()
        self._select_ref((KIND_ROUTE, route_id))

    def _rename_system(self):
        store = self._store()
        system_id = self._selected_system_id()
        if store is None or system_id is None:
            return
        system = next((row for row in store.list_systems()
                       if row.get("system_id") == system_id), None)
        if system is None:
            return
        name, ok = QInputDialog.getText(
            self, "Rename system", "System name:", text=system.get("name") or "")
        if not ok or not name.strip():
            return
        system = dict(system)
        system["name"] = name.strip()
        store.save_system(system)
        self._organise_layers()
        self.refresh_tree()

    def _edit_rpl_revision_label(self):
        rpl_id = self._selected_rpl_id()
        store = self._store()
        if store is None or rpl_id is None:
            return
        rpl = store.get_rpl(rpl_id)
        if rpl is None:
            return
        label, ok = QInputDialog.getText(
            self, "Edit RPL revision label", "Revision label:",
            text=rpl.get("rev_label") or "")
        if not ok or not label.strip():
            return
        # reuse the RPL panel's save path (duplicate check, name suffix, lock
        # handling) by driving its revision editor
        self.rpl_panel.select_rpl(rpl_id)
        self.rpl_panel.revision_edit.setText(label.strip())
        self.rpl_panel._save_revision_label()
        self._organise_layers()
        self.refresh_tree()

    def _compare_selected_rpl(self):
        """Open the RPL comparison (events, statistics, positions, legs) with
        the selected RPL preselected; an as-laid RPL goes on the B side."""
        store = self._store()
        rpl_id = self._selected_rpl_id()
        rpl = store.get_rpl(rpl_id) if store and rpl_id else None
        if rpl is None:
            QMessageBox.information(self, "Compare RPLs", "Select an RPL first.")
            return
        from .compare_panel import KIND_AS_LAID, RplCompareDialog

        as_laid = (rpl.get("kind") or "") == KIND_AS_LAID
        dialog = RplCompareDialog(
            store, rpl.get("route_id") or "",
            rpl_a="" if as_laid else rpl_id, rpl_b=rpl_id if as_laid else "", parent=self)
        dialog.panel.zoomRequested.connect(self._zoom_to_position)
        dialog.finished.connect(lambda _code, d=dialog: self._compare_dialogs.discard(d))
        self._compare_dialogs.add(dialog)
        dialog.show()

    def _zoom_to_position(self, latitude: float, longitude: float):
        """Centre the map on one WGS84 position (a comparison table row)."""
        if self.iface is None:
            return
        from qgis.core import (QgsCoordinateReferenceSystem, QgsCoordinateTransform,
                               QgsPointXY)

        canvas = self.iface.mapCanvas()
        try:
            transform = QgsCoordinateTransform(
                QgsCoordinateReferenceSystem("EPSG:4326"),
                canvas.mapSettings().destinationCrs(),
                QgsProject.instance().transformContext())
            point = transform.transform(QgsPointXY(float(longitude), float(latitude)))
        except Exception:  # QgsCsException / bad coordinate: just don't pan
            log_exception("Workbench: could not centre on the position", level=logging.DEBUG)
            return
        canvas.setCenter(point)
        canvas.refresh()

    def _zoom_to_selected_rpl(self):
        rpl_id = self._selected_rpl_id()
        if rpl_id is None:
            return
        self.rpl_panel.select_rpl(rpl_id)
        self.rpl_panel._zoom_to_current()

    def _export_selected_rpl_sheet(self):
        rpl_id = self._selected_rpl_id()
        if rpl_id is None:
            return
        self.rpl_panel.select_rpl(rpl_id)
        self.rpl_panel._export_sheet()

    def _export_selected_rpl_kml(self):
        rpl_id = self._selected_rpl_id()
        if rpl_id is None:
            return
        self.rpl_panel.select_rpl(rpl_id)
        self.rpl_panel._export_kml()

    def _new_makeup_revision(self):
        store = self._store()
        ref = self._current_ref()
        if store is None or not ref:
            return
        if ref[0] == KIND_MAKEUP:
            makeup_id = ref[1]
            header, _items = store.get_makeup(makeup_id)
            route_id = (header or {}).get("route_id") or ""
        else:
            route_id = self._selected_route_id() or ""
            header, _items = store.current_makeup(route_id)
            if header is None:
                QMessageBox.information(
                    self, "New make-up revision",
                    "This cable segment has no make-up yet — add an assembly first.")
                return
            makeup_id = header.get("makeup_id") or ""
        default = schema.next_rev_label(store.list_makeups(route_id))
        label, ok = QInputDialog.getText(
            self, "New make-up revision", "Revision label:", text=default)
        if not ok or not label.strip():
            return
        try:
            new_id = store.new_makeup_revision(makeup_id, label.strip())
        except Exception as exc:
            QMessageBox.warning(self, "New make-up revision", str(exc))
            return
        self.refresh_tree()
        self._select_ref((KIND_MAKEUP, new_id))

    def _duplicate_assembly(self):
        assembly_id = self._selected_assembly_id()
        if assembly_id is None:
            return
        self.assembly_panel.select_assembly(assembly_id)
        self.assembly_panel._duplicate_assembly()
        self.refresh_tree()

    def _export_assembly_json(self):
        assembly_id = self._selected_assembly_id()
        if assembly_id is None:
            return
        self.assembly_panel.select_assembly(assembly_id)
        self.assembly_panel._export_catenary_clipboard()

    def _delete_selected(self):
        ref = self._current_ref()
        if not ref:
            return
        kind, entity_id = ref[0], ref[1]
        store = self._store()
        if store is None:
            return
        if kind in (KIND_PLACEMENT, KIND_MAKEUP_ITEM):
            self._remove_makeup_item(
                self._route_for_makeup_item(entity_id) or "", entity_id)
            return
        if kind == KIND_MAKEUP:
            header, _items = store.get_makeup(entity_id)
            if header is None:
                return
            if (header.get("status") == schema.STATUS_ISSUED
                    and not self._confirm_delete_issued("make-up revision")):
                return
            answer = QMessageBox.question(
                self, "Delete make-up revision",
                f"Delete make-up revision "
                f"'{header.get('rev_label') or header.get('name') or '?'}' "
                "and its assembly placements?")
            if answer != QMessageBox.StandardButton.Yes:
                return
            route_id = header.get("route_id") or ""
            store.delete_makeup(entity_id)
            self.refresh_tree()
            if route_id:
                self._select_ref((KIND_ASSEMBLY_GROUP, route_id))
            return
        try:
            if kind == KIND_ROUTE:
                route = store.get_route(entity_id)
                answer = QMessageBox.question(
                    self, "Delete cable segment",
                    f"Delete cable segment '{(route or {}).get('name')}'?")
                if answer != QMessageBox.StandardButton.Yes:
                    return
                store.delete_route(entity_id)
            elif kind == KIND_SYSTEM:
                system = next((s for s in store.list_systems()
                               if s.get("system_id") == entity_id), {})
                answer = QMessageBox.question(
                    self, "Delete system",
                    f"Delete system '{system.get('name') or 'System'}'?")
                if answer != QMessageBox.StandardButton.Yes:
                    return
                store.delete_system(entity_id)
            elif kind == KIND_RPL:
                row = store.get_rpl(entity_id)
                if row and row.get("status") == schema.STATUS_ISSUED and not self._confirm_delete_issued("RPL"):
                    return
                answer = QMessageBox.question(
                    self, "Delete RPL",
                    f"Remove '{(row or {}).get('name')}' from the workbench and QGIS layer panel?")
                if answer != QMessageBox.StandardButton.Yes:
                    return
                layer_names = self._rpl_project_layer_names(store, entity_id)
                fit_ids = {f.get("fit_id") for f in store.list_fits(rpl_id=entity_id)}
                assessment_ids = {a.get("assessment_id") for a in store.list_assessments(entity_id)}
                store.delete_rpl(entity_id)
                self._remove_project_layers(layer_names)
                self._clear_deleted_panel_state({entity_id}, fit_ids, assessment_ids)
            elif kind == KIND_ASSEMBLY:
                row = self._assembly_row(entity_id)
                if row and row.get("status") == schema.STATUS_ISSUED and not self._confirm_delete_issued("assembly"):
                    return
                answer = QMessageBox.question(
                    self, "Delete assembly",
                    f"Delete assembly '{(row or {}).get('name')}' and its fit layers?")
                if answer != QMessageBox.StandardButton.Yes:
                    return
                layer_names = self._assembly_project_layer_names(store, entity_id)
                fit_ids = {f.get("fit_id") for f in store.list_fits(assembly_id=entity_id)}
                store.delete_assembly(entity_id)
                self._remove_project_layers(layer_names)
                self._clear_deleted_panel_state(set(), fit_ids, set())
            elif kind == KIND_FIT:
                fit = next((f for f in store.list_fits() if f.get("fit_id") == entity_id), None)
                layer_names = self._fit_project_layer_names(store, fit or {})
                store.delete_fit(entity_id)
                self._remove_project_layers(layer_names)
                self._clear_deleted_panel_state(set(), {entity_id}, set())
            elif kind == KIND_ASSESSMENT:
                assessment = store.get_assessment(entity_id) or {}
                layer_names = [assessment.get("ranges_layer")]
                store.delete_assessment(entity_id)
                self._remove_project_layers(layer_names)
                self._clear_deleted_panel_state(set(), set(), {entity_id})
        except Exception as exc:
            QMessageBox.warning(self, "Delete", str(exc))
            return
        self.refresh_tree()

    def _confirm_delete_issued(self, label: str) -> bool:
        answer = QMessageBox.question(
            self, f"Delete issued {label}",
            f"This {label} is issued. Delete it anyway?")
        return answer == QMessageBox.StandardButton.Yes

    # ---------------------------------------------------------- helpers --
    def _selected_rpl_id(self) -> Optional[str]:
        ref = self._current_ref()
        store = self._store()
        if not ref or store is None:
            return None
        kind, entity_id = ref[0], ref[1]
        if kind == KIND_RPL:
            return entity_id
        if kind == KIND_ROUTE:
            latest = store.latest_revision(entity_id)
            return latest.get("rpl_id") if latest else None
        if kind == KIND_FIT:
            fit = next((f for f in store.list_fits() if f.get("fit_id") == entity_id), None)
            return fit.get("rpl_id") if fit else None
        if kind == KIND_ASSESSMENT:
            row = store.get_assessment(entity_id)
            return row.get("rpl_id") if row else None
        return None

    def _selected_system_id(self) -> Optional[str]:
        ref = self._current_ref()
        store = self._store()
        if not ref or store is None:
            return None
        if ref[0] == KIND_SYSTEM:
            return ref[1]
        if ref[0] == KIND_GROUP and ref[1] == GROUP_UNASSIGNED_SEGMENTS:
            return ""
        route_id = self._selected_route_id()
        route = store.get_route(route_id) if route_id else None
        return route.get("system_id") if route else None

    def _selected_route_id(self) -> Optional[str]:
        ref = self._current_ref()
        store = self._store()
        if not ref or store is None:
            return None
        if ref[0] in (KIND_ROUTE, KIND_RPL_GROUP, KIND_ASSEMBLY_GROUP):
            return ref[1]
        if ref[0] == KIND_MAKEUP:
            return self._route_for_makeup(ref[1])
        if ref[0] in (KIND_PLACEMENT, KIND_MAKEUP_ITEM):
            return self._route_for_makeup_item(ref[1])
        rpl_id = self._selected_rpl_id()
        rpl = store.get_rpl(rpl_id) if rpl_id else None
        return rpl.get("route_id") if rpl else None

    def _selected_assembly_id(self) -> Optional[str]:
        ref = self._current_ref()
        if not ref:
            return None
        if ref[0] == KIND_ASSEMBLY:
            return ref[1]
        if ref[0] == KIND_PLACEMENT:
            item = self._makeup_item(ref[1])
            return item.get("assembly_id") if item else None
        return None

    def _makeup_item(self, item_id: str) -> Optional[Dict]:
        store = self._store()
        if store is None:
            return None
        return next((
            row for row in store.read_table(schema.TABLE_MAKEUP_ITEM)
            if row.get("makeup_item_id") == item_id
        ), None)

    def _route_for_makeup(self, makeup_id: str) -> Optional[str]:
        store = self._store()
        if store is None:
            return None
        header, _items = store.get_makeup(makeup_id)
        return header.get("route_id") if header else None

    def _route_for_makeup_item(self, item_id: str) -> Optional[str]:
        store = self._store()
        item = self._makeup_item(item_id)
        if store is None or item is None:
            return None
        header, _items = store.get_makeup(item.get("makeup_id") or "")
        return header.get("route_id") if header else None

    def _assembly_row(self, assembly_id: str) -> Optional[Dict]:
        store = self._store()
        if store is None:
            return None
        header, _items = store.get_assembly(assembly_id)
        return header

    def closeEvent(self, event):
        self._save_window_state()
        self.assessment_panel.abandon_run()
        self.rpl_panel.closeEvent(event)
        super().closeEvent(event)

    def shutdown(self):
        """Detach from project signals before the plugin unloads the dock."""
        self._save_window_state()  # unload may bypass closeEvent
        self.assessment_panel.abandon_run()
        self.rpl_panel.release_canvas()
        self._disconnect_project_layer_sync()


def _placement_length_m(item: Dict, assembly: Dict) -> float:
    full_length = float(assembly.get("total_cable_len_m") or 0.0)
    start_m = float(item.get("use_start_m") or 0.0)
    end_value = item.get("use_end_m")
    end_m = float(end_value) if end_value is not None else full_length
    return max(0.0, end_m - start_m)


def _exec_menu(menu: QMenu, global_pos) -> None:
    exec_fn = getattr(menu, "exec", None) or getattr(menu, "exec_")
    exec_fn(global_pos)


def _workbench_layer_names_from_signal(args, gpkg_path: str):
    names = []
    project = QgsProject.instance()
    for item in _flatten_signal_args(args):
        layer = item if isinstance(item, QgsVectorLayer) else None
        if layer is None and isinstance(item, str):
            layer = project.mapLayer(item)
        if layer is None:
            continue
        name = _layer_name_from_source(layer.source(), gpkg_path)
        if name:
            names.append(name)
    return names


def _flatten_signal_args(args):
    for arg in args:
        if isinstance(arg, str):
            yield arg
        elif isinstance(arg, (list, tuple, set)):
            for item in arg:
                yield item
        else:
            yield arg


def _project_layer_ids_for_names(gpkg_path: str, layer_names) -> list:
    wanted = {name for name in (layer_names or []) if name}
    if not wanted:
        return []
    ids = []
    for layer in QgsProject.instance().mapLayers().values():
        if not isinstance(layer, QgsVectorLayer):
            continue
        name = _layer_name_from_source(layer.source(), gpkg_path)
        if name in wanted:
            ids.append(layer.id())
    return ids


def _layer_name_from_source(source: str, gpkg_path: str) -> Optional[str]:
    from .project_layers import layer_name_from_source

    return layer_name_from_source(source, gpkg_path)
