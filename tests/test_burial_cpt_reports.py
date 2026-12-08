"""Report imports, portable links, measured CPT isolation and page navigation under QGIS."""
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import Mock, patch

from qgis.core import QgsProject, QgsVectorLayer
from qgis.PyQt.QtCore import QThreadPool
from qgis.PyQt.QtGui import QColor, QDesktopServices, QImage, QImageReader, QPainter, QPdfWriter
from qgis.PyQt.QtWidgets import QApplication

from ..burial import cpt_register, cpt_reports, map_layers, numeric_datasets, schema
from ..burial.cpt_report_dialog import ReportDialog, _ONLY
from ..burial.cpt_report_view import ReportView, read_page
from ..burial.plan_model import PlanModel
from ..burial.store import BurialStore
from ..burial.tabs.ground_tab import GroundTab
from ..route_comments import model as comments
from .test_burial_cpt_qgis import Dock, _AGS, route

REQUIRES_QGIS = True


def _pdf(path):
    writer = QPdfWriter(str(path))
    writer.setResolution(72)
    painter = QPainter(writer)
    for page, colour in enumerate(("red", "blue")):
        if page:
            writer.newPage()
        painter.fillRect(0, 0, writer.width(), writer.height(), QColor(colour))
    painter.end()


class ReportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.folder = Path(self.temp.name) / "shared"
        self.files = self.folder / "reports"
        self.files.mkdir(parents=True)
        self.store = BurialStore(str(self.folder / "plans" / "plan.gpkg"))
        self.store.migrate()
        self.model = PlanModel(self.store)
        ident = self.store.save_plan({"name": "Route A", "scope_start_kp": 10, "scope_end_kp": 17})
        self.model.load_plan(ident)
        self.model.route = route()
        self.windows = []
        _pdf(self.files / "CP-1.pdf")
        image = QImage(50, 70, QImage.Format.Format_ARGB32)
        image.fill(QColor("green"))
        image.save(str(self.files / "Site A.png"))

    def tearDown(self):
        for window in self.windows:
            window.close()
        QThreadPool.globalInstance().waitForDone()
        QApplication.processEvents()
        layer = map_layers.find_layer(QgsProject.instance(), self.store.gpkg_path, schema.CPT_LAYER_NAME)
        if layer is not None:
            QgsProject.instance().removeMapLayer(layer.id())
        self.model.close_plan()
        self.store.close()
        self.temp.cleanup()

    def _ags(self, campaign):
        path = self.files / "CP-1.ags"
        path.write_text(_AGS, encoding="utf-8")
        config = {"files": [{"path": str(path)}]}
        built = cpt_register.build(config, campaign_id=campaign)
        built["cpts"][0].update(lat=50.0, lon=0.05)
        self.model.save_cpt_campaign({"campaign_id": campaign, "name": campaign, "config": config},
                                     built["cpts"], built["readings"])
        return built["cpts"][0]["cpt_id"]

    def test_review_match_reload_and_report_only_isolation(self):
        measured = self._ags("Rev A")
        model = self.model
        self.assertEqual(model.cpts.refresh(), True)
        before = numeric_datasets.cpt_assignments(model, {})[0]
        delivered = self.store.cpt_readings()
        dialog = ReportDialog(model)
        dialog.add_grid([["CP-1", "CP-1.png", ""], ["Site A", "Site A.png", "13.6"]],
                        {"name": 0, "file": 1, "kp": 2}, str(self.files))
        self.assertEqual(dialog._record(0)["ags_id"], measured)
        self.assertTrue(dialog._text(0, 1).endswith("CP-1.pdf"))
        self.assertEqual(dialog._record(1)["kp"], 13.6)
        dialog._save()
        self.assertTrue(dialog.result())
        self.assertEqual(numeric_datasets.cpt_assignments(model, {})[0], before)
        self.assertEqual(self.store.cpt_readings(), delivered)
        self.assertEqual(self.store.file_version(), schema.SHARED_SCHEMA_VERSION)
        self._ags("Rev A")
        # Emulate the locations layer after an AGS edit using the previous plugin.
        cpt_register.write_layer(self.store, self.store.list_cpt_campaigns(), self.store.list_cpts())
        self.assertEqual(self.store.open_layer(schema.CPT_LAYER_NAME).featureCount(), 1)
        tab = GroundTab(model, Dock())
        self.windows.append(tab)
        tab.cpts.refresh()
        tab.cpts.show_map.setChecked(True)
        tab.cpts.ensure_map_layer()
        self.assertEqual(self.store.open_layer(schema.CPT_LAYER_NAME).featureCount(), 2)
        self.assertEqual(len(model.cpts.cpts), 1)
        self.assertEqual(len(model.cpts.display), 2)
        self.assertEqual(len(model.cpts.by_id(measured)["reports"]), 1)
        other = next(c for c in model.cpts.display.values() if c.get("report_only"))
        placement = tab.cpts.placements[other["cpt_id"]]
        self.assertEqual((placement["kp"], placement["offset_m"], placement["start_kp"]), (13.6, None, None))
        self.assertEqual(len(tab.plot._report_markers.points()), 1)
        model.route_layer = QgsVectorLayer("LineString?crs=EPSG:4326", "Route A", "memory")
        tab.cpts.dock.comment_hook = Mock()
        tab.cpts.open_logs([other["cpt_id"]])
        window = tab.cpts._log_window
        self.windows.append(window)
        self.assertIs(window.tabs.currentWidget(), window.report)
        window.comment_button.click()
        kind, capture, data = tab.cpts.dock.comment_hook.call_args.args
        self.assertEqual((kind, data["kp_km"], data["text"]), (comments.REF_ROUTE_POINT, 13.6, "Site A"))
        self.assertIs(capture.layer, model.route_layer)
        with patch.object(model.cpts, "channels", side_effect=AssertionError("read AGS while viewing reports")):
            (window.prev_button if window.prev_button.isEnabled() else window.next_button).click()
        self.assertEqual(window.current, measured)
        self.assertEqual(tab.cpts.selected_ids(), [measured])
        window.comment_button.click()
        kind, _, data = tab.cpts.dock.comment_hook.call_args.args
        self.assertEqual((kind, data["wgs84"]), (comments.REF_LOCATION, (50.0, 0.05)))
        self.assertTrue(window.report.files.currentText().endswith(".pdf"))
        model.route = route(start_kp=20)
        tab.cpts.refresh()
        self.assertIsNone(tab.cpts.placements[other["cpt_id"]]["kp"])
        self.assertEqual(tab.cpts.placements[other["cpt_id"]]["status"], "KP on Route A")

    def test_ambiguous_mapping_edit_repeat_import_and_moved_tree(self):
        self._ags("Campaign A")
        second = self._ags("Campaign B")
        shutil.copy(self.files / "Site A.png", self.files / "CP-1.png")
        dialog = ReportDialog(self.model)
        rows = [["CP-1", "CP-1", "50", "0.06"]]
        columns = {"name": 0, "file": 1, "lat": 2, "lon": 3}
        dialog.add_grid(rows, columns, str(self.files))
        self.assertIn("matching", dialog._text(0, 6))
        dialog.table.item(0, 1).setText("../reports/CP-1.pdf")
        self.assertIn("Choose an AGS", dialog._text(0, 6))
        dialog.table.item(0, 2).setText(dialog.labels[second])
        dialog._save()
        row = self.store.read_table(schema.TABLE_CPT_REPORT)[0]
        self.assertEqual(row["ags_id"], second)
        self.assertFalse(os.path.isabs(row["path"]))
        dialog = ReportDialog(self.model)
        dialog.add_grid([["CP-1", "CP-1.pdf", "50", "0.06"]], columns, str(self.files))
        self.assertEqual(dialog.table.rowCount(), 1)
        dialog.table.item(0, 2).setText(_ONLY)
        dialog._save()
        self.store.close()
        other = Path(self.temp.name) / "another user" / "Shared"
        shutil.copytree(self.folder, other)
        moved = BurialStore(str(other / "plans" / "plan.gpkg"))
        try:
            record = moved.read_table(schema.TABLE_CPT_REPORT)[0]
            self.assertEqual(Path(cpt_reports.absolute_path(record["path"], moved.gpkg_path)),
                             other / "reports" / "CP-1.pdf")
            self.assertTrue(Path(cpt_reports.absolute_path(record["path"], moved.gpkg_path)).is_file())
        finally:
            moved.close()

    def test_same_report_at_two_kps_is_flagged_for_review(self):
        dialog = ReportDialog(self.model)
        dialog.add_grid([["Site A", "13"], ["Site A", "13.0"], ["Site A", "14"]],
                        {"name": 0, "kp": 1}, str(self.files))
        self.assertEqual(dialog.table.rowCount(), 2)
        self.assertIn("another position", dialog._text(1, 6))
        with self.assertRaisesRegex(ValueError, "Choose an AGS"):
            dialog._record(1)
        dialog.table.item(1, 2).setText(_ONLY)
        dialog._save()
        self.assertEqual(sorted(r["kp"] for r in self.store.read_table(schema.TABLE_CPT_REPORT)), [13, 14])

    def test_native_pdf_page_navigation(self):
        path = self.files / "CP-1.pdf"
        if b"pdf" not in {bytes(fmt).lower() for fmt in QImageReader.supportedImageFormats()}:
            with self.assertRaisesRegex(ValueError, "Open the original"):
                read_page(str(path), 0)
            return
        for i, expected in enumerate(("red", "blue")):
            image, count = read_page(str(path), i)
            self.assertEqual(count, 2)
            self.assertEqual(image.pixelColor(image.width() // 2, image.height() // 2), QColor(expected))
        viewer = ReportView()
        self.windows.append(viewer)
        viewer.set_reports([{"path": "../reports/CP-1.pdf"}], self.store.gpkg_path)
        viewer._load()
        QThreadPool.globalInstance().waitForDone()
        QApplication.processEvents()
        self.assertTrue(viewer.next.isEnabled())
        viewer.next.click()
        viewer._load()
        QThreadPool.globalInstance().waitForDone()
        QApplication.processEvents()
        self.assertEqual(viewer.page_label.text(), "2 / 2")

    def test_report_switch_cache_and_missing_file(self):
        viewer = ReportView()
        self.windows.append(viewer)
        viewer.set_reports([{"path": "../reports/CP-1.pdf"}, {"path": "../reports/Site A.png"}],
                           self.store.gpkg_path)
        viewer._load()
        viewer.files.setCurrentIndex(1)
        viewer._load()
        QThreadPool.globalInstance().waitForDone()
        QApplication.processEvents()
        self.assertEqual(viewer.picture.image.pixelColor(2, 2), QColor("green"))
        viewer.files.setCurrentIndex(0)
        viewer.files.setCurrentIndex(1)
        with patch("qgis.PyQt.QtCore.QThreadPool.start", side_effect=AssertionError("cache miss")):
            viewer._load()
        self.assertEqual(viewer.picture.image.pixelColor(2, 2), QColor("green"))
        viewer.set_reports([{"path": "missing.pdf"}], self.store.gpkg_path)
        viewer._load()
        self.assertTrue(viewer.picture.image.isNull())
        self.assertIn("unavailable", viewer.picture.message)

    def test_open_original_without_native_pdf_preview(self):
        viewer = ReportView()
        self.windows.append(viewer)
        viewer.set_reports([{"path": "../reports/CP-1.pdf"}], self.store.gpkg_path)
        with patch.object(QImageReader, "canRead", return_value=False):
            viewer._load()
            QThreadPool.globalInstance().waitForDone()
            QApplication.processEvents()
        self.assertIn("Open the original", viewer.picture.message)
        with patch.object(QDesktopServices, "openUrl", return_value=True) as open_url:
            viewer.open_button.click()
        self.assertEqual(Path(open_url.call_args.args[0].toLocalFile()), self.files / "CP-1.pdf")

    def test_csv_entry_point_projected_coordinates_and_conflicting_edit(self):
        import sys
        module = sys.modules[ReportDialog.__module__]
        csv = self.folder / "old-comments.csv"
        csv.write_text("Filename,Easting,Northing,KP\nSite A.png,0,0,13\n", encoding="utf-8-sig")
        dialog = ReportDialog(self.model)

        def choose_columns(columns):
            self.assertEqual(columns.columns(), {"file": 0, "x": 1, "y": 2, "kp": 3})
            columns.folder.setText(str(self.files))
            columns.crs.setText("EPSG:3857")
            columns._accept()
            return columns.result()

        with patch.object(module.QFileDialog, "getOpenFileName", return_value=(str(csv), "")), \
                patch.object(module, "qt_exec", side_effect=choose_columns):
            dialog._csv()
        self.assertEqual(dialog._text(0, 0), "Site A")
        row = dialog._record(0)
        self.assertEqual((row["lat"], row["lon"], row["kp"]), (0, 0, None))
        dialog._save()
        current, outdated = ReportDialog(self.model), ReportDialog(self.model)
        current.table.item(0, 0).setText("Reviewed")
        current._save()
        outdated.table.item(0, 0).setText("Stale")
        outdated._save()
        self.assertFalse(outdated.result())
        self.assertEqual(self.store.read_table(schema.TABLE_CPT_REPORT)[0]["name"], "Reviewed")

    def test_filename_only_before_ags_and_link_repair(self):
        dialog = ReportDialog(self.model)
        old_path = str(Path(self.temp.name) / "previous user's folder" / "CP-1.png")
        dialog.add_grid([[old_path, "13"]], {"file": 0, "kp": 1}, str(self.files))
        dialog._save()
        self.assertTrue(dialog.result())
        ags = self._ags("AGS received later")
        dialog = ReportDialog(self.model)
        dialog._suggest()
        self.assertEqual(dialog._record(0)["ags_id"], ags)
        dialog._save()
        (self.files / "CP-1.pdf").rename(self.files / "Original.pdf")
        dialog = ReportDialog(self.model)
        self.assertEqual(dialog._text(0, 6), "Missing original")
        dialog.table.item(0, 1).setText("../reports/Original.pdf")
        dialog._save()
        self.model.cpts.refresh()
        self.assertEqual(len(self.model.cpts.display), 1)
        self.assertEqual(self.model.cpts.by_id(ags)["reports"][0]["path"], "../reports/Original.pdf")
