# -*- coding: utf-8 -*-
"""BurialStore — GeoPackage persistence for the Burial Planner.

One GeoPackage per QGIS project (default ``<project>_burial_plans.gpkg``
in the burial_plans subfolder, path remembered in project custom properties and
user-overridable), auto-created on first plan — the ``planner/store.py``
pattern. Registry tables are geometryless GPKG layers read/written whole;
per-plan spatial layers (sections/events) are written via
``write_spatial_layer``. Never deletes registry rows on project teardown;
backs the file up before every migration step.
"""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
from contextlib import closing, contextmanager
from functools import wraps
from typing import Dict, List, Optional, Sequence

from ..geopackage_health import checked_snapshot, migration_snapshot, readonly_connection

from qgis.core import QgsCoordinateTransformContext, QgsProject, QgsVectorLayer

from ..processing.cable_lay_parsers import (
    fields_from_specs,
    open_gpkg_layer,
    write_layer_to_gpkg,
)
from .. import schema_guard
from ..plugin_log import log_exception, log_warning
from ..qgis_compat import WKB_NO_GEOMETRY
from . import change_log, gpkg_sql, schema, section_notes, tools

PROJECT_SCOPE = "SubseaCableTools"
PROJECT_KEY_GPKG = "burial_gpkg"


def project_gpkg_path(project: Optional[QgsProject] = None) -> Optional[str]:
    """Burial Planner GeoPackage path stored in the QGIS project, if any."""
    project = project or QgsProject.instance()
    from ..project_storage import read_project_path

    return read_project_path(project, PROJECT_KEY_GPKG, "burial_plans")


def set_project_gpkg_path(path: str, project: Optional[QgsProject] = None) -> None:
    project = project or QgsProject.instance()
    from ..project_storage import write_project_path

    write_project_path(project, PROJECT_KEY_GPKG, path)


def default_project_gpkg_path(project: Optional[QgsProject] = None, prefer_existing: bool = True) -> str:
    project = project or QgsProject.instance()
    return schema.default_gpkg_path(project.fileName(), project.title(), prefer_existing)


def _checked_write(method):
    """Check the live format while holding the same writer lock as the edit."""
    @wraps(method)
    def write(self, *args, **kwargs):
        with self.transaction():
            return method(self, *args, **kwargs)
    return write


class BurialStore:
    """CRUD access to one Burial Planner GeoPackage."""

    # True only for the ``DetachedStore`` stand-in (no plan file open).
    detached = False

    def __init__(self, gpkg_path: str,
                 transform_context: Optional[QgsCoordinateTransformContext] = None):
        self.gpkg_path = gpkg_path
        self.transform_context = transform_context or QgsProject.instance().transformContext()
        # Next change-log seq per plan, so appends need not re-read the log
        # (legacy path only; the SQL path derives it in-transaction).
        self._change_seq: Dict[str, int] = {}
        # None = not probed yet; False = this file refused the direct-SQL
        # fast path, use the legacy whole-table writer for everything.
        self._sql_mode: Optional[bool] = None

    # -- direct-SQL fast path -------------------------------------------------
    def _sql(self) -> Optional[sqlite3.Connection]:
        """The cached sqlite connection, or None when in legacy mode.

        Probed once per store: the registry must exist and be readable via
        plain SQL. The probe is read-only (``gpkg_sql.has_table``): the
        cached connection switches the file to WAL for good, so it is only
        opened once ``bp_meta`` confirms a plan registry. Mixing per-call
        fallbacks with open transactions could deadlock against the writer,
        so the mode is decided per store, not per call;
        ``ensure_created``/``migrate`` reset the probe after they (re)create
        tables through the legacy writer.

        Legacy mode is a last resort for files sqlite3 cannot read at all
        (read-only files still open through SQL). A lock held by another
        session raises instead: falling back would make every later edit of
        this store non-atomic because of one busy moment.
        """
        if self._sql_mode is False:
            return None
        if not os.path.exists(self.gpkg_path):
            return None  # not a failure — the file may be created later
        try:
            if self._sql_mode is None:
                if not gpkg_sql.has_table(self.gpkg_path, schema.TABLE_META):
                    return None  # not a plan registry (yet); re-probe later
                self._sql_mode = True
            return gpkg_sql.connect(self.gpkg_path)
        except sqlite3.Error as exc:
            if gpkg_sql.is_transient(exc) or gpkg_sql.is_corruption(exc):
                raise
            self._log_sql_fallback("open", exc)
            self._sql_mode = False
            return None

    def _log_sql_fallback(self, action: str, exc: Exception) -> None:
        log_warning(
            f"Burial Planner: direct SQLite access failed ({action}: {exc}); "
            f"using the legacy writer for {self.gpkg_path}. Edits that "
            "touch several tables are not atomic in this mode.")

    @contextmanager
    def transaction(self):
        """Group several writes into one atomic commit (SQL mode).

        Legacy mode has no transactional writer; the context is then a
        no-op. Its multi-table operations (delete / duplicate plan) order
        their writes so an interruption leaves a retryable state instead.
        """
        conn = self._sql()
        if conn is None:
            self._file_meta()
            yield
            return
        with gpkg_sql.transaction(conn):
            self._sql_file_format(conn)
            yield

    def close(self) -> None:
        """Checkpoint and release the cached SQL connection (if any)."""
        gpkg_sql.close(self.gpkg_path)

    # -- lifecycle ----------------------------------------------------------
    def exists(self) -> bool:
        """Whether the file holds a plan registry.

        A pure query: read-only and uncached, so checking an arbitrary
        GeoPackage (Open existing plans, project-open layer repair) never
        switches it to WAL, creates sidecar files or keeps it open.
        """
        if not os.path.exists(self.gpkg_path):
            return False
        if self._sql_mode is not False:
            try:
                return gpkg_sql.has_table(self.gpkg_path, schema.TABLE_META)
            except sqlite3.Error as exc:
                if gpkg_sql.is_transient(exc) or gpkg_sql.is_corruption(exc):
                    raise
        return open_gpkg_layer(self.gpkg_path, schema.TABLE_META) is not None

    def ensure_created(self) -> None:
        meta = self._file_meta()
        self._ensure_tables(meta)

    def _file_meta(self) -> Dict:
        """Check compatibility before opening the WAL writer, including on a refused file."""
        if self.detached or not os.path.isfile(self.gpkg_path):
            return {}
        try:
            with closing(readonly_connection(self.gpkg_path)) as conn:
                if not gpkg_sql.table_exists(conn, schema.TABLE_META):
                    return {}
                return self._sql_file_format(conn)
        except sqlite3.Error as exc:
            if gpkg_sql.is_transient(exc) or gpkg_sql.is_corruption(exc):
                raise
            layer = open_gpkg_layer(self.gpkg_path, schema.TABLE_META)
            if layer is None:
                raise
            meta = {f["key"]: f["value"] for f in layer.getFeatures()}
            self._check_version(meta)
            if meta.get("schema_version") == "14":
                sections = open_gpkg_layer(self.gpkg_path, schema.TABLE_SECTION)
                self._check_notes_field(sections is not None and sections.fields().indexFromName("user_notes_json") >= 0)
            return meta

    def _sql_file_format(self, conn):
        meta = dict(conn.execute("SELECT key, value FROM bp_meta WHERE key IN ('schema_version', 'min_compatible_version')"))
        self._check_version(meta)
        if meta.get("schema_version") == "14":
            self._check_notes_field(any(r[1] == "user_notes_json" for r in conn.execute("PRAGMA table_info(bp_section)")))
        return meta

    @staticmethod
    def _check_notes_field(present):
        if not present:
            raise ValueError("This file records schema 14 but its section notes field is missing. "
                             "Use Plan file → Check / recover GeoPackages to compare earlier copies.")

    def _check_version(self, meta) -> None:
        schema_guard.check(meta, schema.SCHEMA_VERSION, f"The plan file {os.path.basename(self.gpkg_path)}")

    def _ensure_tables(self, meta) -> None:
        folder = os.path.dirname(os.path.abspath(self.gpkg_path))
        if folder and not os.path.isdir(folder):
            os.makedirs(folder)
        created = False
        for table, specs in schema.REGISTRY_TABLES.items():
            if not self._table_exists(table):
                self._write_table_rows(table, specs, [])
                created = True
        if created and self._sql_mode is not False:
            self._sql_mode = None  # tables changed under us — re-probe
        if "schema_version" not in meta:
            self.write_meta("schema_version", str(schema.SHARED_SCHEMA_VERSION))
            self.write_meta("created_utc", schema.utc_now_iso())

    def migrate(self) -> None:
        """Bring older files up to the shared format, with a checked backup at each step.

        A file from a newer plugin version raises
        :class:`~..schema_guard.NewerVersionError` before anything is written.
        """
        self._migrate_shared_format(backup_steps=True)

    def _migrate_shared_format(self, *, backup_steps):
        meta = self._file_meta()
        current = int(meta.get("schema_version", schema.SHARED_SCHEMA_VERSION))
        if backup_steps and current < schema.SHARED_SCHEMA_VERSION:
            if not self.backup_before(f"migrate_v{current}"):
                raise OSError("The migration was stopped because no checked backup was created.")
        self._ensure_tables(meta)
        first = current
        while current < schema.SHARED_SCHEMA_VERSION:
            if backup_steps and current != first:
                if not self.backup_before(f"migrate_v{current}"):
                    raise OSError("The migration was stopped because no checked backup was created.")
            migrator = MIGRATIONS.get(current)
            if migrator is not None:
                migrator(self)
            current += 1
            self.write_meta("schema_version", str(current))
        if self._sql_mode is not False:
            self._sql_mode = None  # migrations rewrite tables — re-probe

    def backup_before(self, label: str) -> Optional[str]:
        if not os.path.exists(self.gpkg_path):
            return None
        # Never fall back to a raw copy of a live SQLite file. Failure must
        # stop the migration, and an existing backup must stay untouched.
        return migration_snapshot(self.gpkg_path, schema.sanitize_slug(label))

    def supports_extended_fields(self) -> bool:
        meta = self._file_meta()
        minimum = meta.get(schema_guard.MIN_COMPATIBLE_KEY) or meta.get("schema_version") or 0
        return int(minimum) >= 14 and int(meta.get("schema_version") or 0) >= 14

    def file_version(self) -> int:
        meta = self._file_meta()
        if not meta.get("schema_version"):
            raise ValueError("This plan file has no recorded schema version. Check its saved copies before editing.")
        return int(meta["schema_version"])

    def _check_extended_rows(self, table, rows):
        if table == schema.TABLE_SECTION:
            extended = any(r.get("user_notes_json") not in (None, "", "{}") for r in rows)
        elif table == schema.TABLE_PLAN:
            extended = any(section_notes.note_columns(r) for r in rows)
        elif table == schema.TABLE_TOOL:
            extended = tools.has_slope_limits(rows)
        else:
            return
        if extended and not self.supports_extended_fields():
            raise ValueError("Named note columns and tool slope limits need a schema 14 working copy. "
                             "Choose Plan file → Save upgraded working copy.")

    def create_working_copy(self, path: str, *, extended: bool = True) -> "BurialStore":
        """Upgrade only on a new path. An editor already open keeps its own original."""
        def upgrade(conn):
            meta = dict(conn.execute("SELECT key, value FROM bp_meta"))
            self._check_version(meta)
            version = int(meta.get("schema_version") or 0)
            if version not in (schema.SHARED_SCHEMA_VERSION, 14):
                raise ValueError("Choose a schema 13 or 14 plan file for the working copy.")
            fields = {r[1] for r in conn.execute('PRAGMA table_info("bp_section")')}
            if "user_notes_json" not in fields:
                if version == 14:
                    raise ValueError("The schema 14 section notes field is missing. Compare earlier copies first.")
                conn.execute('ALTER TABLE "bp_section" ADD COLUMN "user_notes_json" TEXT')
            conn.execute("DELETE FROM bp_meta WHERE key = ?", (schema_guard.MIN_COMPATIBLE_KEY,))
            conn.execute("UPDATE bp_meta SET value = '14' WHERE key = 'schema_version'")

        def require_unused_name():
            for suffix in ("", "-wal", "-shm", "-journal"):
                if os.path.lexists(path + suffix):
                    raise FileExistsError(f"{path + suffix} already exists. Choose a new filename.")

        path = os.fspath(path)
        require_unused_name()
        # Only expose the final name after commit and integrity checking.
        # No old process can open an intermediate schema-13 copy. Both
        # publication operations fail if another user wins the same name.
        with tempfile.TemporaryDirectory(prefix=".burial-copy-", dir=os.path.dirname(os.path.abspath(path))) as folder:
            staged = os.path.join(folder, "working.gpkg")
            if extended:
                checked_snapshot(self.gpkg_path, staged, prepare_copy=upgrade)
            else:
                # Historical migrations use both OGR and SQLite, so run them
                # in an isolated file, release WAL, and check the final result.
                legacy = os.path.join(folder, "legacy.gpkg")
                checked_snapshot(self.gpkg_path, legacy)
                working = BurialStore(legacy, self.transform_context)
                try:
                    if working.file_version() > schema.SHARED_SCHEMA_VERSION:
                        raise ValueError("This file requires a newer format and cannot be downgraded to schema 13.")
                    # The untouched original and the checked source snapshot
                    # already cover rollback; disposable intermediate backups
                    # would multiply disk use on older, multi-step migrations.
                    working._migrate_shared_format(backup_steps=False)
                finally:
                    working.close()
                checked_snapshot(legacy, staged)
            require_unused_name()
            if os.name == "nt":
                os.rename(staged, path)
            else:
                os.link(staged, path)
        return BurialStore(path, self.transform_context)

    # -- generic table access ------------------------------------------------
    def _table_exists(self, table: str) -> bool:
        if not os.path.exists(self.gpkg_path):
            return False
        conn = self._sql()
        try:
            if conn is not None:
                return gpkg_sql.table_exists(conn, table)
            if self._sql_mode is None:
                # Not a registry yet: answer read-only (see exists()).
                return gpkg_sql.has_table(self.gpkg_path, table)
        except sqlite3.Error as exc:
            if gpkg_sql.is_transient(exc) or gpkg_sql.is_corruption(exc):
                raise
        return open_gpkg_layer(self.gpkg_path, table) is not None

    def read_table(self, table: str) -> List[Dict]:
        conn = self._sql()
        if conn is not None:
            return gpkg_sql.read_rows(conn, table)
        layer = open_gpkg_layer(self.gpkg_path, table)
        if layer is None:
            return []
        names = [f.name() for f in layer.fields() if f.name().lower() != "fid"]
        return [_normalise_row({name: feat[name] for name in names})
                for feat in layer.getFeatures()]

    def read_plan_table(self, table: str, plan_id: str) -> List[Dict]:
        """One plan's rows only — pushed into SQL so cost scales with the
        plan, not with everything in the GeoPackage."""
        conn = self._sql()
        if conn is not None:
            return gpkg_sql.read_rows(conn, table, "plan_id = ?", (plan_id,))
        return [r for r in self.read_table(table)
                if r.get("plan_id") == plan_id]

    def write_table(self, table: str, rows: Sequence[Dict]) -> None:
        self._write_table_rows(table, schema.REGISTRY_TABLES[table], list(rows))

    def _write_table_rows(self, table: str, specs, rows: List[Dict]) -> None:
        meta = self._file_meta()
        self._check_extended_rows(table, rows)
        if table == schema.TABLE_SECTION and int(meta.get("schema_version") or 0) <= schema.SHARED_SCHEMA_VERSION:
            specs = [s for s in specs if s[0] != "user_notes_json"]
        write_layer_to_gpkg(self.gpkg_path, table, fields_from_specs(specs),
                            WKB_NO_GEOMETRY, rows, self.transform_context)

    @_checked_write
    def _replace_plan_rows(self, table: str, plan_id: str,
                           rows: Sequence[Dict]) -> None:
        """Replace one plan's rows: targeted SQL, or whole-table legacy."""
        self._check_extended_rows(table, rows)
        conn = self._sql()
        if conn is not None:
            gpkg_sql.replace_where(conn, table, "plan_id = ?", (plan_id,),
                                   list(rows))
            return
        others = [r for r in self.read_table(table)
                  if r.get("plan_id") != plan_id]
        self.write_table(table, others + list(rows))

    @_checked_write
    def upsert_rows(self, table: str, rows: Sequence[Dict]) -> None:
        self._check_extended_rows(table, rows)
        key = schema.TABLE_KEYS[table]
        conn = self._sql()
        if conn is not None:
            gpkg_sql.upsert_rows(conn, table, key, list(rows))
            return
        existing = self.read_table(table)
        incoming = {str(r[key]): r for r in rows}
        merged = [r for r in existing if str(r.get(key)) not in incoming]
        merged.extend(rows)
        self.write_table(table, merged)

    @_checked_write
    def delete_rows(self, table: str, keys: Sequence[str]) -> None:
        key_field = schema.TABLE_KEYS[table]
        conn = self._sql()
        if conn is not None:
            gpkg_sql.delete_keys(conn, table, key_field, list(keys))
            return
        drop = {str(k) for k in keys}
        remaining = [r for r in self.read_table(table)
                     if str(r.get(key_field)) not in drop]
        self.write_table(table, remaining)

    @_checked_write
    def append_rows(self, table: str, rows: Sequence[Dict]) -> None:
        """Append new rows to a registry table without rewriting it.

        The change log is append-only and can grow large, so a whole-table
        rewrite per entry is the wrong cost profile. Uses direct SQL (or the
        provider's addFeatures in legacy mode); falls back to the standard
        whole-table upsert when the layer cannot be opened or the provider
        rejects the append.
        """
        prepared = [dict(r) for r in rows]
        self._check_extended_rows(table, prepared)
        conn = self._sql()
        if conn is not None:
            gpkg_sql.insert_rows(conn, table, prepared)
            return
        layer = open_gpkg_layer(self.gpkg_path, table)
        if layer is not None and layer.isValid():
            try:
                from qgis.core import QgsFeature

                fields = layer.fields()
                feats = []
                for row in prepared:
                    feat = QgsFeature(fields)
                    for idx in range(fields.count()):
                        name = fields.at(idx).name()
                        if name.lower() == "fid":
                            continue
                        value = row.get(name)
                        if value is not None:
                            feat.setAttribute(idx, value)
                    feats.append(feat)
                result = layer.dataProvider().addFeatures(feats)
                ok = result[0] if isinstance(result, tuple) else bool(result)
                if ok:
                    return
            except Exception:
                log_exception(f"Burial Planner: appending to {table} failed; "
                              "rewriting the table instead")
        self.upsert_rows(table, prepared)

    # -- meta ----------------------------------------------------------------
    def read_meta(self) -> Dict[str, str]:
        return {r["key"]: r["value"]
                for r in self.read_table(schema.TABLE_META) if r.get("key")}

    @_checked_write
    def write_meta(self, key: str, value: str) -> None:
        row = {"key": key, "value": value}
        conn = self._sql()
        if conn is not None:
            # Targeted and transactional: a failed whole-table rewrite of
            # bp_meta would lose the marker that makes this a plan registry.
            gpkg_sql.upsert_rows(conn, schema.TABLE_META, "key", [row])
            return
        rows = [r for r in self.read_table(schema.TABLE_META) if r.get("key") != key]
        rows.append(row)
        self._write_table_rows(schema.TABLE_META, schema.META_FIELDS, rows)

    def _get_by_key(self, table: str, key_column: str,
                    value: str) -> Optional[Dict]:
        conn = self._sql()
        if conn is not None:
            rows = gpkg_sql.read_rows(conn, table,
                                      gpkg_sql.quote_ident(key_column) + " = ?",
                                      (value,))
            return rows[0] if rows else None
        return next((r for r in self.read_table(table)
                     if r.get(key_column) == value), None)

    # -- plans ---------------------------------------------------------------
    def list_plans(self) -> List[Dict]:
        return sorted(self.read_table(schema.TABLE_PLAN),
                      key=lambda r: (r.get("name") or ""))

    def get_plan(self, plan_id: str) -> Optional[Dict]:
        return self._get_by_key(schema.TABLE_PLAN, "plan_id", plan_id)

    def save_plan(self, row: Dict) -> str:
        row = dict(row)
        row.setdefault("plan_id", schema.new_id())
        row.setdefault("created_utc", schema.utc_now_iso())
        row.setdefault("status", schema.PLAN_STATUS_DRAFT)
        row.setdefault("rev_label", "Rev 1")
        row.setdefault("rpl_revision", "")
        row.setdefault("direction", 1)
        row["modified_utc"] = schema.utc_now_iso()
        self.upsert_rows(schema.TABLE_PLAN, [row])
        return row["plan_id"]

    def delete_plan(self, plan_id: str) -> None:
        """Remove the plan and its rows in every plan-keyed table
        (``schema.PLAN_CHILD_TABLES``). Spatial layers stay in the gpkg
        (they may be loaded in the project); callers remove them from the
        layer tree and may overwrite them later."""
        conn = self._sql()
        if conn is not None:
            # One atomic transaction: the plan can never be half-deleted.
            with self.transaction():
                for table in schema.PLAN_CHILD_TABLES:
                    gpkg_sql.delete_where(conn, table, "plan_id = ?",
                                          (plan_id,))
                gpkg_sql.delete_keys(conn, schema.TABLE_PLAN, "plan_id",
                                     [plan_id])
        else:
            # No transaction in legacy mode: children first, header last,
            # so an interrupted delete leaves the plan listed and a second
            # Delete finishes the job (never orphaned, invisible rows).
            for table in schema.PLAN_CHILD_TABLES:
                rows = self.read_table(table)
                remaining = [r for r in rows if r.get("plan_id") != plan_id]
                if len(remaining) != len(rows):
                    self.write_table(table, remaining)
            self.delete_rows(schema.TABLE_PLAN, [plan_id])
        self._change_seq.pop(plan_id, None)

    def duplicate_plan(self, plan_id: str, new_name: str) -> str:
        """Deep copy of the plan's "copy" tables (``schema.PLAN_CHILD_TABLES``:
        inputs, rules, events, sections, risk checks, hazards, ground model,
        BAS rows, sampled profile) with new ids; the copy records its lineage
        via ``supersedes_id``. Generations, the change log and derived run
        state start fresh (they describe the original, not the copy).
        Commits atomically in SQL mode — a mid-copy failure can never leave
        a half-duplicated plan behind; in legacy mode the plan header is
        written last, so an interrupted copy never appears in the plan list."""
        plan = self.get_plan(plan_id)
        if plan is None:
            raise ValueError("Plan not found.")
        with self.transaction():
            return self._duplicate_plan_rows(plan_id, plan, new_name)

    def _duplicate_plan_rows(self, plan_id: str, plan: Dict,
                             new_name: str) -> str:
        new_plan_id = schema.new_id()
        # key column -> {old id: new id}, filled in PLAN_CHILD_TABLES order
        # so later tables can re-point their references to earlier ones.
        id_maps: Dict[str, Dict[str, str]] = {}
        for table, mode in schema.PLAN_CHILD_TABLES.items():
            if mode != schema.PLAN_TABLE_COPY:
                continue
            key = schema.TABLE_KEYS[table]
            ids = id_maps.setdefault(key, {})
            new_rows = []
            for row in self.read_plan_table(table, plan_id):
                new_row = dict(row)
                new_row[key] = schema.new_id()
                ids[str(row.get(key))] = new_row[key]
                new_row["plan_id"] = new_plan_id
                _repoint_copied_row(table, new_row, id_maps)
                new_rows.append(new_row)
            if new_rows:
                self.upsert_rows(table, new_rows)

        now = schema.utc_now_iso()
        copy = dict(plan)
        copy.update({
            "plan_id": new_plan_id,
            "name": new_name,
            "status": schema.PLAN_STATUS_DRAFT,
            "supersedes_id": plan_id,
            "created_utc": now,
            "modified_utc": now,
        })
        self.upsert_rows(schema.TABLE_PLAN, [copy])
        return new_plan_id

    # -- inputs --------------------------------------------------------------
    def list_inputs(self, plan_id: str) -> List[Dict]:
        rows = self.read_plan_table(schema.TABLE_INPUT, plan_id)
        rows.sort(key=lambda r: (r.get("role") or "", r.get("layer_name") or ""))
        return rows

    def get_input(self, input_id: str) -> Optional[Dict]:
        return self._get_by_key(schema.TABLE_INPUT, "input_id", input_id)

    def save_input(self, row: Dict) -> str:
        row = dict(row)
        row.setdefault("input_id", schema.new_id())
        self.upsert_rows(schema.TABLE_INPUT, [row])
        return row["input_id"]

    def delete_input(self, input_id: str) -> None:
        self.delete_rows(schema.TABLE_INPUT, [input_id])

    # -- rules ---------------------------------------------------------------
    def list_rules(self, plan_id: str) -> List[Dict]:
        rules = self.read_plan_table(schema.TABLE_RULE, plan_id)
        rules.sort(key=lambda r: int(r.get("seq") or 0))
        return rules

    def save_rules(self, plan_id: str, rules: Sequence[Dict]) -> None:
        """Replace the plan's rule stack (seq-normalised, list order wins)."""
        normalised = []
        for seq, rule in enumerate(rules):
            rule = dict(rule)
            rule["plan_id"] = plan_id
            rule["seq"] = seq
            rule.setdefault("rule_id", schema.new_id())
            normalised.append(rule)
        self._replace_plan_rows(schema.TABLE_RULE, plan_id, normalised)

    # -- risk checks / hazards ----------------------------------------------
    def list_risk_checks(self, plan_id: str) -> List[Dict]:
        rows = self.read_plan_table(schema.TABLE_RISK_CHECK, plan_id)
        rows.sort(key=lambda r: int(r.get("seq") or 0))
        return rows

    def save_risk_checks(self, plan_id: str, checks: Sequence[Dict]) -> None:
        """Replace the plan's risk checks (seq-normalised, list order wins)."""
        normalised = []
        for seq, check in enumerate(checks):
            check = dict(check)
            check["plan_id"] = plan_id
            check["seq"] = seq
            check.setdefault("check_id", schema.new_id())
            normalised.append(check)
        self._replace_plan_rows(schema.TABLE_RISK_CHECK, plan_id, normalised)

    def list_hazards(self, plan_id: str) -> List[Dict]:
        rows = self.read_plan_table(schema.TABLE_HAZARD, plan_id)
        rows.sort(key=lambda r: (float(r.get("kp") or 0.0),
                                 str(r.get("hazard_id") or "")))
        return rows

    def save_hazards(self, plan_id: str, rows: Sequence[Dict]) -> None:
        """Replace all hazards for one plan."""
        normalised = []
        for row in rows:
            row = dict(row)
            row["plan_id"] = plan_id
            row.setdefault("hazard_id", schema.new_id())
            normalised.append(row)
        self._replace_plan_rows(schema.TABLE_HAZARD, plan_id, normalised)

    # -- burial tools (project-scoped) ---------------------------------------
    def list_tools(self) -> List[Dict]:
        """All registered burial tools. Project-scoped: shared by every plan,
        never deleted or duplicated with a plan (the Planner vessels model)."""
        return sorted(self.read_table(schema.TABLE_TOOL),
                      key=lambda r: (r.get("name") or "").lower())

    def get_tool(self, tool_id: str) -> Optional[Dict]:
        return self._get_by_key(schema.TABLE_TOOL, "tool_id", tool_id)

    def save_tool(self, row: Dict) -> str:
        return self.save_tools([row])[0]

    def save_tools(self, rows: Sequence[Dict]) -> List[str]:
        """Create/update several tools in one whole-table write."""
        prepared: List[Dict] = []
        now = schema.utc_now_iso()
        for row in rows:
            row = dict(row)
            row.setdefault("tool_id", schema.new_id())
            row.setdefault("created_utc", now)
            row["modified_utc"] = now
            prepared.append(row)
        if prepared:
            self.upsert_rows(schema.TABLE_TOOL, prepared)
        return [row["tool_id"] for row in prepared]

    def delete_tool(self, tool_id: str) -> None:
        self.delete_rows(schema.TABLE_TOOL, [tool_id])

    # -- installation paths -------------------------------------------------
    def get_path_result(self, plan_id: str) -> Optional[Dict]:
        rows = self.read_plan_table(schema.TABLE_PATH_RESULT, plan_id)
        rows.sort(key=lambda row: str(row.get("generated_utc") or ""))
        return rows[-1] if rows else None

    def save_path_result(self, row: Dict) -> str:
        """Replace the plan's current derived Installation Paths result."""
        row = dict(row)
        row.setdefault("path_id", schema.new_id())
        row.setdefault("generated_utc", schema.utc_now_iso())
        self._replace_plan_rows(schema.TABLE_PATH_RESULT,
                                str(row.get("plan_id") or ""), [row])
        return str(row["path_id"])

    def delete_path_result(self, plan_id: str) -> None:
        self._replace_plan_rows(schema.TABLE_PATH_RESULT, str(plan_id), [])

    # -- layback profiles (project-scoped) ----------------------------------
    def list_layback_profiles(self) -> List[Dict]:
        return sorted(self.read_table(schema.TABLE_LAYBACK_PROFILE),
                      key=lambda row: str(row.get("name") or "").casefold())

    def get_layback_profile(self, layback_id: str) -> Optional[Dict]:
        return self._get_by_key(schema.TABLE_LAYBACK_PROFILE,
                                "layback_id", layback_id)

    def save_layback_profile(self, row: Dict) -> str:
        row = dict(row)
        now = schema.utc_now_iso()
        row.setdefault("layback_id", schema.new_id())
        if not row.get("created_utc"):
            row["created_utc"] = now
        row["modified_utc"] = now
        self.upsert_rows(schema.TABLE_LAYBACK_PROFILE, [row])
        return str(row["layback_id"])

    def delete_layback_profile(self, layback_id: str) -> None:
        self.delete_rows(schema.TABLE_LAYBACK_PROFILE, [layback_id])

    # -- vessels (project-scoped) --------------------------------------------
    def list_vessels(self) -> List[Dict]:
        return sorted(self.read_table(schema.TABLE_VESSEL),
                      key=lambda row: str(row.get("name") or "").casefold())

    def get_vessel(self, vessel_id: str) -> Optional[Dict]:
        return self._get_by_key(schema.TABLE_VESSEL, "vessel_id", vessel_id)

    def save_vessel(self, row: Dict) -> str:
        row = dict(row)
        now = schema.utc_now_iso()
        row.setdefault("vessel_id", schema.new_id())
        if not row.get("created_utc"):
            row["created_utc"] = now
        row["modified_utc"] = now
        self.upsert_rows(schema.TABLE_VESSEL, [row])
        return str(row["vessel_id"])

    def delete_vessel(self, vessel_id: str) -> None:
        self.delete_rows(schema.TABLE_VESSEL, [vessel_id])

    # -- generations ---------------------------------------------------------
    def list_generations(self, plan_id: str) -> List[Dict]:
        rows = self.read_plan_table(schema.TABLE_GENERATION, plan_id)
        rows.sort(key=lambda r: (r.get("run_utc") or ""))
        return rows

    def active_generation(self, plan_id: str) -> Optional[Dict]:
        rows = [r for r in self.list_generations(plan_id) if int(r.get("active") or 0)]
        return rows[-1] if rows else None

    def save_generation(self, row: Dict) -> str:
        row = dict(row)
        row.setdefault("generation_id", schema.new_id())
        row.setdefault("run_utc", schema.utc_now_iso())
        if int(row.get("active") or 0):
            others = []
            for other in self.list_generations(row.get("plan_id") or ""):
                if other.get("generation_id") != row["generation_id"] \
                        and int(other.get("active") or 0):
                    other = dict(other)
                    other["active"] = 0
                    others.append(other)
            if others:
                self.upsert_rows(schema.TABLE_GENERATION, others)
        self.upsert_rows(schema.TABLE_GENERATION, [row])
        return row["generation_id"]

    # -- events --------------------------------------------------------------
    def list_events(self, plan_id: str) -> List[Dict]:
        rows = self.read_plan_table(schema.TABLE_EVENT, plan_id)
        rows.sort(key=lambda r: int(r.get("seq") or 0))
        return rows

    def save_events(self, plan_id: str, rows: Sequence[Dict]) -> None:
        """Replace all events for one plan."""
        normalised = []
        for row in rows:
            row = dict(row)
            row["plan_id"] = plan_id
            row.setdefault("event_id", schema.new_id())
            normalised.append(row)
        self._replace_plan_rows(schema.TABLE_EVENT, plan_id, normalised)

    # -- sections ------------------------------------------------------------
    def list_sections(self, plan_id: str) -> List[Dict]:
        rows = self.read_plan_table(schema.TABLE_SECTION, plan_id)
        rows.sort(key=lambda r: float(r.get("start_kp") or 0.0))
        return rows

    def save_sections(self, plan_id: str, rows: Sequence[Dict]) -> None:
        """Replace all sections for one plan (sections are derived data)."""
        normalised = []
        for row in rows:
            row = dict(row)
            row["plan_id"] = plan_id
            row.setdefault("section_id", schema.new_id())
            normalised.append(row)
        self._replace_plan_rows(schema.TABLE_SECTION, plan_id, normalised)

    # -- ground model --------------------------------------------------------
    def list_ground_datasets(self) -> List[Dict]:
        """Numeric datasets (project-scoped), ``config`` decoded."""
        datasets = []
        for row in self.read_table(schema.TABLE_GROUND_DATASET):
            try:
                row["config"] = json.loads(row.pop("config_json") or "{}")
            except ValueError:
                row["config"] = {}
            datasets.append(row)
        datasets.sort(key=lambda r: (int(r.get("seq") or 0), str(r.get("name") or "").casefold()))
        return datasets

    def save_ground_dataset(self, dataset: Dict, profiles=None) -> str:
        """Insert or update one dataset; ``profiles`` (when given) replace its
        measurements. Call inside a transaction so both land together."""
        row = {key: dataset.get(key) for key in ("dataset_id", "name", "variable", "units", "seq")}
        row["dataset_id"] = row["dataset_id"] or schema.new_id()
        row["seq"] = int(row.get("seq") or 0)
        row["config_json"] = json.dumps(dataset.get("config") or {}, allow_nan=False)
        row["updated_utc"] = schema.utc_now_iso()
        self.upsert_rows(schema.TABLE_GROUND_DATASET, [row])
        if profiles is not None:
            self.replace_numeric_profiles(row["dataset_id"], profiles)
        return row["dataset_id"]

    def delete_ground_dataset(self, dataset_id: str) -> None:
        """Remove a dataset and its measurements (call inside a transaction)."""
        self.replace_numeric_profiles(dataset_id, [])
        self.delete_rows(schema.TABLE_GROUND_DATASET, [dataset_id])

    def list_numeric_profiles(self, dataset_id: Optional[str] = None) -> List[Dict]:
        profiles = []
        for row in self.read_table(schema.TABLE_GROUND_PROFILE):
            if dataset_id is not None and str(row.get("dataset_id") or "") != dataset_id:
                continue
            row["samples"] = json.loads(row.pop("samples_json") or "[]")
            row["provenance"] = json.loads(row.pop("provenance_json") or "{}")
            profiles.append(row)
        return profiles

    @_checked_write
    def replace_numeric_profiles(self, dataset_id: str, profiles) -> None:
        """Replace every measurement of one dataset (atomic in SQL mode)."""
        rows = []
        for profile in profiles:
            row = {key: profile[key] for key in ("profile_id", "source_id", "variable", "units")}
            row["dataset_id"] = dataset_id
            row["samples_json"] = json.dumps(profile["samples"], allow_nan=False)
            row["provenance_json"] = json.dumps(profile.get("provenance", {}), allow_nan=False)
            rows.append(row)
        conn = self._sql()
        if conn is not None:
            gpkg_sql.replace_where(conn, schema.TABLE_GROUND_PROFILE, "dataset_id = ?",
                                   (dataset_id,), rows)
            return
        kept = [r for r in self.read_table(schema.TABLE_GROUND_PROFILE)
                if str(r.get("dataset_id") or "") != dataset_id]
        self.write_table(schema.TABLE_GROUND_PROFILE, kept + rows)

    # -- cone penetration tests (project-scoped) -------------------------------
    def list_cpt_campaigns(self) -> List[Dict]:
        """CPT imports, ``config`` decoded, in import order."""
        campaigns = []
        for row in self.read_table(schema.TABLE_CPT_CAMPAIGN):
            row["config"] = _json(row.pop("config_json", None), {})
            campaigns.append(row)
        campaigns.sort(key=lambda r: (int(r.get("seq") or 0), str(r.get("imported_utc") or "")))
        return campaigns

    def list_cpts(self, campaign_id: Optional[str] = None) -> List[Dict]:
        """CPT header rows (no readings), ``layers``/``meta`` decoded."""
        conn = self._sql()
        if conn is not None and campaign_id is not None:
            rows = gpkg_sql.read_rows(conn, schema.TABLE_CPT, "campaign_id = ?", (campaign_id,))
        else:
            rows = [r for r in self.read_table(schema.TABLE_CPT)
                    if campaign_id is None or r.get("campaign_id") == campaign_id]
        for row in rows:
            row["layers"] = _json(row.pop("layers_json", None), [])
            row["meta"] = _json(row.pop("meta_json", None), {})
        rows.sort(key=lambda r: (str(r.get("campaign_id") or ""), int(r.get("seq") or 0)))
        return rows

    def cpt_readings(self, cpt_ids: Optional[Sequence[str]] = None) -> Dict[str, Dict]:
        """``{cpt_id: readings}`` (depth, channels, units, headings)."""
        wanted = None if cpt_ids is None else {str(i) for i in cpt_ids}
        conn = self._sql()
        if conn is not None and wanted is not None:
            ids = sorted(wanted)
            rows = []
            for start in range(0, len(ids), 500):
                chunk = ids[start:start + 500]
                rows += gpkg_sql.read_rows(conn, schema.TABLE_CPT_DATA,
                                           "cpt_id IN (" + ",".join("?" * len(chunk)) + ")", chunk)
        else:
            rows = self.read_table(schema.TABLE_CPT_DATA)
        out = {}
        for row in rows:
            cpt_id = str(row.get("cpt_id") or "")
            if wanted is not None and cpt_id not in wanted:
                continue
            out[cpt_id] = _json(row.get("readings_json"), {})
        return out

    def update_cpt_campaign_config(self, campaign_id: str, config: Dict) -> None:
        """Repair source metadata without replacing saved CPTs or import timestamps."""
        row = next((row for row in self.read_table(schema.TABLE_CPT_CAMPAIGN)
                    if row.get("campaign_id") == campaign_id), None)
        if row is None:
            raise ValueError("The CPT import no longer exists.")
        row["config_json"] = json.dumps(config, allow_nan=False)
        self.upsert_rows(schema.TABLE_CPT_CAMPAIGN, [row])

    @_checked_write
    def save_cpt_campaign(self, campaign: Dict, cpts: Sequence[Dict],
                          readings: Dict[str, Dict]) -> str:
        """Insert or replace one CPT import and all of its CPTs (call inside
        a transaction so the campaign and its readings land together)."""
        row = {key: campaign.get(key) for key, _type in schema.CPT_CAMPAIGN_FIELDS
               if key != "config_json"}
        row["campaign_id"] = row.get("campaign_id") or schema.new_id()
        row["seq"] = int(row.get("seq") or 0)
        row["imported_utc"] = row.get("imported_utc") or schema.utc_now_iso()
        row["config_json"] = json.dumps(campaign.get("config") or {}, allow_nan=False)
        campaign_id = row["campaign_id"]
        header_rows, data_rows = [], []
        for seq, cpt in enumerate(cpts):
            header = {key: cpt.get(key) for key, _type in schema.CPT_FIELDS
                      if key not in ("layers_json", "meta_json")}
            header.update(campaign_id=campaign_id, seq=seq,
                          layers_json=json.dumps(cpt.get("layers") or [], allow_nan=False),
                          meta_json=json.dumps(cpt.get("meta") or {}, allow_nan=False))
            header_rows.append(header)
            data_rows.append({"cpt_id": header["cpt_id"], "campaign_id": campaign_id,
                              "readings_json": json.dumps(readings.get(header["cpt_id"]) or {},
                                                          allow_nan=False, separators=(",", ":"))})
        self.upsert_rows(schema.TABLE_CPT_CAMPAIGN, [row])
        conn = self._sql()
        for table, rows in ((schema.TABLE_CPT, header_rows), (schema.TABLE_CPT_DATA, data_rows)):
            if conn is not None:
                gpkg_sql.replace_where(conn, table, "campaign_id = ?", (campaign_id,), rows)
            else:
                kept = [r for r in self.read_table(table) if r.get("campaign_id") != campaign_id]
                self.write_table(table, kept + rows)
        return campaign_id

    @_checked_write
    def delete_cpt_campaign(self, campaign_id: str) -> None:
        """Remove a CPT import and its CPTs (call inside a transaction)."""
        conn = self._sql()
        for table in (schema.TABLE_CPT_DATA, schema.TABLE_CPT):
            if conn is not None:
                gpkg_sql.delete_where(conn, table, "campaign_id = ?", (campaign_id,))
            else:
                self.write_table(table, [r for r in self.read_table(table)
                                         if r.get("campaign_id") != campaign_id])
        self.delete_rows(schema.TABLE_CPT_CAMPAIGN, [campaign_id])

    def cpt_settings(self) -> Dict:
        """The project's CPT processing settings (raw; see geotech.cpt.settings)."""
        value = _json(self.read_meta().get("cpt_settings"), {})
        return value if isinstance(value, dict) else {}

    def save_cpt_settings(self, values: Dict) -> None:
        self.write_meta("cpt_settings", json.dumps(values or {}, allow_nan=False))

    def list_ground_units(self, plan_id: str) -> List[Dict]:
        rows = self.read_plan_table(schema.TABLE_GROUND_UNIT, plan_id)
        rows.sort(key=lambda r: (int(r.get("seq") or 0),
                                 float(r.get("start_kp") or 0.0)))
        return rows

    def save_ground_units(self, plan_id: str, rows: Sequence[Dict]) -> None:
        """Replace all ground-model units for one plan."""
        normalised = []
        for row in rows:
            row = dict(row)
            row["plan_id"] = plan_id
            row.setdefault("unit_id", schema.new_id())
            normalised.append(row)
        self._replace_plan_rows(schema.TABLE_GROUND_UNIT, plan_id, normalised)

    def list_ground_classes(self) -> List[Dict]:
        rows = self.read_table(schema.TABLE_GROUND_CLASS)
        rows.sort(key=lambda r: (int(r.get("seq") or 0),
                                 str(r.get("code") or "").casefold()))
        return rows

    @_checked_write
    def save_ground_classes(self, rows: Sequence[Dict]) -> None:
        """Replace the project-scoped soil-class vocabulary."""
        normalised = []
        for i, row in enumerate(rows):
            row = dict(row)
            row.setdefault("class_id", schema.new_id())
            row["seq"] = i
            normalised.append(row)
        conn = self._sql()
        if conn is not None:
            gpkg_sql.replace_where(conn, schema.TABLE_GROUND_CLASS, "1 = 1",
                                   (), normalised)
            return
        self.write_table(schema.TABLE_GROUND_CLASS, normalised)

    # -- BAS register --------------------------------------------------------
    def list_bas_rows(self, plan_id: str) -> List[Dict]:
        rows = self.read_plan_table(schema.TABLE_BAS_ROW, plan_id)
        rows.sort(key=lambda r: (int(r.get("seq") or 0),
                                 float(r.get("start_kp") or 0.0)))
        return rows

    def save_bas_rows(self, plan_id: str, rows: Sequence[Dict]) -> None:
        """Replace all BAS rows for one plan (store-form rows)."""
        normalised = []
        for row in rows:
            row = dict(row)
            row["plan_id"] = plan_id
            row.setdefault("row_id", schema.new_id())
            normalised.append(row)
        self._replace_plan_rows(schema.TABLE_BAS_ROW, plan_id, normalised)

    # -- sampled profile -----------------------------------------------------
    def get_plan_profile(self, plan_id: str) -> Optional[Dict]:
        # Filtered read: profiles can be tens of MB each, so the other
        # plans' rows must never be materialised here.
        rows = self.read_plan_table(schema.TABLE_PROFILE, plan_id)
        rows.sort(key=lambda r: (r.get("created_utc") or ""))
        return rows[-1] if rows else None

    def save_plan_profile(self, row: Dict) -> str:
        """Replace the plan's sampled profile (one per plan, derived data)."""
        row = dict(row)
        row.setdefault("profile_id", schema.new_id())
        self._replace_plan_rows(schema.TABLE_PROFILE,
                                str(row.get("plan_id") or ""), [row])
        return row["profile_id"]

    # -- change log ----------------------------------------------------------
    # -- latest analysis results (derived; one row per plan) ------------------
    def get_analysis(self, plan_id: str) -> Optional[Dict]:
        rows = self.read_plan_table(schema.TABLE_ANALYSIS, plan_id)
        return rows[-1] if rows else None

    def save_analysis(self, row: Dict) -> str:
        row = dict(row)
        row.setdefault("analysis_id", schema.new_id())
        row["modified_utc"] = schema.utc_now_iso()
        self._replace_plan_rows(schema.TABLE_ANALYSIS,
                                str(row.get("plan_id") or ""), [row])
        return row["analysis_id"]

    def list_change_log(self, plan_id: str, headings_only: bool = False) -> List[Dict]:
        if headings_only:
            conn = self._sql()
            if conn is not None:
                rows = conn.execute("SELECT change_id, seq, utc, user, action, target_id, reason "
                                    "FROM bp_change_log WHERE plan_id = ? ORDER BY seq", (plan_id,))
                return [dict(row) for row in rows]
        rows = self.read_plan_table(schema.TABLE_CHANGE_LOG, plan_id)
        rows.sort(key=lambda r: int(r.get("seq") or 0))
        return rows

    def get_change(self, change_id: str) -> Optional[Dict]:
        return self._get_by_key(schema.TABLE_CHANGE_LOG, "change_id", change_id)

    def append_change(self, plan_id: str, action: str, target_id: str = "",
                      before: Optional[Dict] = None, after: Optional[Dict] = None,
                      reason: str = "") -> Dict:
        # Store only the rows that actually changed; rollback inversion is
        # per-row keyed, so full-table snapshots would only add bulk.
        before, after = change_log.delta_tables(before, after)
        conn = self._sql()
        if conn is not None:
            # Read MAX(seq) and insert in one transaction (BEGIN IMMEDIATE
            # serialises writers; nesting joins an enclosing transaction),
            # so two QGIS sessions can never hand out the same seq — a
            # duplicate would make rollback ordering ambiguous.
            with self.transaction():
                row = conn.execute(
                    "SELECT COALESCE(MAX(seq), -1) + 1 FROM "
                    + gpkg_sql.quote_ident(schema.TABLE_CHANGE_LOG)
                    + " WHERE plan_id = ?", (plan_id,)).fetchone()
                seq = int(row[0])
                entry = change_log.make_entry(
                    plan_id, seq, action, target_id, before, after, reason)
                self.append_rows(schema.TABLE_CHANGE_LOG, [entry])
        else:
            seq = self._change_seq.get(plan_id)
            if seq is None:
                seq = change_log.next_seq(self.list_change_log(plan_id))
            entry = change_log.make_entry(
                plan_id, seq, action, target_id, before, after, reason)
            self.append_rows(schema.TABLE_CHANGE_LOG, [entry])
        self._change_seq[plan_id] = seq + 1
        return entry

    def rollback_to(self, plan_id: str, change_id: str) -> Dict:
        """Restore state to just before ``change_id``; append the rollback.

        Returns the appended rollback entry. History is never deleted.
        """
        with self.transaction():
            entries = self.list_change_log(plan_id)
            ops, undone = change_log.rollback_operations(entries, change_id)
            for table, op, payload in ops:
                if op == "delete":
                    self.delete_rows(table, list(payload))
                elif op == "upsert":
                    self.upsert_rows(table, list(payload))
            return self.append_change(
                plan_id, change_log.ACTION_ROLLBACK, target_id=change_id,
                after={"undone_change_ids": [e.get("change_id") for e in undone]})

    # -- spatial layers ------------------------------------------------------
    def write_spatial_layer(self, layer_name: str, field_specs, wkb_type,
                            rows: List[Dict]) -> int:
        """Create/overwrite a spatial layer (EPSG:4326) from row dicts with
        WKT geometry under ``cable_lay_parsers.WKT_KEY``."""
        self._file_meta()
        fields = fields_from_specs(field_specs)
        return write_layer_to_gpkg(self.gpkg_path, layer_name, fields, wkb_type,
                                   rows, self.transform_context)

    def open_layer(self, layer_name: str) -> Optional[QgsVectorLayer]:
        return open_gpkg_layer(self.gpkg_path, layer_name)


class StoreUnavailableError(RuntimeError):
    """A write reached the stand-in used while no plan file is open."""


class DetachedStore(BurialStore):
    """Stand-in while no plan file is open: the project was closed or is
    being switched, or the saved plan file could not be opened.

    Every read is empty and every write raises, and nothing ever touches the
    disk — so a late refresh or a stray edit can neither reopen (and lock)
    the previous project's file nor write into it. ``gpkg_path`` is only
    shown to the user (the file that failed to open, or empty).
    """

    detached = True

    def _sql(self):
        return None

    def close(self) -> None:
        pass

    def exists(self) -> bool:
        return False

    def ensure_created(self) -> None:
        self._refuse()

    def migrate(self) -> None:
        self._refuse()

    def backup_before(self, label: str) -> Optional[str]:
        return None

    def _table_exists(self, table: str) -> bool:
        return False

    def read_table(self, table: str) -> List[Dict]:
        return []

    def _write_table_rows(self, table: str, specs, rows: List[Dict]) -> None:
        self._refuse()

    def append_rows(self, table: str, rows: Sequence[Dict]) -> None:
        self._refuse()

    def write_spatial_layer(self, layer_name: str, field_specs, wkb_type,
                            rows: List[Dict]) -> int:
        self._refuse()

    def open_layer(self, layer_name: str) -> Optional[QgsVectorLayer]:
        return None

    @staticmethod
    def _refuse() -> None:
        raise StoreUnavailableError(
            "No Burial Planner plan file is open for this project. Use "
            "Plan file → Open existing plans, or create a plan.")


def _migrate_v1_to_v2(store: BurialStore) -> None:
    """Add the Workbench RPL revision snapshot to existing plan rows."""
    rows = store.read_table(schema.TABLE_PLAN)
    for row in rows:
        row.setdefault("rpl_revision", "")
    store._write_table_rows(schema.TABLE_PLAN, schema.PLAN_FIELDS, rows)


def _migrate_v3_to_v4(store: BurialStore) -> None:
    """Add ``skip_handling`` to bp_section (default "" = TBC)."""
    rows = store.read_table(schema.TABLE_SECTION)
    for row in rows:
        if row.get("skip_handling") is None:
            row["skip_handling"] = ""
    store._write_table_rows(schema.TABLE_SECTION, schema.SECTION_FIELDS, rows)


def _migrate_v5_to_v6(store: BurialStore) -> None:
    """Burial Tools registry: rewrite bp_section with the tool columns.

    ``ensure_created`` (already run by ``migrate``) creates the new bp_tool
    table; this step rewrites bp_section so ``tool_id``/``tool_config_id``
    exist as real columns (default "" = plan default tool).

    It also heals bp_rule method filters: before v6, ``methods_json``
    covering every then-known method (plough + rov_jet, however spelled)
    meant "applies to all methods". Adding the trencher method must not
    silently narrow those rules, so such lists become the explicit
    all-methods marker "[]".
    """
    rows = store.read_table(schema.TABLE_SECTION)
    for row in rows:
        for col in ("tool_id", "tool_config_id"):
            if row.get(col) is None:
                row[col] = ""
    store._write_table_rows(schema.TABLE_SECTION, schema.SECTION_FIELDS, rows)

    # Normalised through the alias map so this step keeps working after
    # later vocabulary changes (v7 folded rov_jet into trencher).
    pre_v6_all = set(schema.normalise_methods(
        [schema.METHOD_PLOUGH, schema.METHOD_ROV_JET]))
    rule_rows = store.read_table(schema.TABLE_RULE)
    changed = False
    for row in rule_rows:
        try:
            methods = json.loads(row.get("methods_json") or "[]")
        except (ValueError, TypeError):
            methods = []
        if not isinstance(methods, list):
            methods = []
        if methods and pre_v6_all <= set(schema.normalise_methods(methods)):
            row["methods_json"] = "[]"
            changed = True
    if changed:
        store._write_table_rows(schema.TABLE_RULE, schema.RULE_FIELDS,
                                rule_rows)


def _migrate_v6_to_v7(store: BurialStore) -> None:
    """Fold the ROV-jet method into Trencher across stored rows.

    ``rov_jet`` plans/sections/tools become ``trencher`` (labels change from
    JET_START/JET_STOP to TRENCH_START/TRENCH_END; the stored event types
    were always the generic BURIAL_START/END, so events need no rewrite),
    and rule method filters are re-spelled in the same vocabulary.
    """
    for table, fields, column in (
            (schema.TABLE_PLAN, schema.PLAN_FIELDS, "method"),
            (schema.TABLE_SECTION, schema.SECTION_FIELDS, "method"),
            (schema.TABLE_TOOL, schema.TOOL_FIELDS, "tool_type")):
        rows = store.read_table(table)
        changed = False
        for row in rows:
            value = row.get(column) or ""
            healed = schema.normalise_method(value)
            if healed != value:
                row[column] = healed
                changed = True
        if changed:
            store._write_table_rows(table, fields, rows)

    rule_rows = store.read_table(schema.TABLE_RULE)
    changed = False
    for row in rule_rows:
        raw = row.get("methods_json") or "[]"
        try:
            methods = json.loads(raw)
        except (ValueError, TypeError):
            methods = []
        if not isinstance(methods, list):
            methods = []
        healed = json.dumps(schema.normalise_methods(methods))
        if methods and healed != json.dumps([str(m) for m in methods]):
            row["methods_json"] = healed
            changed = True
    if changed:
        store._write_table_rows(schema.TABLE_RULE, schema.RULE_FIELDS,
                                rule_rows)


def _migrate_v11_to_v12(store: BurialStore) -> None:
    """Group numeric profiles imported before datasets into one dataset per
    variable/unit, so they can be inspected and removed; their KP ranges must
    be chosen again (the earlier per-plan assignment copies are not live)."""
    rows = store.read_table(schema.TABLE_GROUND_PROFILE)
    datasets: Dict[tuple, Dict] = {}
    for row in rows:
        if row.get("dataset_id"):
            continue
        key = (str(row.get("variable") or ""), str(row.get("units") or ""))
        if key not in datasets:
            label = f"{key[0]} ({key[1] or 'unitless'})"
            datasets[key] = {"dataset_id": schema.new_id(), "name": f"{label} — earlier import",
                             "variable": key[0], "units": key[1], "seq": len(datasets),
                             "config": {"legacy": True}}
        row["dataset_id"] = datasets[key]["dataset_id"]
    store._write_table_rows(schema.TABLE_GROUND_PROFILE, schema.GROUND_PROFILE_FIELDS, rows)
    for dataset in datasets.values():
        store.save_ground_dataset(dataset)


# Maps a starting schema version to the function upgrading it one step.
# v12 -> v13 only adds the CPT tables, which ``ensure_created`` creates.
MIGRATIONS: Dict[int, object] = {1: _migrate_v1_to_v2, 3: _migrate_v3_to_v4,
                                 5: _migrate_v5_to_v6, 6: _migrate_v6_to_v7,
                                 11: _migrate_v11_to_v12}


def _repoint_copied_row(table: str, row: Dict,
                        id_maps: Dict[str, Dict[str, str]]) -> None:
    """Re-point a duplicated row's references at the copy's new ids."""
    if table in (schema.TABLE_RULE, schema.TABLE_RISK_CHECK):
        # Registered-input references inside the config payload.
        inputs = id_maps.get("input_id", {})
        try:
            config = json.loads(row.get("config_json") or "{}")
        except (ValueError, TypeError):
            config = {}
        if isinstance(config, dict) and config.get("input_id") in inputs:
            config["input_id"] = inputs[config["input_id"]]
            row["config_json"] = json.dumps(config)
    elif table == schema.TABLE_EVENT:
        row["generation_id"] = ""  # generations are not copied
    elif table == schema.TABLE_SECTION:
        events = id_maps.get("event_id", {})
        for col in ("start_event_id", "end_event_id"):
            row[col] = events.get(str(row.get(col) or ""), "")
    elif table == schema.TABLE_HAZARD:
        row["check_id"] = id_maps.get("check_id", {}).get(
            str(row.get("check_id") or ""), "")


def _json(text, default):
    """Decoded JSON text, or ``default`` when blank or unreadable."""
    if not text:
        return default
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return default


def _normalise_row(row: Dict) -> Dict:
    """Convert QVariant-ish NULLs to plain None for dict-level comparisons."""
    out = {}
    for key, value in row.items():
        if value is None:
            out[key] = None
            continue
        if type(value).__name__ == "QVariant":
            out[key] = None if not value.isValid() or value.isNull() else value.value()
        else:
            out[key] = value
    return out
