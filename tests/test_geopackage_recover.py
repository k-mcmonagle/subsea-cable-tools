"""Recovery into a new file: mismatched sidecars, unreadable schema entries, damaged pages."""
from contextlib import closing
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from .. import geopackage_health as health

REQUIRES_QGIS = False


def _registry(path, wal=True):
    conn = sqlite3.connect(str(path))
    if wal:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA wal_autocheckpoint=0")
    conn.executescript("""
        CREATE TABLE bp_meta(key TEXT, value TEXT);
        INSERT INTO bp_meta VALUES('schema_version', '13');
        CREATE TABLE bp_plan(fid INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, modified_utc TEXT);
        INSERT INTO bp_plan(name, modified_utc) VALUES('Base', '2026-01-01');
        CREATE TABLE bp_event(fid INTEGER PRIMARY KEY AUTOINCREMENT, plan TEXT, kp REAL, note TEXT);
        CREATE INDEX bp_event_kp ON bp_event(kp);
    """)
    conn.commit()
    if wal:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    return conn


def _count(path, table="bp_event"):
    with closing(sqlite3.connect(str(path))) as conn:
        return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


class RecoverTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="gpkg_recover_"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.target = self.root / "recovered.gpkg"

    def _mismatched(self):
        """One machine's main file beside another machine's write-ahead log."""
        base = self.root / "base.gpkg"
        _registry(base).close()
        mine, theirs = self.root / "mine.gpkg", self.root / "theirs.gpkg"
        shutil.copyfile(base, mine)
        shutil.copyfile(base, theirs)
        a = sqlite3.connect(str(mine))
        a.execute("PRAGMA wal_autocheckpoint=0")
        a.executemany("INSERT INTO bp_event(plan, kp, note) VALUES('A', ?, ?)",
                      [(i, "a" * 300) for i in range(3000)])
        a.commit()
        b = sqlite3.connect(str(theirs))
        b.execute("PRAGMA wal_autocheckpoint=0")
        for i in range(25):
            b.execute(f"CREATE TABLE extra_{i}(y TEXT)")
        b.executemany("INSERT INTO bp_event(plan, kp, note) VALUES('B', ?, ?)",
                      [(i, "b" * 500) for i in range(2000)])
        b.commit()
        b.execute("PRAGMA wal_checkpoint(PASSIVE)")
        b.executemany("INSERT INTO bp_event(plan, kp, note) VALUES('B', ?, ?)",
                      [(i, "c" * 500) for i in range(500)])
        b.execute("DROP TABLE extra_3")
        b.commit()
        synced = self.root / "plans.gpkg"
        shutil.copyfile(mine, synced)
        shutil.copyfile(str(theirs) + "-wal", str(synced) + "-wal")
        a.close()
        b.close()
        return synced

    def test_file_beside_another_machines_wal_is_recovered_from_the_main_file(self):
        synced = self._mismatched()
        original = synced.read_bytes()
        wal = Path(str(synced) + "-wal").read_bytes()
        report = health.inspect_file(str(synced))
        self.assertFalse(report.healthy)
        self.assertTrue(report.sidecar_mismatch)
        self.assertEqual(report.schema_version, "13")
        self.assertEqual(report.kind, "Burial Planner")
        # The old "checked copy" and "index repair" both fail on this file.
        for rebuild in (False, True):
            with self.assertRaises(sqlite3.Error):
                health.checked_snapshot(str(synced), str(self.target), rebuild_indexes=rebuild)
            self.assertFalse(self.target.exists())
        result = health.recover(str(synced), str(self.target))
        self.assertEqual(result.method, "main_file")
        self.assertFalse(result.complete)
        self.assertIn("write-ahead log", result.notes[0])
        self.assertEqual(_count(self.target), 0)  # A's own edits were still in A's log
        self.assertTrue(health.inspect_file(str(self.target)).healthy)
        self.assertFalse(health.sidecars(str(self.target)))
        self.assertEqual(synced.read_bytes(), original)
        self.assertEqual(Path(str(synced) + "-wal").read_bytes(), wal)

    def test_sound_file_is_copied_exactly_and_existing_output_refused(self):
        source = self.root / "plans.gpkg"
        conn = _registry(source)
        conn.execute("INSERT INTO bp_event(plan, kp) VALUES('A', 1)")
        conn.commit()  # still in the WAL: the copy must include it
        result = health.recover(str(source), str(self.target))
        conn.close()
        self.assertEqual((result.method, result.complete), ("copy", True))
        self.assertEqual(_count(self.target), 1)
        before = self.target.read_bytes()
        with self.assertRaises(FileExistsError):
            health.recover(str(source), str(self.target))
        self.assertEqual(self.target.read_bytes(), before)

    def test_unreadable_schema_entry_is_left_out_and_the_rest_salvaged(self):
        source = self.root / "plans.gpkg"
        conn = _registry(source, wal=False)
        conn.executemany("INSERT INTO bp_event(plan, kp) VALUES('A', ?)", [(i,) for i in range(50)])
        conn.execute("CREATE TABLE newer_feature(a TEXT)")
        conn.execute("INSERT INTO newer_feature VALUES('x')")
        conn.commit()
        conn.execute("PRAGMA writable_schema=ON")
        conn.execute("UPDATE sqlite_master SET sql = 'CREATE TABLE newer_feature(a TEXT) "
                     "FUTURE_KEYWORD' WHERE name = 'newer_feature'")
        conn.commit()
        conn.close()
        with self.assertRaises(sqlite3.DatabaseError) as raised:
            with closing(sqlite3.connect(str(source))) as probe:
                probe.execute("SELECT * FROM bp_meta").fetchall()
        self.assertIn("malformed database schema", str(raised.exception))
        self.assertTrue(health.is_corruption(raised.exception))
        result = health.recover(str(source), str(self.target))
        self.assertEqual(result.method, "salvage")
        self.assertFalse(result.complete)
        self.assertTrue(any("newer_feature" in note for note in result.notes))
        self.assertEqual(_count(self.target), 50)
        self.assertEqual(_count(self.target, "bp_plan"), 1)
        with closing(sqlite3.connect(str(self.target))) as conn:
            self.assertEqual(conn.execute("SELECT seq FROM sqlite_sequence WHERE name='bp_event'").fetchone()[0], 50)
            self.assertTrue(conn.execute("SELECT 1 FROM sqlite_master WHERE name='bp_event_kp'").fetchone())

    def test_damaged_page_costs_only_its_rows(self):
        source = self.root / "plans.gpkg"
        conn = _registry(source, wal=False)
        conn.executemany("INSERT INTO bp_event(plan, kp, note) VALUES('A', ?, ?)",
                         [(i, "n" * 400) for i in range(2000)])
        conn.commit()
        page_size = conn.execute("PRAGMA page_size").fetchone()[0]
        pages = conn.execute("PRAGMA page_count").fetchone()[0]
        conn.close()
        data = bytearray(source.read_bytes())
        middle = (pages // 2) * page_size
        data[middle:middle + page_size] = os.urandom(page_size)
        source.write_bytes(bytes(data))
        self.assertFalse(health.inspect_file(str(source)).healthy)
        result = health.recover(str(source), str(self.target))
        self.assertEqual(result.method, "salvage")
        self.assertFalse(result.complete)
        kept = _count(self.target)
        self.assertGreater(kept, 1900)
        self.assertLess(kept, 2000)
        self.assertEqual(_count(self.target, "bp_plan"), 1)
        self.assertTrue(health.inspect_file(str(self.target)).healthy)

    def test_unrecoverable_file_leaves_nothing_behind(self):
        source = self.root / "plans.gpkg"
        source.write_bytes(b"not a database at all" * 100)
        with self.assertRaises(sqlite3.DatabaseError) as raised:
            health.recover(str(source), str(self.target))
        self.assertIn("earlier copy", str(raised.exception))
        self.assertEqual(os.listdir(self.root), ["plans.gpkg"])

    def test_workbench_file_is_recognised(self):
        source = self.root / "wb.gpkg"
        with closing(sqlite3.connect(str(source))) as conn:
            conn.executescript("""
                CREATE TABLE wb_meta(key TEXT, value TEXT);
                INSERT INTO wb_meta VALUES('schema_version', '5');
                CREATE TABLE wb_rpl(name TEXT, modified_utc TEXT);
                INSERT INTO wb_rpl VALUES('Route A', '2026-02-02');
                CREATE TABLE wb_system(name TEXT);
            """)
            conn.commit()
        report = health.inspect_file(str(source))
        self.assertTrue(report.healthy)
        self.assertEqual((report.kind, report.schema_version), ("Cable Route Workbench", "5"))
        self.assertEqual(report.plans, [("Route A", "2026-02-02")])
        self.assertEqual(report.latest_change, "2026-02-02")
        self.assertEqual(report.counts, {"wb_rpl": 1, "wb_system": 0})

    def test_sync_folders_are_recognised_by_name_and_environment(self):
        sep = os.sep
        home = sep.join(["C:" if os.name == "nt" else "", "Users", "me"])
        marker, variable = health._SYNC_MARKERS[0], health._SYNC_ENV[1]
        with patch.dict(os.environ, {}, clear=False):
            for name in health._SYNC_ENV:
                os.environ.pop(name, None)
            self.assertTrue(health.sync_folder_name(sep.join([home, marker.title() + " - Company", "p", "a.gpkg"])))
            self.assertTrue(health.sync_folder_name(sep.join([home, marker, "a.gpkg"])))
            self.assertEqual(health.sync_folder_name(sep.join([home, "Documents", "a.gpkg"])), "")
            self.assertEqual(health.sync_folder_name(sep.join([home, "Documents", marker + ".gpkg"])), "")
            os.environ[variable] = sep.join([home, "Company Ltd"])
            self.assertTrue(health.sync_folder_name(sep.join([home, "Company Ltd", "p", "a.gpkg"])))
            self.assertEqual(health.sync_folder_name(sep.join([home, "Company Ltd 2", "a.gpkg"])), "")
