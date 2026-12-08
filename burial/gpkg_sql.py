# -*- coding: utf-8 -*-
"""Direct sqlite3 access to the Burial Planner's geometryless registry tables.

A GeoPackage is a SQLite database; the registry tables (``bp_plan``,
``bp_event``, …) carry no geometry, so they can be read and written with
plain SQL instead of the QGIS vector-file writer. The writer path — used
for table creation, migrations and the spatial plan layers — drops and
rewrites a whole table per call (DDL + full re-insert + fsync); this module
replaces that per-edit cost with targeted row operations inside real
transactions.

No QGIS imports (``plugin_log`` falls back to stdlib logging) so the
behaviour is unit-testable headlessly. Connections are cached per file with
``journal_mode=WAL`` and ``synchronous=NORMAL`` (network shares and synced
folders excepted, below). Backups always use the SQLite backup API and validate the new
file; a checkpoint alone cannot make a later raw copy safe while other
connections can still write.

The journal mode is persisted in the database file, so ``connect`` is only
for files already confirmed as plan registries (or being created as one):
use ``has_table`` — read-only and uncached — to probe any other file.
Files on a network share keep SQLite's default rollback journal: WAL needs
shared memory between every process using the file, which network file
systems do not provide (https://www.sqlite.org/wal.html), so concurrent
access from two machines could corrupt a WAL database. Folders kept by a
file-sync client are treated the same way: the
client uploads the database and its ``-wal`` file independently.

Thread contract: main thread only (sqlite3's default same-thread check is
left enabled as a guard). Background tasks never touch the store.
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from typing import Dict, List, Optional, Sequence
from urllib.parse import quote

from ..plugin_log import log_warning
from ..geopackage_health import checked_snapshot, is_corruption, sync_folder_name

_connections: Dict[str, sqlite3.Connection] = {}

_DRIVE_REMOTE = 4  # GetDriveTypeW: a mapped network drive


def _key(path: str) -> str:
    return os.path.normcase(os.path.abspath(path))


def quote_ident(name: str) -> str:
    """Quote a SQL identifier (table/column names come from our schema)."""
    return '"' + str(name).replace('"', '""') + '"'


def is_network_path(path: str) -> bool:
    """True for UNC paths (``\\\\server\\share``) and mapped network drives.

    Detection is Windows-only beyond UNC syntax: other platforms mount
    network file systems at ordinary paths, so the WAL default stands there.
    """
    full = os.path.abspath(path).replace("/", "\\")
    if full.startswith("\\\\"):
        # \\?\C:\… and \\.\… are local long-path/device forms; \\?\UNC\… and
        # \\server\share\… are network paths.
        if full.startswith(("\\\\?\\", "\\\\.\\")):
            return full[4:].upper().startswith("UNC\\")
        return True
    drive = os.path.splitdrive(full)[0]
    if os.name != "nt" or not drive:
        return False
    try:
        import ctypes

        return ctypes.windll.kernel32.GetDriveTypeW(drive + "\\") == _DRIVE_REMOTE
    except (AttributeError, OSError, ValueError):
        return False


def is_transient(exc: BaseException) -> bool:
    """True for lock/busy errors: another connection holds the file."""
    name = str(getattr(exc, "sqlite_errorname", "") or "")
    if name.startswith(("SQLITE_BUSY", "SQLITE_LOCKED")):
        return True
    text = str(exc).lower()
    return "database is locked" in text or "database is busy" in text \
        or "database table is locked" in text


def _readonly_uri(path: str) -> str:
    """``file:`` URI opening ``path`` read-only (never creates anything)."""
    full = os.path.abspath(path).replace("\\", "/")
    if full.startswith("//"):
        full = "//" + full  # UNC: empty URI authority, path //server/share
    elif not full.startswith("/"):
        full = "/" + full   # file:///C:/… (SQLite drops the / before C:)
    return "file:" + quote(full, safe="/:") + "?mode=ro"


def has_table(path: str, table: str) -> bool:
    """Whether ``table`` exists in the SQLite file at ``path``.

    Uses the cached connection when the file already has one; otherwise a
    read-only, uncached connection that is closed before returning — so
    probing an arbitrary GeoPackage never changes its journal mode, never
    creates ``-wal``/``-shm`` sidecars and leaves no handle holding the file
    open. Raises ``sqlite3.Error`` when the file cannot be read as SQLite.
    """
    conn = _connections.get(_key(path))
    if conn is not None:
        try:
            return table_exists(conn, table)
        except sqlite3.Error as exc:
            if is_corruption(exc):
                raise
            pass  # stale cached handle: answer from a fresh read below
    if not os.path.exists(path):
        return False
    probe = sqlite3.connect(_readonly_uri(path), uri=True, timeout=10.0)
    try:
        return table_exists(probe, table)
    finally:
        probe.close()


def connect(path: str) -> sqlite3.Connection:
    """Cached read/write connection to a plan registry. Raises on failure.

    Local files are switched to WAL (persisted in the file — see the module
    docstring); files on a network share use the rollback journal.
    """
    key = _key(path)
    conn = _connections.get(key)
    if conn is not None:
        try:
            conn.execute("SELECT 1")
            return conn
        except sqlite3.Error:
            try:
                conn.close()
            except sqlite3.Error:
                pass
            _connections.pop(key, None)
    if not os.path.exists(path):
        raise sqlite3.OperationalError(f"No such file: {path}")
    conn = sqlite3.connect(path, timeout=10.0)
    conn.row_factory = sqlite3.Row
    try:
        _configure_journal(conn, path)
    except sqlite3.Error:
        conn.close()
        raise
    _connections[key] = conn
    return conn


def _configure_journal(conn: sqlite3.Connection, path: str) -> None:
    if is_network_path(path) or sync_folder_name(path):
        # Rollback journal with the default synchronous=FULL: WAL on a
        # network share is unsafe (see the module docstring), and in a
        # synced folder the -wal file is uploaded separately from the
        # database, so another machine can receive a mismatched pair that
        # SQLite reports as malformed. A file made WAL on a local disk and
        # later moved here is switched back; that needs exclusive access,
        # so it may have to wait for a later open when another connection
        # (a map layer, another session) has the file.
        try:
            mode = conn.execute("PRAGMA journal_mode=DELETE").fetchone()
        except sqlite3.OperationalError as exc:
            if not is_transient(exc):
                raise
            mode = None
        if mode is None or str(mode[0]).lower() == "wal":
            log_warning(
                "Burial Planner: the plan file is on a network share or in "
                "a synced folder but still uses a write-ahead log while "
                f"another connection has it open: {path}")
        return
    try:
        # WAL removes the per-write rollback-journal create/fsync/delete
        # cycle (the dominant cost of small writes on Windows); NORMAL is
        # durable for application data at WAL checkpoints.
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
    except sqlite3.OperationalError as exc:
        if is_transient(exc) or is_corruption(exc):
            raise
        # Read-only file or folder: WAL cannot be switched on, but reads
        # work and a write fails cleanly with a "readonly database" error.
        log_warning(f"Burial Planner: plan file opened read-only ({exc}): "
                    f"{path}")


def checkpoint(path: str, truncate: bool = False) -> bool:
    """Fold the WAL into the main database file (best effort).

    Returns True when the WAL is fully folded at this instant (or absent).
    False means frames may remain in the ``-wal`` sidecar. Neither result
    authorises a raw file copy while other connections can still write.
    """
    conn = _connections.get(_key(path))
    if conn is None:
        return not os.path.exists(path + "-wal")
    mode = "TRUNCATE" if truncate else "PASSIVE"
    try:
        row = conn.execute(f"PRAGMA wal_checkpoint({mode})").fetchone()
    except sqlite3.Error:
        return False
    if row is None:
        return False
    try:
        busy, log_frames, moved = int(row[0]), int(row[1]), int(row[2])
    except (TypeError, ValueError, IndexError):
        return False
    return busy == 0 and log_frames == moved


def backup_to(path: str, target: str) -> bool:
    """WAL-safe, checked snapshot; refuses to overwrite existing output."""
    try:
        checked_snapshot(path, target)
        return True
    except (sqlite3.Error, OSError, TimeoutError):
        return False


def close(path: Optional[str] = None) -> None:
    """Checkpoint and close one cached connection (or all of them)."""
    keys = [_key(path)] if path else list(_connections)
    for key in keys:
        conn = _connections.pop(key, None)
        if conn is None:
            continue
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.Error:
            pass
        try:
            conn.close()
        except sqlite3.Error:
            pass


def table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type IN ('table', 'view') "
        "AND name = ?", (table,)).fetchone()
    return row is not None


def table_columns(conn: sqlite3.Connection, table: str) -> List[str]:
    """Column names of ``table`` excluding the OGR ``fid`` primary key."""
    rows = conn.execute(f"PRAGMA table_info({quote_ident(table)})").fetchall()
    return [str(r["name"]) for r in rows if str(r["name"]).lower() != "fid"]


def _coerce(value):
    """Python value → sqlite parameter (bools become ints; rest pass)."""
    if isinstance(value, bool):
        return int(value)
    return value


@contextmanager
def transaction(conn: sqlite3.Connection):
    """One write transaction; nests by joining the outer transaction."""
    if conn.in_transaction:
        yield conn
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def read_rows(conn: sqlite3.Connection, table: str,
              where: str = "", params: Sequence = ()) -> List[Dict]:
    columns = table_columns(conn, table)
    if not columns:
        return []
    sql = "SELECT " + ", ".join(quote_ident(c) for c in columns) \
          + " FROM " + quote_ident(table)
    if where:
        sql += " WHERE " + where
    return [dict(zip(columns, row))
            for row in conn.execute(sql, tuple(params)).fetchall()]


def insert_rows(conn: sqlite3.Connection, table: str,
                rows: Sequence[Dict]) -> None:
    """Insert rows (columns from the live table; missing keys become NULL)."""
    if not rows:
        return
    columns = table_columns(conn, table)
    sql = ("INSERT INTO " + quote_ident(table) + " ("
           + ", ".join(quote_ident(c) for c in columns) + ") VALUES ("
           + ", ".join("?" for _c in columns) + ")")
    values = [tuple(_coerce(row.get(c)) for c in columns) for row in rows]
    with transaction(conn):
        conn.executemany(sql, values)


def delete_where(conn: sqlite3.Connection, table: str,
                 where: str, params: Sequence = ()) -> None:
    with transaction(conn):
        conn.execute("DELETE FROM " + quote_ident(table)
                     + " WHERE " + where, tuple(params))


def delete_keys(conn: sqlite3.Connection, table: str, key_column: str,
                keys: Sequence[str]) -> None:
    keys = [str(k) for k in keys]
    if not keys:
        return
    with transaction(conn):
        for start in range(0, len(keys), 500):
            chunk = keys[start:start + 500]
            conn.execute(
                "DELETE FROM " + quote_ident(table) + " WHERE "
                + quote_ident(key_column) + " IN ("
                + ", ".join("?" for _k in chunk) + ")", tuple(chunk))


def upsert_rows(conn: sqlite3.Connection, table: str, key_column: str,
                rows: Sequence[Dict]) -> None:
    """Replace rows by key: delete existing keys, insert the new rows."""
    rows = list(rows)
    if not rows:
        return
    with transaction(conn):
        delete_keys(conn, table, key_column,
                    [str(r.get(key_column)) for r in rows])
        insert_rows(conn, table, rows)


def replace_where(conn: sqlite3.Connection, table: str,
                  where: str, params: Sequence,
                  rows: Sequence[Dict]) -> None:
    """Atomically replace every row matching ``where`` with ``rows``."""
    with transaction(conn):
        conn.execute("DELETE FROM " + quote_ident(table)
                     + " WHERE " + where, tuple(params))
        insert_rows(conn, table, rows)
