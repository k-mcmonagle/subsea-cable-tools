"""SQLite diagnostics, checked snapshots and recovery copies; no QGIS or source-file writes.

These checks establish SQLite structural integrity, not which competing copy
contains the user's intended edits or whether all GeoPackage features are valid.
"""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass, field
import os
import sqlite3
import time
from urllib.parse import quote


def is_corruption(exc: BaseException) -> bool:
    code = getattr(exc, "sqlite_errorcode", 0) or 0
    return (code & 255) in (11, 26) or any(text in str(exc).lower() for text in (
        "database disk image is malformed", "file is not a database",
        "database corruption", "malformed database schema"))


def damage_help(menu: str) -> str:
    """What to do about a file SQLite reports as damaged; ``menu`` is the tool's file menu."""
    return ("SQLite reports this file as damaged. This usually means it was synced or copied while "
            "open, or sits beside -wal / -shm files from another machine; the data is often intact. "
            f"Keep the file and its sidecar files as they are, then use {menu} → Check / recover "
            "GeoPackages → Recover into a new file.")


SIDECARS = ("-wal", "-shm", "-journal")

# Sync clients keep a local folder and upload each file on its own schedule, so
# a database and its write-ahead log can arrive on another machine from
# different moments. These are the default folder names and environment
# variables of common clients; they are matched, never shown.
_SYNC_MARKERS = ("onedrive", "sharepoint", "dropbox", "google drive", "googledrive", "my drive",
                 "icloud", "box sync", "nextcloud", "owncloud", "syncthing", "pcloud")
_SYNC_ENV = ("OneDrive", "OneDriveCommercial", "OneDriveConsumer")
_SYNCED = "synced folder"


def sync_folder_name(path: str) -> str:
    """``"synced folder"`` when a file-sync client's folder holds ``path``, else ''.

    A best-effort guess from the path alone: the folders the sync clients
    report in the environment, then their default folder names (a library
    synced from a team site sits in a folder named after the organisation,
    which only the environment variables or a renamed folder would reveal).
    """
    full = os.path.normcase(os.path.abspath(path))
    for variable in _SYNC_ENV:
        root = os.environ.get(variable)
        if root:
            root = os.path.normcase(os.path.abspath(root))
            if full == root or full.startswith(root.rstrip("/" + os.sep) + os.sep):
                return _SYNCED
    parts = [part.lower() for part in os.path.dirname(full).replace(os.sep, "/").split("/") if part]
    for part in parts:
        for marker in _SYNC_MARKERS:
            if part == marker or part.startswith((marker + " ", marker + "-", marker + "_", marker + "(")):
                return _SYNCED
    return ""


def sidecars(path: str) -> dict:
    """Existing ``-wal`` / ``-shm`` / ``-journal`` files beside ``path`` and their sizes."""
    found = {}
    for suffix in SIDECARS:
        try:
            found[suffix] = os.path.getsize(path + suffix)
        except OSError:
            pass
    return found


def _uri(path: str, query: str) -> str:
    full = os.path.abspath(path).replace("\\", "/")
    if full.startswith("//"):
        full = "//" + full
    elif not full.startswith("/"):
        full = "/" + full
    return "file:" + quote(full, safe="/:") + "?" + query


def readonly_connection(path: str) -> sqlite3.Connection:
    return sqlite3.connect(_uri(path, "mode=ro"), uri=True, timeout=2.0)


def main_file_connection(path: str) -> sqlite3.Connection:
    """Read the main database file alone, ignoring its ``-wal`` and ``-journal``.

    For recovery only: when a sync client has paired the file with another
    machine's write-ahead log, SQLite applies that log and reports the result
    as malformed, while the main file by itself is still a complete database
    as of its last checkpoint. Nothing is locked or written. Callers must
    integrity-check what they read: the file may be mid-change.
    """
    if not os.path.isfile(path):
        raise sqlite3.OperationalError(f"No such file: {path}")
    return sqlite3.connect(_uri(path, "immutable=1"), uri=True, timeout=2.0)


def _integrity(conn: sqlite3.Connection) -> None:
    messages = [str(row[0]) for row in conn.execute("PRAGMA integrity_check(20)")]
    if messages != ["ok"]:
        raise sqlite3.DatabaseError("SQLite integrity check failed:\n" + "\n".join(messages))


def checked_snapshot(source: str, target: str, *, rebuild_indexes: bool = False,
                     timeout: float = 60.0, prepare_copy=None, main_file_only: bool = False) -> str:
    """Create a new, validated SQLite snapshot, including committed WAL data.

    Never overwrite an existing path. An index rebuild operates only on the new
    copy. No unreadable tables/rows are skipped; unsuccessful output is removed.
    A separate read-only connection also works when QGIS owns all live handles.
    An optional prepare_copy callback updates the destination in one transaction
    before the final integrity check. ``main_file_only`` reads the source
    without its sidecar files (see :func:`main_file_connection`): changes still
    in the write-ahead log are left out.
    """
    if os.path.realpath(source) == os.path.realpath(target):
        raise ValueError("Choose a new file; the source must be preserved.")
    deadline = time.monotonic() + timeout

    def progress(*_args):
        if time.monotonic() > deadline:
            raise TimeoutError("The snapshot timed out. Close other editors and try again.")

    # Exclusive creation makes ownership unambiguous, including on failure.
    fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(fd)
    try:
        opener = main_file_connection if main_file_only else readonly_connection
        with closing(opener(source)) as src, closing(sqlite3.connect(target)) as dest:
            src.backup(dest, pages=256, progress=progress, sleep=0.05)
            dest.set_progress_handler(lambda: int(time.monotonic() > deadline), 10000)
            # Standalone file for hand-off: do not leave a WAL dependency.
            dest.execute("PRAGMA journal_mode=DELETE")
            if prepare_copy is not None:
                with dest:
                    dest.execute("BEGIN IMMEDIATE")
                    prepare_copy(dest)
            if rebuild_indexes:
                dest.execute("REINDEX")
                dest.commit()
            _integrity(dest)
        return target
    except BaseException:
        _remove_output(target)
        raise


def _remove_output(target: str) -> None:
    for suffix in ("",) + SIDECARS:
        try:
            os.remove(target + suffix)
        except OSError:
            pass


def migration_snapshot(path: str, label: str) -> str:
    """Keep every previous backup, including backups a user may have opened."""
    stem, ext = os.path.splitext(path)
    base = f"{stem}.{label}.bak"
    for number in range(10000):
        target = base + (f".{number}" if number else "") + ext
        try:
            return checked_snapshot(path, target)
        except FileExistsError:
            continue
    raise OSError("Too many backup files; choose another location.")


# --------------------------------------------------------------------------
# Recovery into a new file
# --------------------------------------------------------------------------

@dataclass
class Recovery:
    """What :func:`recover` produced. ``complete`` is False when rows or tables may be missing."""
    target: str
    method: str
    summary: str
    complete: bool = True
    notes: list = field(default_factory=list)


_RTREE_SHADOWS = ("_node", "_rowid", "_parent")


def _quote(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'


def _copy_rows(src, dest, table: str, progress) -> tuple:
    """Copy every readable row of ``table``; returns (rows copied, error text or '').

    Reads forwards until SQLite reports damage, then backwards from the end
    to the damaged point, so one bad page costs only the rows stored on it.
    """
    info = dest.execute(f"PRAGMA table_xinfo({_quote(table)})").fetchall()
    columns = [row[1] for row in info if row[6] == 0]  # skip generated/hidden columns
    if not columns:
        return 0, "no columns"
    keys = [row for row in info if row[5]]
    # An INTEGER PRIMARY KEY column is the rowid; other tables carry it separately.
    alias = len(keys) == 1 and str(keys[0][2]).upper() == "INTEGER"
    names = ", ".join(_quote(c) for c in columns)
    insert = (f"INSERT OR IGNORE INTO {_quote(table)} ({names}) VALUES ({', '.join('?' * len(columns))})")
    with_rowid = True
    try:
        src.execute(f"SELECT rowid FROM {_quote(table)} LIMIT 1").fetchall()
    except sqlite3.Error:
        with_rowid = False  # WITHOUT ROWID table, or unreadable: plain scan below
    if with_rowid and not alias:
        insert = (f"INSERT OR IGNORE INTO {_quote(table)} (rowid, {names}) "
                  f"VALUES (?, {', '.join('?' * len(columns))})")
    select = f"SELECT {'rowid, ' if with_rowid else ''}{names} FROM {_quote(table)}"
    copied, error, last = 0, "", None

    def pump(cursor):
        nonlocal copied, last
        batch = []

        def flush():
            nonlocal copied, last
            if not batch:
                return
            rows = batch[:]
            del batch[:]
            if with_rowid:
                last = rows[-1][0]
                if alias:
                    rows = [row[1:] for row in rows]
            before = dest.total_changes
            dest.executemany(insert, rows)
            copied += dest.total_changes - before

        try:
            # Row by row: a batch fetch that fails would discard the rows before the damage.
            for row in cursor:
                batch.append(row)
                if len(batch) >= 500:
                    progress()
                    flush()
        finally:
            flush()

    try:
        pump(src.execute(select + (" ORDER BY rowid" if with_rowid else "")))
        return copied, ""
    except sqlite3.Error as exc:
        error = str(exc)
    if with_rowid:
        try:
            reached = last
            where = f" WHERE rowid > {int(reached)}" if reached is not None else ""
            pump(src.execute(select + where + " ORDER BY rowid DESC"))
        except sqlite3.Error:
            pass
    return copied, error


def salvage_copy(source: str, target: str, *, main_file_only: bool = False,
                 timeout: float = 600.0) -> Recovery:
    """Build a new database from every table and row that can still be read.

    For files whose structure SQLite rejects. Tables are recreated from their
    saved definitions and filled row by row; spatial indexes that cannot be
    copied are left out (the layer still opens, and the index can be rebuilt
    from the layer's properties); indexes, views and triggers are recreated
    last. The source is only read. The new file is kept only if at least one
    table was recovered and it passes the integrity check; ``notes`` lists
    everything that could not be carried over.
    """
    if os.path.realpath(source) == os.path.realpath(target):
        raise ValueError("Choose a new file; the source must be preserved.")
    deadline = time.monotonic() + timeout

    def progress():
        if time.monotonic() > deadline:
            raise TimeoutError("The recovery timed out.")

    notes, recovered, partial = [], 0, False
    fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(fd)
    try:
        opener = main_file_connection if main_file_only else readonly_connection
        with closing(opener(source)) as src, closing(sqlite3.connect(target)) as dest:
            # Tolerate schema entries this SQLite cannot parse: the rest stays readable.
            src.execute("PRAGMA writable_schema=ON")
            objects = src.execute(
                "SELECT type, name, tbl_name, sql FROM sqlite_master WHERE sql IS NOT NULL").fetchall()
            for pragma in ("application_id", "user_version"):
                try:
                    value = int(src.execute(f"PRAGMA {pragma}").fetchone()[0])
                    dest.execute(f"PRAGMA {pragma}={value}")
                except (sqlite3.Error, TypeError, ValueError):
                    pass
            tables = [o for o in objects if o[0] == "table" and not o[1].lower().startswith("sqlite_")]
            virtual = [o for o in tables if o[3].lstrip().upper().startswith("CREATE VIRTUAL")]
            shadows = {v[1] + suffix for v in virtual for suffix in _RTREE_SHADOWS}
            plain = [o for o in tables if o not in virtual and o[1] not in shadows]
            dest.execute("BEGIN")
            for _type, name, _tbl, sql in plain:
                progress()
                try:
                    dest.execute(sql)
                except sqlite3.Error as exc:
                    notes.append(f"Table {name} was not recovered (its definition is unreadable: {exc}).")
                    partial = True
                    continue
                copied, error = _copy_rows(src, dest, name, progress)
                recovered += 1
                if error:
                    partial = True
                    notes.append(f"Table {name}: {copied} rows recovered, then unreadable data ({error}). "
                                 "Some rows are missing.")
            try:
                rows = src.execute("SELECT name, seq FROM sqlite_sequence").fetchall()
                dest.execute("DELETE FROM sqlite_sequence")
                dest.executemany("INSERT INTO sqlite_sequence(name, seq) VALUES (?, ?)", rows)
            except sqlite3.Error:
                pass  # no AUTOINCREMENT tables, or the counters are unreadable (they are re-derived)
            dropped = []
            for _type, name, _tbl, sql in virtual:
                progress()
                try:
                    dest.execute("SAVEPOINT virtual_table")
                    dest.execute(sql)
                    width = len(dest.execute(f"PRAGMA table_info({_quote(name)})").fetchall())
                    cursor = src.execute(f"SELECT * FROM {_quote(name)}")
                    while True:
                        progress()
                        rows = cursor.fetchmany(500)
                        if not rows:
                            break
                        dest.executemany(
                            f"INSERT INTO {_quote(name)} VALUES ({', '.join('?' * width)})", rows)
                    dest.execute("RELEASE virtual_table")
                except sqlite3.Error as exc:
                    dest.execute("ROLLBACK TO virtual_table")
                    dest.execute("RELEASE virtual_table")
                    dropped.append(name)
                    notes.append(f"Spatial index {name} was not recovered ({exc}); the layer opens without "
                                 "it. Recreate it from Layer Properties → Source if drawing is slow.")
            for name in dropped:
                try:
                    dest.execute("DELETE FROM gpkg_extensions WHERE extension_name = 'gpkg_rtree_index' "
                                 "AND 'rtree_' || table_name || '_' || column_name = ?", (name,))
                except sqlite3.Error:
                    pass
            for kind in ("index", "view", "trigger"):
                for type_, name, _tbl, sql in objects:
                    if type_ != kind or any(name.startswith(d + "_") for d in dropped):
                        continue
                    progress()
                    try:
                        dest.execute(sql)
                    except sqlite3.Error as exc:
                        notes.append(f"The {kind} {name} was not recreated ({exc}).")
            dest.commit()
            if not recovered:
                raise sqlite3.DatabaseError("No table could be read from this file.")
            _integrity(dest)
    except BaseException:
        _remove_output(target)
        raise
    summary = ("Rebuilt from the tables and rows that could still be read"
               + (" in the main file alone" if main_file_only else "") + ". "
               + ("Some data could not be read and is missing; see the notes."
                  if partial else "Every table was read to the end."))
    return Recovery(target, "salvage_main_file" if main_file_only else "salvage", summary,
                    complete=not partial, notes=notes)


_WAL_LEFT_OUT = ("Edits that were still in the write-ahead log when the file was copied or synced are not "
                 "included: compare the plans and dates with the other copies before adopting this file.")


def recover(source: str, target: str, timeout: float = 600.0) -> Recovery:
    """Create the best new copy of ``source`` that can be made, trying the gentlest method first.

    1. an exact checked copy; 2. the same with indexes rebuilt; 3. the main
    file without its sidecar files (a write-ahead log from another machine
    or session makes a sound file look malformed); 4. a table-by-table
    salvage, with and without the sidecars, keeping whichever recovers more.
    The source and its sidecars are never changed. Raises when nothing
    usable could be produced; ``FileExistsError`` when ``target`` exists.
    """
    if os.path.lexists(target):
        raise FileExistsError(f"{target} already exists. Choose a new filename.")
    if not os.path.isfile(source):
        raise sqlite3.OperationalError(f"No such file: {source}")
    deadline = time.monotonic() + timeout
    failures = []

    def attempt(label, **options):
        try:
            checked_snapshot(source, target, timeout=max(1.0, deadline - time.monotonic()), **options)
            return True
        except (sqlite3.Error, OSError) as exc:
            if isinstance(exc, FileExistsError):
                raise
            failures.append(f"Tried without success: {label.lower()} ({_first_line(exc)}).")
            return False

    if attempt("Exact copy"):
        return Recovery(target, "copy", "SQLite found no damage: this is an exact, checked copy.")
    if attempt("Copy with indexes rebuilt", rebuild_indexes=True):
        return Recovery(target, "reindex", "The table data was sound; damaged indexes were rebuilt.",
                        notes=failures)
    found = sidecars(source)
    if found:
        names = ", ".join(os.path.basename(source) + suffix for suffix in found)
        for label, options in (("Main file without sidecars", {}),
                               ("Main file without sidecars, indexes rebuilt", {"rebuild_indexes": True})):
            if attempt(label, main_file_only=True, **options):
                return Recovery(
                    target, "main_file",
                    f"The main file is sound; the sidecar files beside it ({names}) do not belong to this "
                    "copy of the file, which is typical after a file sync or a copy made while QGIS had "
                    "the file open. They were left out.", complete=False,
                    notes=[_WAL_LEFT_OUT] + failures)
    best = None
    for main_only in ((False, True) if found else (False,)):
        staged = target if best is None else target + ".alt"
        try:
            result = salvage_copy(source, staged, main_file_only=main_only,
                                  timeout=max(1.0, deadline - time.monotonic()))
        except (sqlite3.Error, OSError) as exc:
            if isinstance(exc, FileExistsError):
                raise
            failures.append("Tried without success: rebuild from readable tables"
                            + (" of the main file alone" if main_only else "") + f" ({_first_line(exc)}).")
            continue
        if best is None:
            best = result
            if result.complete:
                break
        elif _row_total(staged) > _row_total(target):
            os.replace(staged, target)
            best = result
            best.target = target
            best.notes.insert(0, _WAL_LEFT_OUT)
        else:
            _remove_output(staged)
    if best is None:
        raise sqlite3.DatabaseError(
            "This file could not be recovered. Keep it, and look for an earlier copy: a *.bak.gpkg file "
            "beside it, the sync service's version history, or a colleague's copy.\n" + "\n".join(failures))
    best.notes.extend(failures)
    return best


def _first_line(exc: BaseException) -> str:
    return (str(exc).splitlines() or [type(exc).__name__])[0].rstrip(":. ")


def _row_total(path: str) -> int:
    total = 0
    with closing(readonly_connection(path)) as conn:
        for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall():
            try:
                total += conn.execute(f"SELECT COUNT(*) FROM {_quote(name)}").fetchone()[0]
            except sqlite3.Error:
                pass
    return total


# --------------------------------------------------------------------------
# Inspection
# --------------------------------------------------------------------------

# Meta table -> (tool name, table holding the named items, its name column, change-time column).
TOOL_FILES = {
    "bp_meta": ("Burial Planner", "bp_plan", "name", "modified_utc"),
    "wb_meta": ("Cable Route Workbench", "wb_rpl", "name", "modified_utc"),
    "pow_meta": ("Planner", "", "", ""),
    "sa_meta": ("Span & Slack Analysis", "", "", ""),
}
_BURIAL_COUNTS = ("bp_event", "bp_section", "bp_change_log", "bp_cpt", "bp_cpt_data",
                  "bp_ground_profile", "bp_ground_dataset")


@dataclass
class FileHealth:
    path: str
    healthy: bool = False
    error: str = ""
    schema_version: str = ""
    plans: list = field(default_factory=list)
    latest_change: str = ""
    counts: dict = field(default_factory=dict)
    saved_times: dict = field(default_factory=dict)
    notes: list = field(default_factory=list)
    kind: str = ""
    sidecars: dict = field(default_factory=dict)
    # True when the file fails as found but its main file alone passes the check.
    sidecar_mismatch: bool = False
    sync_folder: str = ""


def _read_details(conn, report: FileHealth) -> None:
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}

    def query(sql):
        try:
            return conn.execute(sql).fetchall()
        except sqlite3.Error as exc:
            report.notes.append(str(exc))
            return []

    def columns(table):
        return {r[1] for r in query(f'PRAGMA table_info("{table}")')}

    meta = next((name for name in TOOL_FILES if name in tables), "")
    if not meta:
        report.notes.append("No Subsea Cable Tools registry found in this file.")
        return
    report.kind, items, name_column, time_column = TOOL_FILES[meta]
    rows = query(f"SELECT value FROM {meta} WHERE key='schema_version'")
    report.schema_version = str(rows[0][0]) if rows else ""
    if items and items in tables:
        have = columns(items)
        if name_column in have:
            stamp = time_column if time_column in have else "NULL"
            report.plans = query(f'SELECT "{name_column}", {stamp} FROM "{items}" ORDER BY 1')
    prefix = meta[:-len("meta")]
    if meta == "bp_meta":
        if "bp_change_log" in tables:
            rows = query("SELECT MAX(utc) FROM bp_change_log")
            report.latest_change = str(rows[0][0] or "") if rows else ""
        counted = [t for t in _BURIAL_COUNTS if t in tables]
    else:
        counted = sorted(t for t in tables if t.startswith(prefix) and t != meta)[:20]
    for table in counted:
        rows = query(f'SELECT COUNT(*) FROM "{table}"')
        if rows:
            report.counts[table] = rows[0][0]
    for table, column in (("bp_analysis", "modified_utc"), ("bp_generation", "run_utc"),
                          ("bp_ground_dataset", "updated_utc"), ("bp_cpt_campaign", "imported_utc"),
                          ("wb_rpl", "modified_utc"), ("wb_assembly", "modified_utc")):
        if table in tables and column in columns(table):
            rows = query(f'SELECT MAX("{column}") FROM "{table}"')
            if rows and rows[0][0]:
                report.saved_times[table] = str(rows[0][0])
    if not report.latest_change and report.saved_times:
        report.latest_change = max(report.saved_times.values())


def _inspect(report: FileHealth, opener, deadline: float) -> None:
    with closing(opener(report.path)) as conn:
        conn.set_progress_handler(lambda: int(time.monotonic() > deadline), 10000)
        conn.execute("BEGIN")  # all metadata and integrity from one read snapshot
        try:
            _integrity(conn)
            report.healthy = True
        except sqlite3.Error as exc:
            report.error = str(exc)
        _read_details(conn, report)


def inspect_file(path: str, timeout: float = 60.0) -> FileHealth:
    """Inspect independently; keep partial readable details clearly qualified.

    When the file fails as found but has sidecar files, the main file is
    checked again on its own: a pass there means the sidecars are the
    problem (``sidecar_mismatch``) and the details shown are the main file's.
    """
    report = FileHealth(path, sidecars=sidecars(path), sync_folder=sync_folder_name(path))
    deadline = time.monotonic() + timeout
    try:
        _inspect(report, readonly_connection, deadline)
    except (sqlite3.Error, OSError) as exc:
        report.healthy = False
        report.error = str(exc)
    if not report.healthy and report.sidecars and os.path.isfile(path):
        alone = FileHealth(path)
        try:
            _inspect(alone, main_file_connection, deadline)
        except (sqlite3.Error, OSError):
            alone.healthy = False
        if alone.healthy:
            report.sidecar_mismatch = True
            for name in ("kind", "schema_version", "plans", "latest_change", "counts", "saved_times"):
                setattr(report, name, getattr(alone, name))
            report.notes = [
                "The main file passes the check when its sidecar files ("
                + ", ".join(os.path.basename(path) + suffix for suffix in report.sidecars)
                + ") are ignored, so they do not belong to this copy of the file. The details shown are "
                "the main file's. Recover into a new file keeps them and leaves the sidecars out."
            ] + alone.notes
    if report.sync_folder:
        report.notes.append(
            f"This file is in a {report.sync_folder}. Sync services upload a GeoPackage and its "
            "sidecar files separately, so a file edited on two machines, or synced while QGIS has it "
            "open, can arrive damaged. Close QGIS and let the sync finish before another person opens it.")
    return report
