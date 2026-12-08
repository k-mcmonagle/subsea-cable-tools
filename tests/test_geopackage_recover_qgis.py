"""Recovered GeoPackages stay usable by QGIS and the tools; damage is reported, not hidden."""
from contextlib import closing
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from qgis.core import QgsFeature, QgsGeometry, QgsPointXY, QgsProject, QgsRectangle, QgsVectorLayer
from qgis.PyQt.QtCore import QEventLoop, QTimer

from .. import geopackage_health as health
from ..burial import gpkg_sql, schema
from ..burial.store import BurialStore
from ..geopackage_health_dialog import GeoPackageHealthDialog
from ..gpkg_writer import write_layer_to_gpkg
from ..workbench import schema as wb_schema
from ..workbench.store import WorkbenchStore

REQUIRES_QGIS = True


def _line_layer(count=40):
    layer = QgsVectorLayer("LineString?crs=EPSG:4326&field=name:string", "lines", "memory")
    features = []
    for i in range(count):
        feature = QgsFeature(layer.fields())
        feature.setAttributes([f"line {i}"])
        feature.setGeometry(QgsGeometry.fromPolylineXY([QgsPointXY(i, 0), QgsPointXY(i + 1, 1)]))
        features.append(feature)
    layer.dataProvider().addFeatures(features)
    return layer


def _wait(dialog, done=lambda dialog: bool(dialog.reports)):
    loop = QEventLoop()
    timer = QTimer()
    timer.setInterval(10)
    timer.timeout.connect(lambda: loop.quit() if dialog._task is None and done(dialog) else None)
    timer.start()
    QTimer.singleShot(20000, loop.quit)
    loop.exec()
    timer.stop()


class RecoverQgisTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="gpkg_recover_qgis_"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.context = QgsProject.instance().transformContext()

    def _plan_file(self, name="plans.gpkg"):
        path = str(self.root / name)
        store = BurialStore(path, self.context)
        store.migrate()
        store.close()
        self.assertEqual(write_layer_to_gpkg(_line_layer(), path, "route_line", self.context)[0], "")
        with closing(sqlite3.connect(path)) as conn:
            conn.execute("PRAGMA journal_mode=DELETE")
        return path

    def _assert_usable(self, path, spatial_index=True):
        layer = QgsVectorLayer(path + "|layername=route_line", "check", "ogr")
        self.assertTrue(layer.isValid())
        self.assertEqual(layer.featureCount(), 40)
        self.assertEqual(len(list(layer.getFeatures(QgsRectangle(4.5, -1, 6.5, 2)))), 3)
        self.assertTrue(layer.crs().isValid())
        # The file still takes edits through OGR (its triggers must run).
        feature = QgsFeature(layer.fields())
        feature.setAttributes([None, "added"])
        feature.setGeometry(QgsGeometry.fromPolylineXY([QgsPointXY(100, 0), QgsPointXY(101, 1)]))
        self.assertTrue(layer.dataProvider().addFeatures([feature])[0])
        del layer
        with closing(sqlite3.connect(path)) as conn:
            indexed = conn.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE name = 'rtree_route_line_geom'").fetchone()[0]
            self.assertEqual(bool(indexed), spatial_index)
            if spatial_index:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM rtree_route_line_geom").fetchone()[0], 41)
        store = BurialStore(path, self.context)
        self.addCleanup(store.close)
        store.migrate()
        self.assertEqual(store.file_version(), schema.SHARED_SCHEMA_VERSION)

    def test_salvaged_geopackage_keeps_layers_spatial_index_and_registry(self):
        source = self._plan_file()
        target = str(self.root / "salvaged.gpkg")
        result = health.salvage_copy(source, target)
        self.assertTrue(result.complete, result.notes)
        self.assertEqual(result.notes, [])
        with closing(sqlite3.connect(source)) as a, closing(sqlite3.connect(target)) as b:
            listing = "SELECT type, name FROM sqlite_master ORDER BY 1, 2"
            self.assertEqual(a.execute(listing).fetchall(), b.execute(listing).fetchall())
            for pragma in ("application_id", "user_version"):
                self.assertEqual(a.execute(f"PRAGMA {pragma}").fetchone(), b.execute(f"PRAGMA {pragma}").fetchone())
        self._assert_usable(target)

    def test_unreadable_spatial_index_is_dropped_cleanly(self):
        source = self._plan_file()
        with closing(sqlite3.connect(source)) as conn:
            conn.execute("PRAGMA writable_schema=ON")
            conn.execute("UPDATE sqlite_master SET sql = replace(sql, 'USING rtree', 'USING missing_module') "
                         "WHERE name = 'rtree_route_line_geom'")
            conn.commit()
        target = str(self.root / "salvaged.gpkg")
        result = health.salvage_copy(source, target)
        self.assertTrue(any("Spatial index rtree_route_line_geom" in note for note in result.notes), result.notes)
        self._assert_usable(target, spatial_index=False)

    def test_dialog_recovers_a_file_beside_a_foreign_wal(self):
        base = self._plan_file("base.gpkg")
        synced, other = str(self.root / "plans.gpkg"), str(self.root / "other.gpkg")
        shutil.copyfile(base, synced)
        shutil.copyfile(base, other)
        conn = sqlite3.connect(other)
        self.addCleanup(conn.close)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA wal_autocheckpoint=0")
        for i in range(30):
            conn.execute(f"CREATE TABLE extra_{i}(a TEXT)")
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
        conn.executemany("INSERT INTO extra_1 VALUES(?)", [("s" * 900,)] * 3000)
        conn.execute("DROP TABLE extra_4")
        conn.commit()
        shutil.copyfile(other + "-wal", synced + "-wal")

        store = BurialStore(synced, self.context)
        with self.assertRaises(sqlite3.DatabaseError) as raised:
            store.exists()
        self.assertTrue(health.is_corruption(raised.exception))

        dialog = GeoPackageHealthDialog(synced)
        self.addCleanup(dialog.reject)
        _wait(dialog)  # the current file is checked without being asked
        self.assertEqual(dialog.table.item(0, 1).text(), "Sidecar files do not match")
        self.assertFalse(dialog.copy.isEnabled())
        self.assertTrue(dialog.recover.isEnabled())
        target = str(self.root / "plans.recovered.gpkg")
        with patch.object(dialog, "_target", return_value=target):
            dialog._recover()
        self.assertIsNotNone(dialog._task)
        _wait(dialog, lambda dialog: True)
        self.assertIsNone(dialog._task, dialog.status.text())
        self.assertIsNotNone(dialog.last_recovery, dialog.status.text())
        self.assertEqual(dialog.last_recovery.method, "main_file")
        self.assertIn("NOT a complete copy", dialog.status.text())
        self.assertTrue(dialog.reports[-1].healthy)
        self._assert_usable(target)

    def test_workbench_reports_damage_instead_of_an_empty_registry(self):
        path = str(self.root / "wb.gpkg")
        store = WorkbenchStore(path, self.context)
        store.migrate()
        self.assertEqual(store.damage, "")
        size = os.path.getsize(path)
        with open(path, "r+b") as handle:  # keep the header, destroy the schema page onwards
            handle.seek(100)
            handle.write(os.urandom(size - 100))
        damaged = WorkbenchStore(path, self.context)
        self.assertFalse(damaged.exists())
        self.assertTrue(damaged.damage)
        self.assertEqual(damaged.read_table(wb_schema.TABLE_RPL), [])

    def test_plan_file_in_a_synced_folder_does_not_use_a_write_ahead_log(self):
        for synced, expected in (("synced folder", "delete"), ("", "wal")):
            path = str(self.root / f"plans_{expected}.gpkg")
            with patch.object(gpkg_sql, "sync_folder_name", return_value=synced):
                store = BurialStore(path, self.context)
                store.migrate()
                conn = gpkg_sql.connect(path)
                self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0], expected)
                store.close()
