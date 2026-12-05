"""SQLite persistence for observed inventories, proposals, and review state.

The store is always created under the user's application-data directory unless
a database path is explicitly supplied by a caller (tests use temporary paths).
It never opens or writes a music directory.
"""
from __future__ import annotations

import json
import ntpath
import os
import posixpath
import sqlite3
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .errors import IncompleteInventoryError, PlaylistSyncError
from .models import FileEntry, Inventory, InventoryStatus

SCHEMA_VERSION = 10
_MIGRATION_1 = """
CREATE TABLE devices (
    id TEXT PRIMARY KEY, serial TEXT NOT NULL UNIQUE, model TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE TABLE sync_sessions (
    id TEXT PRIMARY KEY, started_at TEXT NOT NULL, ended_at TEXT,
    status TEXT NOT NULL DEFAULT 'OBSERVING'
);
CREATE TABLE inventory_snapshots (
    id TEXT PRIMARY KEY, kind TEXT NOT NULL CHECK(kind IN ('source','backup')),
    schema_version INTEGER NOT NULL, status TEXT NOT NULL, root TEXT NOT NULL,
    session_id TEXT NOT NULL REFERENCES sync_sessions(id),
    created_at TEXT NOT NULL, duration_s REAL NOT NULL, total_bytes INTEGER NOT NULL,
    file_count INTEGER NOT NULL, directory_count INTEGER NOT NULL,
    errors_json TEXT NOT NULL, warnings_json TEXT NOT NULL
);
CREATE TABLE source_inventory (
    inventory_id TEXT PRIMARY KEY REFERENCES inventory_snapshots(id) ON DELETE CASCADE,
    device_id TEXT REFERENCES devices(id), serial TEXT NOT NULL
);
CREATE TABLE backup_inventory (
    inventory_id TEXT PRIMARY KEY REFERENCES inventory_snapshots(id) ON DELETE CASCADE,
    volume_identity TEXT
);
CREATE TABLE inventory_entries (
    inventory_id TEXT NOT NULL REFERENCES inventory_snapshots(id) ON DELETE CASCADE,
    rel_path TEXT NOT NULL, is_dir INTEGER NOT NULL, size INTEGER, mtime INTEGER,
    sha256 TEXT, PRIMARY KEY(inventory_id, rel_path)
);
CREATE INDEX idx_inventory_entries_path ON inventory_entries(inventory_id, rel_path);
CREATE TABLE baseline_files (
    rel_path TEXT PRIMARY KEY, size INTEGER, mtime INTEGER, sha256 TEXT,
    verification TEXT NOT NULL, last_sync_id TEXT, updated_at TEXT NOT NULL
);
CREATE TABLE change_plans (
    id TEXT PRIMARY KEY, version INTEGER NOT NULL, source_inventory_id TEXT NOT NULL
        REFERENCES inventory_snapshots(id), backup_inventory_id TEXT NOT NULL
        REFERENCES inventory_snapshots(id), created_at TEXT NOT NULL,
    status TEXT NOT NULL, hashing_mode TEXT NOT NULL, warning_json TEXT NOT NULL,
    estimated_copy_bytes INTEGER NOT NULL, deletion_count INTEGER NOT NULL,
    circuit_breaker_tripped INTEGER NOT NULL, adoption_mode INTEGER NOT NULL
);
CREATE TABLE planned_operations (
    id TEXT PRIMARY KEY, plan_id TEXT NOT NULL REFERENCES change_plans(id) ON DELETE CASCADE,
    classification TEXT NOT NULL, action TEXT NOT NULL, source_path TEXT,
    backup_path TEXT, size INTEGER, verification TEXT NOT NULL,
    reason TEXT NOT NULL, approved INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE operation_journal (
    id TEXT PRIMARY KEY, plan_id TEXT NOT NULL REFERENCES change_plans(id),
    operation_id TEXT NOT NULL REFERENCES planned_operations(id),
    state TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL
);
CREATE TABLE sync_history (
    id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES sync_sessions(id),
    plan_id TEXT REFERENCES change_plans(id), outcome TEXT NOT NULL,
    created_at TEXT NOT NULL, details_json TEXT NOT NULL
);
CREATE TABLE configuration (
    key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL
);
"""

_MIGRATION_2 = """
CREATE TABLE adoption_reviews (
    backup_root TEXT NOT NULL, group_path TEXT NOT NULL,
    decision TEXT NOT NULL CHECK(decision IN ('released','held')),
    updated_at TEXT NOT NULL, PRIMARY KEY(backup_root, group_path)
);
CREATE TABLE hash_cache (
    kind TEXT NOT NULL CHECK(kind IN ('source','backup')),
    root TEXT NOT NULL, rel_path TEXT NOT NULL, size INTEGER NOT NULL,
    mtime INTEGER NOT NULL, sha256 TEXT NOT NULL, updated_at TEXT NOT NULL,
    PRIMARY KEY(kind, root, rel_path, size, mtime)
);
"""

_MIGRATION_3 = """
ALTER TABLE change_plans ADD COLUMN session_id TEXT REFERENCES sync_sessions(id);
"""

_MIGRATION_4 = """
ALTER TABLE planned_operations ADD COLUMN stale INTEGER NOT NULL DEFAULT 0;
ALTER TABLE planned_operations ADD COLUMN stale_reason TEXT NOT NULL DEFAULT '';
CREATE TABLE plan_approvals (
    id TEXT PRIMARY KEY, plan_id TEXT NOT NULL REFERENCES change_plans(id),
    plan_version INTEGER NOT NULL, operation_ids_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX idx_plan_approvals_version ON plan_approvals(plan_id, plan_version);
"""

_MIGRATION_5 = """
ALTER TABLE planned_operations ADD COLUMN source_mtime INTEGER;
ALTER TABLE planned_operations ADD COLUMN backup_mtime INTEGER;
ALTER TABLE planned_operations ADD COLUMN source_size INTEGER;
ALTER TABLE planned_operations ADD COLUMN backup_size INTEGER;
ALTER TABLE planned_operations ADD COLUMN source_sha256 TEXT;
ALTER TABLE planned_operations ADD COLUMN backup_sha256 TEXT;
ALTER TABLE operation_journal ADD COLUMN run_id TEXT;
CREATE INDEX idx_operation_journal_operation
    ON operation_journal(operation_id, updated_at);
CREATE TABLE execution_runs (
    id TEXT PRIMARY KEY, plan_id TEXT NOT NULL REFERENCES change_plans(id),
    plan_version INTEGER NOT NULL, approval_id TEXT NOT NULL REFERENCES plan_approvals(id),
    session_id TEXT NOT NULL REFERENCES sync_sessions(id), outcome TEXT NOT NULL,
    started_at TEXT NOT NULL, completed_at TEXT, baseline_advanced INTEGER NOT NULL DEFAULT 0,
    details_json TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE execution_baseline_files (
    run_id TEXT NOT NULL REFERENCES execution_runs(id),
    operation_id TEXT NOT NULL REFERENCES planned_operations(id),
    rel_path TEXT NOT NULL, size INTEGER, mtime INTEGER, sha256 TEXT,
    verification TEXT NOT NULL, deleted INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(run_id, operation_id, rel_path)
);
CREATE INDEX idx_execution_baseline_run ON execution_baseline_files(run_id, rel_path);
"""

_MIGRATION_6 = """
CREATE TABLE real_backup_authorizations (
    id TEXT PRIMARY KEY, plan_id TEXT NOT NULL REFERENCES change_plans(id),
    plan_version INTEGER NOT NULL, operation_ids_json TEXT NOT NULL,
    backup_root TEXT NOT NULL, volume_identity TEXT NOT NULL,
    source_serial TEXT NOT NULL, created_at REAL NOT NULL, expires_at REAL NOT NULL,
    signature TEXT NOT NULL, status TEXT NOT NULL
        CHECK(status IN ('ISSUED','USED','EXPIRED'))
);
CREATE TABLE real_backup_authorization_journal (
    id TEXT PRIMARY KEY,
    authorization_id TEXT NOT NULL REFERENCES real_backup_authorizations(id),
    event TEXT NOT NULL CHECK(event IN ('CREATED','USED','EXPIRED')),
    details_json TEXT NOT NULL, created_at REAL NOT NULL
);
CREATE INDEX idx_real_backup_auth_journal_auth
    ON real_backup_authorization_journal(authorization_id, created_at);
"""

_MIGRATION_7 = """
ALTER TABLE baseline_files RENAME TO baseline_files_legacy;
CREATE TABLE baseline_files (
    source_identity TEXT NOT NULL, source_root TEXT NOT NULL,
    destination_root TEXT NOT NULL, destination_volume_identity TEXT NOT NULL,
    rel_path TEXT NOT NULL, size INTEGER, mtime INTEGER, sha256 TEXT,
    verification TEXT NOT NULL, last_sync_id TEXT, updated_at TEXT NOT NULL,
    PRIMARY KEY (source_identity, source_root, destination_root,
                 destination_volume_identity, rel_path)
);
CREATE INDEX idx_baseline_scope_path ON baseline_files
    (source_identity, source_root, destination_root,
     destination_volume_identity, rel_path);
CREATE TABLE unscoped_baseline_files (
    rel_path TEXT PRIMARY KEY, size INTEGER, mtime INTEGER, sha256 TEXT,
    verification TEXT NOT NULL, last_sync_id TEXT, updated_at TEXT NOT NULL,
    reason TEXT NOT NULL
);
"""

_MIGRATION_8 = """
ALTER TABLE real_backup_authorizations
    ADD COLUMN operation_count INTEGER NOT NULL DEFAULT 0;
ALTER TABLE real_backup_authorizations
    ADD COLUMN total_bytes INTEGER NOT NULL DEFAULT 0;
ALTER TABLE real_backup_authorizations
    ADD COLUMN plan_fingerprint TEXT NOT NULL DEFAULT '';
"""

_MIGRATION_9 = """
ALTER TABLE real_backup_authorizations
    ADD COLUMN scope TEXT NOT NULL DEFAULT 'COPY_NEW';
"""

_MIGRATION_10 = """
ALTER TABLE baseline_files ADD COLUMN destination_size INTEGER;
ALTER TABLE baseline_files ADD COLUMN destination_mtime INTEGER;
ALTER TABLE execution_baseline_files ADD COLUMN destination_size INTEGER;
ALTER TABLE execution_baseline_files ADD COLUMN destination_mtime INTEGER;
"""


class StoreError(PlaylistSyncError):
    """A clear, user-facing SQLite persistence error."""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def default_database_path() -> Path:
    appdata = os.environ.get("APPDATA")
    if not appdata:
        raise StoreError("APPDATA is not set; cannot choose the safe database location")
    return Path(appdata) / "PlaylistSync" / "playlistsync.sqlite3"


class InventoryStore:
    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path is not None else default_database_path()
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.connection = sqlite3.connect(self.path)
            self.connection.row_factory = sqlite3.Row
            self.connection.execute("PRAGMA foreign_keys = ON")
            self.connection.execute("PRAGMA journal_mode = WAL")
            self._migrate()
        except (OSError, sqlite3.DatabaseError) as exc:
            raise StoreError(f"cannot open PlaylistSync database {self.path}: {exc}") from exc

    def close(self) -> None:
        self.connection.close()

    def __enter__(self) -> InventoryStore:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _migrate(self) -> None:
        version = int(self.connection.execute("PRAGMA user_version").fetchone()[0])
        if version > SCHEMA_VERSION:
            raise StoreError(
                f"database schema version {version} is newer than supported "
                f"version {SCHEMA_VERSION}")
        if version < 1:
            self._apply_migration(_MIGRATION_1, 1)
            version = 1
        if version < 2:
            self._apply_migration(_MIGRATION_2, 2)
            version = 2
        if version < 3:
            self._apply_migration(_MIGRATION_3, 3)
            version = 3
        if version < 4:
            self._apply_migration(_MIGRATION_4, 4)
            version = 4
        if version < 5:
            self._apply_migration(_MIGRATION_5, 5)
            version = 5
        if version < 6:
            self._apply_migration(_MIGRATION_6, 6)
            version = 6
        if version < 7:
            self._migrate_baselines()
            version = 7
        if version < 8:
            self._apply_migration(_MIGRATION_8, 8)
            version = 8
        if version < 9:
            self._apply_migration(_MIGRATION_9, 9)
            version = 9
        if version < 10:
            self._apply_migration(_MIGRATION_10, 10)

    def _apply_migration(self, sql: str, version: int) -> None:
        try:
            self.connection.executescript(
                f"BEGIN IMMEDIATE;\n{sql}\nPRAGMA user_version = {version};\nCOMMIT;")
        except sqlite3.DatabaseError:
            if self.connection.in_transaction:
                self.connection.rollback()
            raise

    @staticmethod
    def _normalize_scope_root(root: str) -> str:
        if ntpath.splitdrive(root)[0] or root.startswith("\\\\"):
            return ntpath.normcase(ntpath.normpath(root))
        return posixpath.normpath(root)

    def _migrate_baselines(self) -> None:
        try:
            with self.connection:
                self.connection.executescript(
                    "BEGIN IMMEDIATE;\n" + _MIGRATION_7)
                legacy_rows = self.connection.execute(
                    """SELECT legacy.*,
                    source.serial AS source_identity,
                    source_snapshot.root AS source_root,
                    backup_snapshot.root AS destination_root,
                    backup.volume_identity AS destination_volume_identity
                    FROM baseline_files_legacy AS legacy
                    LEFT JOIN execution_runs AS run
                        ON run.id = legacy.last_sync_id
                        AND run.baseline_advanced = 1
                    LEFT JOIN change_plans AS plan ON plan.id = run.plan_id
                    LEFT JOIN inventory_snapshots AS source_snapshot
                        ON source_snapshot.id = plan.source_inventory_id
                    LEFT JOIN source_inventory AS source
                        ON source.inventory_id = plan.source_inventory_id
                    LEFT JOIN inventory_snapshots AS backup_snapshot
                        ON backup_snapshot.id = plan.backup_inventory_id
                    LEFT JOIN backup_inventory AS backup
                        ON backup.inventory_id = plan.backup_inventory_id
                    ORDER BY legacy.rel_path""").fetchall()
                for row in legacy_rows:
                    scope = (
                        row["source_identity"], row["source_root"],
                        row["destination_root"],
                        row["destination_volume_identity"],
                    )
                    if all(isinstance(value, str) and value for value in scope):
                        self.connection.execute(
                            """INSERT INTO baseline_files
                            (source_identity, source_root, destination_root,
                             destination_volume_identity, rel_path, size, mtime,
                             sha256, verification, last_sync_id, updated_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                            (scope[0], self._normalize_scope_root(scope[1]),
                             self._normalize_scope_root(scope[2]), scope[3],
                             row["rel_path"], row["size"], row["mtime"],
                             row["sha256"], row["verification"],
                             row["last_sync_id"], row["updated_at"]))
                    else:
                        self.connection.execute(
                            """INSERT INTO unscoped_baseline_files
                            (rel_path, size, mtime, sha256, verification,
                             last_sync_id, updated_at, reason)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                            (row["rel_path"], row["size"], row["mtime"],
                             row["sha256"], row["verification"],
                             row["last_sync_id"], row["updated_at"],
                             "No complete source/destination scope could be "
                             "resolved from a successful execution journal."))
                self.connection.execute("DROP TABLE baseline_files_legacy")
                self.connection.execute("PRAGMA user_version = 7")
        except sqlite3.DatabaseError as exc:
            if self.connection.in_transaction:
                self.connection.rollback()
            raise StoreError(f"could not migrate scoped baselines: {exc}") from exc

    def new_session(self) -> str:
        session_id = str(uuid.uuid4())
        with self.connection:
            self.connection.execute(
                "INSERT INTO sync_sessions(id, started_at) VALUES (?, ?)",
                (session_id, utc_now()))
        return session_id

    def finish_session(self, session_id: str, status: str) -> None:
        with self.connection:
            self.connection.execute(
                "UPDATE sync_sessions SET ended_at = ?, status = ? WHERE id = ?",
                (utc_now(), status, session_id))

    def _device_id(self, serial: str, model: str) -> str:
        row = self.connection.execute(
            "SELECT id FROM devices WHERE serial = ?", (serial,)).fetchone()
        if row:
            with self.connection:
                self.connection.execute(
                    "UPDATE devices SET model = ? WHERE id = ?", (model, row["id"]))
            return str(row["id"])
        device_id = str(uuid.uuid4())
        with self.connection:
            self.connection.execute(
                "INSERT INTO devices(id, serial, model, created_at) VALUES (?, ?, ?, ?)",
                (device_id, serial, model, utc_now()))
        return device_id

    def save_inventory(self, kind: str, inventory: Inventory, root: str,
                       session_id: str, serial: str = "", model: str = "",
                       volume_identity: str | None = None) -> str:
        if kind not in {"source", "backup"}:
            raise StoreError(f"unknown inventory kind: {kind}")
        inventory_id = str(uuid.uuid4())
        device_id = self._device_id(serial, model) if kind == "source" else None
        try:
            with self.connection:
                self.connection.execute(
                    """INSERT INTO inventory_snapshots
                    (id, kind, schema_version, status, root, session_id, created_at,
                     duration_s, total_bytes, file_count, directory_count,
                     errors_json, warnings_json)
                    VALUES (?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (inventory_id, kind, inventory.status.value, root, session_id,
                     utc_now(), inventory.duration_s, inventory.total_bytes,
                     len(inventory.files), len(inventory.entries) - len(inventory.files),
                     json.dumps(inventory.errors, ensure_ascii=False),
                     json.dumps(inventory.warnings, ensure_ascii=False)))
                if kind == "source":
                    self.connection.execute(
                        "INSERT INTO source_inventory(inventory_id, device_id, serial) "
                        "VALUES (?, ?, ?)", (inventory_id, device_id, serial))
                else:
                    self.connection.execute(
                        "INSERT INTO backup_inventory(inventory_id, volume_identity) "
                        "VALUES (?, ?)", (inventory_id, volume_identity))
                self.connection.executemany(
                    """INSERT INTO inventory_entries
                    (inventory_id, rel_path, is_dir, size, mtime, sha256)
                    VALUES (?, ?, ?, ?, ?, ?)""",
                    [(inventory_id, e.rel_path, int(e.is_dir), e.size, e.mtime, e.sha256)
                     for e in inventory.entries])
        except sqlite3.DatabaseError as exc:
            raise StoreError(f"could not save {kind} inventory: {exc}") from exc
        return inventory_id

    def latest_inventory_id(self, kind: str, root: str | None = None) -> str | None:
        sql = "SELECT id FROM inventory_snapshots WHERE kind = ?"
        args: list[Any] = [kind]
        if root is not None:
            sql += " AND root = ?"
            args.append(root)
        row = self.connection.execute(
            sql + " ORDER BY created_at DESC LIMIT 1", args).fetchone()
        return str(row["id"]) if row else None

    def latest_complete_inventory_id(self, kind: str, root: str) -> str | None:
        row = self.connection.execute(
            """SELECT id FROM inventory_snapshots
            WHERE kind = ? AND root = ? AND status = 'COMPLETE'
            ORDER BY created_at DESC LIMIT 1""", (kind, root)).fetchone()
        return str(row["id"]) if row else None

    def inventory_metadata(self, inventory_id: str) -> dict[str, Any]:
        row = self.connection.execute(
            "SELECT * FROM inventory_snapshots WHERE id = ?", (inventory_id,)).fetchone()
        if row is None:
            raise StoreError(f"inventory snapshot not found: {inventory_id}")
        return dict(row)

    def load_inventory(self, inventory_id: str,
                       require_complete: bool = True) -> Inventory:
        meta = self.inventory_metadata(inventory_id)
        status = InventoryStatus(meta["status"])
        if require_complete and status is not InventoryStatus.COMPLETE:
            raise IncompleteInventoryError(
                f"inventory {inventory_id} is {status.value}; only COMPLETE "
                "snapshots can be compared")
        rows = self.connection.execute(
            "SELECT * FROM inventory_entries WHERE inventory_id = ? ORDER BY rel_path",
            (inventory_id,)).fetchall()
        return Inventory(
            entries=[FileEntry(r["rel_path"], bool(r["is_dir"]), r["size"],
                               r["mtime"], r["sha256"]) for r in rows],
            status=status,
            errors=json.loads(meta["errors_json"]),
            warnings=json.loads(meta["warnings_json"]),
            duration_s=meta["duration_s"])

    def inventory_ids(self) -> list[dict[str, Any]]:
        return [dict(row) for row in self.connection.execute(
            "SELECT id, kind, status, root, created_at, file_count, total_bytes "
            "FROM inventory_snapshots ORDER BY created_at")]

    def baseline(self, source_identity: str, source_root: str,
                 destination_root: str,
                 destination_volume_identity: str) -> dict[str, FileEntry]:
        if not all((source_identity, source_root, destination_root,
                    destination_volume_identity)):
            return {}
        rows = self.connection.execute(
            """SELECT rel_path, size, mtime, sha256 FROM baseline_files
            WHERE source_identity = ? AND source_root = ?
              AND destination_root = ? AND destination_volume_identity = ?""",
            (source_identity, self._normalize_scope_root(source_root),
             self._normalize_scope_root(destination_root),
             destination_volume_identity)).fetchall()
        return {r["rel_path"]: FileEntry(r["rel_path"], False, r["size"], r["mtime"],
                                         r["sha256"]) for r in rows}

    def baseline_for_pair(self, source_inventory_id: str,
                          backup_inventory_id: str) -> dict[str, FileEntry]:
        row = self.connection.execute(
            """SELECT source.serial AS source_identity,
            source_snapshot.root AS source_root,
            backup_snapshot.root AS destination_root,
            backup.volume_identity AS destination_volume_identity
            FROM source_inventory AS source
            JOIN inventory_snapshots AS source_snapshot
                ON source_snapshot.id = source.inventory_id
            JOIN backup_inventory AS backup
                ON backup.inventory_id = ?
            JOIN inventory_snapshots AS backup_snapshot
                ON backup_snapshot.id = backup.inventory_id
            WHERE source.inventory_id = ?""",
            (backup_inventory_id, source_inventory_id)).fetchone()
        if row is None or not all(row[key] for key in (
                "source_identity", "source_root", "destination_root",
                "destination_volume_identity")):
            return {}
        return self.baseline(
            str(row["source_identity"]), str(row["source_root"]),
            str(row["destination_root"]),
            str(row["destination_volume_identity"]))

    def baseline_write_metadata_for_pair(
        self, source_inventory_id: str, backup_inventory_id: str,
    ) -> dict[str, tuple[str, int | None, int | None]]:
        scope = self._baseline_scope_for_pair(
            source_inventory_id, backup_inventory_id)
        if scope is None:
            return {}
        return self.baseline_write_metadata(
            scope[0], scope[1], scope[2], scope[3])

    def baseline_write_metadata(
        self, source_identity: str, source_root: str, destination_root: str,
        destination_volume_identity: str,
    ) -> dict[str, tuple[str, int | None, int | None]]:
        if not all((source_identity, source_root, destination_root,
                    destination_volume_identity)):
            return {}
        rows = self.connection.execute(
            """SELECT rel_path, verification, destination_size, destination_mtime
            FROM baseline_files
            WHERE source_identity = ? AND source_root = ?
              AND destination_root = ? AND destination_volume_identity = ?""",
            (source_identity, self._normalize_scope_root(source_root),
             self._normalize_scope_root(destination_root),
             destination_volume_identity)).fetchall()
        return {
            str(row["rel_path"]): (
                str(row["verification"]), row["destination_size"],
                row["destination_mtime"])
            for row in rows
        }

    def _baseline_scope_for_pair(
        self, source_inventory_id: str, backup_inventory_id: str,
    ) -> tuple[str, str, str, str] | None:
        row = self.connection.execute(
            """SELECT source.serial AS source_identity,
            source_snapshot.root AS source_root,
            backup_snapshot.root AS destination_root,
            backup.volume_identity AS destination_volume_identity
            FROM source_inventory AS source
            JOIN inventory_snapshots AS source_snapshot
                ON source_snapshot.id = source.inventory_id
            JOIN backup_inventory AS backup
                ON backup.inventory_id = ?
            JOIN inventory_snapshots AS backup_snapshot
                ON backup_snapshot.id = backup.inventory_id
            WHERE source.inventory_id = ?""",
            (backup_inventory_id, source_inventory_id)).fetchone()
        if row is None or not all(row[key] for key in (
                "source_identity", "source_root", "destination_root",
                "destination_volume_identity")):
            return None
        return (
            str(row["source_identity"]),
            self._normalize_scope_root(str(row["source_root"])),
            self._normalize_scope_root(str(row["destination_root"])),
            str(row["destination_volume_identity"]),
        )

    def record_targeted_baseline_verification(
        self, plan_id: str, source_inventory_id: str, backup_inventory_id: str,
        results: list[dict[str, Any]],
    ) -> None:
        plan = self.get_plan(plan_id)
        if (plan["source_inventory_id"] != source_inventory_id
                or plan["backup_inventory_id"] != backup_inventory_id):
            raise StoreError("targeted baseline plan does not match the inventory pair")
        scope = self._baseline_scope_for_pair(
            source_inventory_id, backup_inventory_id)
        if scope is None:
            raise StoreError("cannot verify baseline without a complete pair scope")
        allowed = {
            row["rel_path"]: row for row in self.connection.execute(
                """SELECT operation.source_path AS rel_path
                FROM planned_operations AS operation
                WHERE operation.plan_id = ?
                  AND operation.action = 'REQUIRES_REVIEW'
                  AND operation.classification = 'UNVERIFIED'
                  AND operation.source_path = operation.backup_path""",
                (plan_id,))
        }
        try:
            with self.connection:
                for result in results:
                    rel_path = str(result["rel_path"])
                    if rel_path not in allowed:
                        raise StoreError(
                            f"targeted baseline path is not an UNVERIFIED common file: "
                            f"{rel_path}")
                    source_row = self.connection.execute(
                        """SELECT size, mtime FROM inventory_entries
                        WHERE inventory_id = ? AND rel_path = ? AND is_dir = 0""",
                        (source_inventory_id, rel_path)).fetchone()
                    destination_row = self.connection.execute(
                        """SELECT size, mtime FROM inventory_entries
                        WHERE inventory_id = ? AND rel_path = ? AND is_dir = 0""",
                        (backup_inventory_id, rel_path)).fetchone()
                    if (source_row is None or destination_row is None
                            or source_row["size"] != result.get("source_size")
                            or source_row["mtime"] != result.get("source_mtime")
                            or destination_row["size"]
                            != result.get("destination_size")
                            or destination_row["mtime"]
                            != result.get("destination_mtime")):
                        raise StoreError(
                            f"targeted baseline metadata differs from saved inventory: "
                            f"{rel_path}")
                    if result.get("matches"):
                        digest = str(result.get("sha256") or "")
                        if (len(digest) != 64
                                or any(char not in "0123456789abcdef"
                                       for char in digest)):
                            raise StoreError(
                                f"invalid SHA-256 for targeted baseline path: {rel_path}")
                        self.connection.execute(
                            """INSERT INTO baseline_files
                            (source_identity, source_root, destination_root,
                             destination_volume_identity, rel_path, size, mtime,
                             sha256, verification, last_sync_id, updated_at,
                             destination_size, destination_mtime)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'CONTENT_VERIFIED',
                                    NULL, ?, ?, ?)
                            ON CONFLICT(source_identity, source_root,
                                destination_root, destination_volume_identity,
                                rel_path) DO UPDATE SET
                            size=excluded.size, mtime=excluded.mtime,
                            sha256=excluded.sha256,
                            verification=excluded.verification,
                            updated_at=excluded.updated_at,
                            destination_size=excluded.destination_size,
                            destination_mtime=excluded.destination_mtime""",
                            (*scope, rel_path, result["source_size"],
                             result["source_mtime"], digest, utc_now(),
                             result["destination_size"],
                             result["destination_mtime"]))
                        self.connection.executemany(
                            """INSERT OR REPLACE INTO hash_cache
                            (kind, root, rel_path, size, mtime, sha256, updated_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?)""",
                            [
                                ("source", self._normalize_scope_root(
                                    str(self.inventory_metadata(
                                        source_inventory_id)["root"])),
                                 rel_path, result["source_size"],
                                 result["source_mtime"], digest, utc_now()),
                                ("backup", self._normalize_scope_root(
                                    str(self.inventory_metadata(
                                        backup_inventory_id)["root"])),
                                 rel_path, result["destination_size"],
                                 result["destination_mtime"], digest, utc_now()),
                            ])
                    else:
                        self.connection.execute(
                            """UPDATE baseline_files
                            SET sha256 = NULL, verification = 'CONTENT_UNVERIFIED',
                                destination_size = NULL, destination_mtime = NULL,
                                updated_at = ?
                            WHERE source_identity = ? AND source_root = ?
                              AND destination_root = ?
                              AND destination_volume_identity = ?
                              AND rel_path = ?""",
                            (utc_now(), *scope, rel_path))
                        for kind, inventory_id, size, mtime in (
                            ("source", source_inventory_id,
                             result["source_size"], result["source_mtime"]),
                            ("backup", backup_inventory_id,
                             result["destination_size"],
                             result["destination_mtime"]),
                        ):
                            root = self._normalize_scope_root(
                                str(self.inventory_metadata(inventory_id)["root"]))
                            self.connection.execute(
                                """DELETE FROM hash_cache
                                WHERE kind = ? AND root = ? AND rel_path = ?
                                  AND size = ? AND mtime = ?""",
                                (kind, root, rel_path, size, mtime))
        except sqlite3.DatabaseError as exc:
            raise StoreError(
                f"could not record targeted baseline verification: {exc}") from exc

    def has_baseline(self, source_identity: str, source_root: str,
                     destination_root: str,
                     destination_volume_identity: str) -> bool:
        return self.connection.execute(
            """SELECT 1 FROM baseline_files
            WHERE source_identity = ? AND source_root = ?
              AND destination_root = ? AND destination_volume_identity = ?
            LIMIT 1""",
            (source_identity, self._normalize_scope_root(source_root),
             self._normalize_scope_root(destination_root),
             destination_volume_identity)).fetchone() is not None

    def get_configuration(self, key: str) -> str | None:
        row = self.connection.execute(
            "SELECT value FROM configuration WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row else None

    def set_configuration(self, key: str, value: str) -> None:
        with self.connection:
            self.connection.execute(
                """INSERT INTO configuration(key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                value=excluded.value, updated_at=excluded.updated_at""",
                (key, value, utc_now()))

    def mark_operations_stale(self, plan_id: str,
                              reasons_by_operation: dict[str, list[str]]) -> None:
        if not reasons_by_operation:
            return
        try:
            with self.connection:
                self.connection.executemany(
                    """UPDATE planned_operations
                    SET stale = 1, stale_reason = ?
                    WHERE id = ? AND plan_id = ?""",
                    [("; ".join(dict.fromkeys(reasons)), operation_id, plan_id)
                     for operation_id, reasons in reasons_by_operation.items()])
        except sqlite3.DatabaseError as exc:
            raise StoreError(f"could not mark plan {plan_id} stale: {exc}") from exc

    def record_approval(self, plan_id: str, plan_version: int,
                        operation_ids: list[str],
                        current_source_serial: str | None,
                        current_backup_identity: str | None) -> str:
        approval_id = str(uuid.uuid4())
        try:
            with self.connection:
                plan = self.connection.execute(
                    """SELECT version, source_inventory_id, backup_inventory_id
                    FROM change_plans WHERE id = ?""", (plan_id,)
                ).fetchone()
                if plan is None or int(plan["version"]) != plan_version:
                    raise StoreError("plan version changed; reload before approval")
                for kind, inventory_id in (
                    ("source", plan["source_inventory_id"]),
                    ("backup", plan["backup_inventory_id"]),
                ):
                    snapshot = self.connection.execute(
                        "SELECT root FROM inventory_snapshots WHERE id = ? AND kind = ?",
                        (inventory_id, kind)).fetchone()
                    latest = self.latest_complete_inventory_id(
                        kind, str(snapshot["root"])) if snapshot else None
                    if latest != inventory_id:
                        raise StoreError(
                            f"latest COMPLETE {kind} inventory changed; approval blocked")
                source = self.connection.execute(
                    "SELECT serial FROM source_inventory WHERE inventory_id = ?",
                    (plan["source_inventory_id"],)).fetchone()
                backup = self.connection.execute(
                    "SELECT volume_identity FROM backup_inventory WHERE inventory_id = ?",
                    (plan["backup_inventory_id"],)).fetchone()
                if (source is None or current_source_serial is None
                        or source["serial"] != current_source_serial):
                    raise StoreError("phone identity changed; approval blocked")
                if (backup is None or backup["volume_identity"] is None
                        or current_backup_identity is None
                        or backup["volume_identity"] != current_backup_identity):
                    raise StoreError("backup volume identity changed; approval blocked")
                if operation_ids:
                    placeholders = ",".join("?" for _ in operation_ids)
                    rows = self.connection.execute(
                        f"""SELECT id, stale FROM planned_operations
                        WHERE plan_id = ? AND id IN ({placeholders})""",
                        [plan_id, *operation_ids]).fetchall()
                    if len(rows) != len(set(operation_ids)):
                        raise StoreError("approval includes an operation outside this plan")
                    if any(bool(row["stale"]) for row in rows):
                        raise StoreError("stale operations cannot be approved")
                    self.connection.executemany(
                        """UPDATE planned_operations SET approved = 1
                        WHERE id = ? AND plan_id = ?""",
                        [(operation_id, plan_id) for operation_id in operation_ids])
                self.connection.execute(
                    """INSERT INTO plan_approvals
                    (id, plan_id, plan_version, operation_ids_json, created_at)
                    VALUES (?, ?, ?, ?, ?)""",
                    (approval_id, plan_id, plan_version,
                     json.dumps(sorted(set(operation_ids))), utc_now()))
        except sqlite3.DatabaseError as exc:
            raise StoreError(f"could not record plan approval: {exc}") from exc
        return approval_id

    def protected_folders(self) -> list[str]:
        raw = self.get_configuration("protected_folders")
        if raw is None:
            return []
        try:
            value = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise StoreError(
                f"configuration protected_folders is not valid JSON: {exc}") from exc
        if (not isinstance(value, list)
                or any(not isinstance(name, str) or not name for name in value)):
            raise StoreError(
                "configuration protected_folders must be a JSON list of non-empty strings")
        return value

    def adoption_releases(self, backup_root: str) -> set[str]:
        return {str(row["group_path"]) for row in self.connection.execute(
            "SELECT group_path FROM adoption_reviews "
            "WHERE backup_root = ? AND decision = 'released'", (backup_root,))}

    def review_adoption(self, backup_root: str, group_path: str,
                        decision: str) -> None:
        if decision not in {"released", "held"}:
            raise StoreError("adoption decision must be 'released' or 'held'")
        with self.connection:
            self.connection.execute(
                """INSERT INTO adoption_reviews(backup_root, group_path, decision, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(backup_root, group_path) DO UPDATE SET
                decision=excluded.decision, updated_at=excluded.updated_at""",
                (backup_root, group_path, decision, utc_now()))

    def get_hash(self, kind: str, root: str, entry: FileEntry) -> str | None:
        if entry.size is None or entry.mtime is None:
            return None
        row = self.connection.execute(
            """SELECT sha256 FROM hash_cache
            WHERE kind=? AND root=? AND rel_path=? AND size=? AND mtime=?""",
            (kind, root, entry.rel_path, entry.size, entry.mtime)).fetchone()
        return str(row["sha256"]) if row else None

    def put_hash(self, kind: str, root: str, entry: FileEntry, sha256: str) -> None:
        if entry.size is None or entry.mtime is None:
            return
        with self.connection:
            self.connection.execute(
                """INSERT OR REPLACE INTO hash_cache
                (kind, root, rel_path, size, mtime, sha256, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (kind, root, entry.rel_path, entry.size, entry.mtime, sha256, utc_now()))

    def save_plan(self, plan: Any) -> None:
        """Persist a proposal and its unapproved operations; performs no file I/O."""
        try:
            with self.connection:
                self.connection.execute(
                    """INSERT OR IGNORE INTO change_plans
                    (id, version, source_inventory_id, backup_inventory_id, created_at,
                     status, hashing_mode, warning_json, estimated_copy_bytes,
                     deletion_count, circuit_breaker_tripped, adoption_mode, session_id)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (plan.id, plan.version, plan.source_inventory_id,
                     plan.backup_inventory_id, plan.created_at, plan.status,
                     plan.hashing_mode, json.dumps(plan.warnings, ensure_ascii=False),
                     plan.estimated_copy_bytes, plan.deletion_count,
                     int(plan.circuit_breaker_tripped), int(plan.adoption_mode),
                     plan.session_id))
                self.connection.executemany(
                    """INSERT OR IGNORE INTO planned_operations
                    (id, plan_id, classification, action, source_path, backup_path,
                     size, verification, reason, approved, source_mtime, backup_mtime,
                     source_size, backup_size, source_sha256, backup_sha256)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?)""",
                    [(op.id, plan.id, op.classification, op.action, op.source_path,
                      op.backup_path, op.size, op.verification, op.reason,
                      op.source_mtime, op.backup_mtime, op.source_size,
                      op.backup_size, op.source_sha256, op.backup_sha256)
                     for op in plan.operations])
        except sqlite3.DatabaseError as exc:
            raise StoreError(f"could not save plan {plan.id}: {exc}") from exc

    def get_plan(self, plan_id: str) -> dict[str, Any]:
        row = self.connection.execute(
            "SELECT * FROM change_plans WHERE id=?", (plan_id,)).fetchone()
        if row is None:
            raise StoreError(f"plan not found: {plan_id}")
        result = dict(row)
        result["warnings"] = json.loads(result.pop("warning_json"))
        result["operations"] = [dict(op) for op in self.connection.execute(
            "SELECT * FROM planned_operations WHERE plan_id=? ORDER BY id", (plan_id,))]
        return result

    def latest_plan_id(self) -> str | None:
        row = self.connection.execute(
            "SELECT id FROM change_plans ORDER BY created_at DESC LIMIT 1").fetchone()
        return str(row["id"]) if row else None

    def approval_operation_ids(self, approval_id: str, plan_id: str,
                               plan_version: int) -> list[str]:
        row = self.connection.execute(
            """SELECT operation_ids_json FROM plan_approvals
            WHERE id = ? AND plan_id = ? AND plan_version = ?""",
            (approval_id, plan_id, plan_version)).fetchone()
        if row is None:
            raise StoreError("approval does not match the requested plan version")
        try:
            operation_ids = json.loads(row["operation_ids_json"])
        except (TypeError, json.JSONDecodeError) as exc:
            raise StoreError(f"saved approval is invalid: {exc}") from exc
        if (not isinstance(operation_ids, list)
                or any(not isinstance(item, str) for item in operation_ids)
                or len(operation_ids) != len(set(operation_ids))):
            raise StoreError("saved approval operation list is invalid")
        return sorted(operation_ids)

    def create_real_backup_authorization(self, record: dict[str, Any]) -> None:
        try:
            with self.connection:
                self.connection.execute(
                    """INSERT INTO real_backup_authorizations
                    (id, plan_id, plan_version, operation_ids_json,
                     operation_count, total_bytes, plan_fingerprint, backup_root,
                     volume_identity, source_serial, created_at, expires_at,
                     signature, status, scope)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'ISSUED', ?)""",
                    (
                        record["id"], record["plan_id"], record["plan_version"],
                        json.dumps(record["operation_ids"], ensure_ascii=False),
                        record["operation_count"], record["total_bytes"],
                        record["plan_fingerprint"], record["backup_root"],
                        record["volume_identity"],
                        record["source_serial"], record["created_at"],
                        record["expires_at"], record["signature"],
                        record["scope"],
                    ),
                )
                self._record_real_backup_authorization_event(
                    record["id"], "CREATED",
                    {"plan_id": record["plan_id"],
                     "plan_version": record["plan_version"],
                     "operation_ids": record["operation_ids"],
                     "operation_count": record["operation_count"],
                     "total_bytes": record["total_bytes"],
                     "plan_fingerprint": record["plan_fingerprint"],
                     "backup_root": record["backup_root"],
                     "volume_identity": record["volume_identity"],
                     "source_serial": record["source_serial"],
                     "scope": record["scope"],
                     "expires_at": record["expires_at"]},
                )
        except sqlite3.DatabaseError as exc:
            raise StoreError(
                f"could not create real-backup authorization: {exc}") from exc

    def get_real_backup_authorization(self, authorization_id: str) -> dict[str, Any]:
        row = self.connection.execute(
            "SELECT * FROM real_backup_authorizations WHERE id = ?",
            (authorization_id,),
        ).fetchone()
        if row is None:
            raise StoreError(f"real-backup authorization not found: {authorization_id}")
        result = dict(row)
        try:
            result["operation_ids"] = json.loads(result.pop("operation_ids_json"))
        except (TypeError, json.JSONDecodeError) as exc:
            raise StoreError(
                f"saved real-backup authorization is corrupt: {exc}") from exc
        return result

    def transition_real_backup_authorization(
        self, authorization_id: str, expected_status: str, new_status: str,
        event: str, details: dict[str, Any],
    ) -> None:
        try:
            with self.connection:
                cursor = self.connection.execute(
                    """UPDATE real_backup_authorizations SET status = ?
                    WHERE id = ? AND status = ?""",
                    (new_status, authorization_id, expected_status),
                )
                if cursor.rowcount != 1:
                    raise StoreError(
                        f"real-backup authorization is not {expected_status.lower()}")
                self._record_real_backup_authorization_event(
                    authorization_id, event, details)
        except sqlite3.DatabaseError as exc:
            raise StoreError(
                f"could not update real-backup authorization: {exc}") from exc

    def record_real_backup_authorization_event(
        self, authorization_id: str, event: str, details: dict[str, Any],
    ) -> None:
        try:
            with self.connection:
                self._record_real_backup_authorization_event(
                    authorization_id, event, details)
        except sqlite3.DatabaseError as exc:
            raise StoreError(
                f"could not journal real-backup authorization: {exc}") from exc

    def _record_real_backup_authorization_event(
        self, authorization_id: str, event: str, details: dict[str, Any],
    ) -> None:
        self.connection.execute(
            """INSERT INTO real_backup_authorization_journal
            (id, authorization_id, event, details_json, created_at)
            VALUES (?, ?, ?, ?, ?)""",
            (str(uuid.uuid4()), authorization_id, event,
             json.dumps(details, ensure_ascii=False), time.time()),
        )

    def real_backup_authorization_events(
        self, authorization_id: str,
    ) -> list[dict[str, Any]]:
        rows = self.connection.execute(
            """SELECT event, details_json, created_at
            FROM real_backup_authorization_journal
            WHERE authorization_id = ? ORDER BY created_at, rowid""",
            (authorization_id,),
        ).fetchall()
        result = []
        for row in rows:
            try:
                details = json.loads(row["details_json"])
            except json.JSONDecodeError as exc:
                raise StoreError(
                    f"real-backup authorization journal is corrupt: {exc}") from exc
            result.append({
                "event": str(row["event"]),
                "details": details,
                "created_at": float(row["created_at"]),
            })
        return result

    def start_execution_run(self, run_id: str, plan_id: str, plan_version: int,
                            approval_id: str) -> str:
        session_id = str(uuid.uuid4())
        try:
            with self.connection:
                plan = self.connection.execute(
                    "SELECT version FROM change_plans WHERE id = ?", (plan_id,)
                ).fetchone()
                if plan is None or int(plan["version"]) != plan_version:
                    raise StoreError("plan version changed; execution blocked")
                self.connection.execute(
                    "INSERT INTO sync_sessions(id, started_at) VALUES (?, ?)",
                    (session_id, utc_now()))
                self.connection.execute(
                    """INSERT INTO execution_runs
                    (id, plan_id, plan_version, approval_id, session_id, outcome, started_at)
                    VALUES (?, ?, ?, ?, ?, 'RUNNING', ?)""",
                    (run_id, plan_id, plan_version, approval_id, session_id, utc_now()))
        except sqlite3.DatabaseError as exc:
            raise StoreError(f"could not start execution run: {exc}") from exc
        return session_id

    def record_execution_stage(self, run_id: str, plan_id: str,
                               operation_id: str, state: str, detail: dict[str, Any],
                               baseline_changes: list[dict[str, Any]] | None = None,
                               advance_baseline_on_commit: bool = False) -> None:
        try:
            with self.connection:
                self.connection.execute(
                    """INSERT INTO operation_journal
                    (id, plan_id, operation_id, state, detail, updated_at, run_id)
                    VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (str(uuid.uuid4()), plan_id, operation_id, state,
                     json.dumps(detail, ensure_ascii=False, sort_keys=True),
                     utc_now(), run_id))
                if state == "COMMITTED" and baseline_changes:
                    self.connection.executemany(
                        """INSERT INTO execution_baseline_files
                        (run_id, operation_id, rel_path, size, mtime, sha256,
                         verification, deleted, destination_size, destination_mtime)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        [(run_id, operation_id, change["rel_path"],
                          change.get("size"), change.get("mtime"),
                          change.get("sha256"), change["verification"],
                          int(bool(change.get("deleted", False))),
                          change.get("destination_size"),
                          change.get("destination_mtime"))
                         for change in baseline_changes])
                    if advance_baseline_on_commit:
                        scope = self.connection.execute(
                            """SELECT source.serial AS source_identity,
                            source_snapshot.root AS source_root,
                            backup_snapshot.root AS destination_root,
                            backup.volume_identity AS destination_volume_identity
                            FROM execution_runs AS run
                            JOIN change_plans AS plan ON plan.id = run.plan_id
                            JOIN source_inventory AS source
                                ON source.inventory_id = plan.source_inventory_id
                            JOIN inventory_snapshots AS source_snapshot
                                ON source_snapshot.id = source.inventory_id
                            JOIN backup_inventory AS backup
                                ON backup.inventory_id = plan.backup_inventory_id
                            JOIN inventory_snapshots AS backup_snapshot
                                ON backup_snapshot.id = backup.inventory_id
                            WHERE run.id = ?""", (run_id,)).fetchone()
                        if scope is None or not all(scope[key] for key in (
                                "source_identity", "source_root", "destination_root",
                                "destination_volume_identity")):
                            raise StoreError(
                                "cannot advance committed baseline without full scope")
                        normalized_scope = (
                            str(scope["source_identity"]),
                            self._normalize_scope_root(str(scope["source_root"])),
                            self._normalize_scope_root(str(scope["destination_root"])),
                            str(scope["destination_volume_identity"]))
                        for change in baseline_changes:
                            if change.get("deleted"):
                                self.connection.execute(
                                    """DELETE FROM baseline_files
                                    WHERE source_identity = ? AND source_root = ?
                                      AND destination_root = ?
                                      AND destination_volume_identity = ?
                                      AND rel_path = ?""",
                                    (*normalized_scope, change["rel_path"]))
                            else:
                                self._upsert_baseline_file(
                                    normalized_scope, change, run_id)
        except sqlite3.DatabaseError as exc:
            raise StoreError(f"could not journal operation {operation_id}: {exc}") from exc

    def _upsert_baseline_file(
        self, scope: tuple[str, str, str, str], change: Any, run_id: str,
    ) -> None:
        self.connection.execute(
            """INSERT INTO baseline_files
            (source_identity, source_root, destination_root,
             destination_volume_identity, rel_path, size, mtime, sha256,
             verification, last_sync_id, updated_at, destination_size,
             destination_mtime)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(source_identity, source_root, destination_root,
                destination_volume_identity, rel_path) DO UPDATE SET
            size=excluded.size, mtime=excluded.mtime, sha256=excluded.sha256,
            verification=excluded.verification, last_sync_id=excluded.last_sync_id,
            updated_at=excluded.updated_at,
            destination_size=excluded.destination_size,
            destination_mtime=excluded.destination_mtime""",
            (*scope, change["rel_path"], change["size"], change["mtime"],
             change["sha256"], change["verification"], run_id, utc_now(),
             change.get("destination_size"), change.get("destination_mtime")))

    def finish_execution_run(self, run_id: str, outcome: str,
                             details: dict[str, Any], advance_baseline: bool) -> None:
        try:
            with self.connection:
                run = self.connection.execute(
                    "SELECT session_id, plan_id FROM execution_runs WHERE id = ?",
                    (run_id,)).fetchone()
                if run is None:
                    raise StoreError(f"execution run not found: {run_id}")
                scope = self.connection.execute(
                    """SELECT source.serial AS source_identity,
                    source_snapshot.root AS source_root,
                    backup_snapshot.root AS destination_root,
                    backup.volume_identity AS destination_volume_identity
                    FROM change_plans AS plan
                    JOIN source_inventory AS source
                        ON source.inventory_id = plan.source_inventory_id
                    JOIN inventory_snapshots AS source_snapshot
                        ON source_snapshot.id = source.inventory_id
                    JOIN backup_inventory AS backup
                        ON backup.inventory_id = plan.backup_inventory_id
                    JOIN inventory_snapshots AS backup_snapshot
                        ON backup_snapshot.id = backup.inventory_id
                    WHERE plan.id = ?""", (run["plan_id"],)).fetchone()
                if advance_baseline:
                    if scope is None or not all(scope[key] for key in (
                            "source_identity", "source_root", "destination_root",
                            "destination_volume_identity")):
                        raise StoreError(
                            "cannot advance baseline without complete source and "
                            "destination identity")
                    source_identity = str(scope["source_identity"])
                    source_root = self._normalize_scope_root(
                        str(scope["source_root"]))
                    destination_root = self._normalize_scope_root(
                        str(scope["destination_root"]))
                    destination_volume_identity = str(
                        scope["destination_volume_identity"])
                    changes = self.connection.execute(
                        """SELECT * FROM execution_baseline_files
                        WHERE run_id = ? ORDER BY rel_path, operation_id""",
                        (run_id,)).fetchall()
                    for change in changes:
                        if change["deleted"]:
                            self.connection.execute(
                                """DELETE FROM baseline_files
                                WHERE source_identity = ? AND source_root = ?
                                  AND destination_root = ?
                                  AND destination_volume_identity = ?
                                  AND rel_path = ?""",
                                (source_identity, source_root, destination_root,
                                 destination_volume_identity, change["rel_path"]))
                        else:
                            self.connection.execute(
                                """INSERT INTO baseline_files
                                (source_identity, source_root, destination_root,
                                 destination_volume_identity, rel_path, size, mtime,
                                 sha256, verification, last_sync_id, updated_at,
                                 destination_size, destination_mtime)
                                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                                ON CONFLICT(source_identity, source_root,
                                    destination_root, destination_volume_identity,
                                    rel_path) DO UPDATE SET
                                size=excluded.size, mtime=excluded.mtime,
                                sha256=excluded.sha256, verification=excluded.verification,
                                last_sync_id=excluded.last_sync_id,
                                updated_at=excluded.updated_at,
                                destination_size=excluded.destination_size,
                                destination_mtime=excluded.destination_mtime""",
                                (source_identity, source_root, destination_root,
                                 destination_volume_identity, change["rel_path"],
                                 change["size"], change["mtime"], change["sha256"],
                                 change["verification"], run_id, utc_now(),
                                 change["destination_size"],
                                 change["destination_mtime"]))
                    scope_key = str(uuid.uuid5(
                        uuid.NAMESPACE_URL,
                        json.dumps(
                            [source_identity, source_root, destination_root,
                             destination_volume_identity],
                            ensure_ascii=False)))
                    self.connection.execute(
                        """INSERT INTO configuration(key, value, updated_at)
                        VALUES (?, ?, ?)
                        ON CONFLICT(key) DO UPDATE SET
                        value=excluded.value, updated_at=excluded.updated_at""",
                        (f"successful_baseline_run:{scope_key}",
                         run_id, utc_now()))
                self.connection.execute(
                    """UPDATE execution_runs SET outcome = ?, completed_at = ?,
                    baseline_advanced = ?, details_json = ? WHERE id = ?""",
                    (outcome, utc_now(), int(advance_baseline),
                     json.dumps(details, ensure_ascii=False, sort_keys=True), run_id))
                self.connection.execute(
                    "UPDATE sync_sessions SET ended_at = ?, status = ? WHERE id = ?",
                    (utc_now(), outcome, run["session_id"]))
                self.connection.execute(
                    """INSERT INTO sync_history
                    (id, session_id, plan_id, outcome, created_at, details_json)
                    SELECT ?, session_id, plan_id, ?, ?, ?
                    FROM execution_runs WHERE id = ?""",
                    (str(uuid.uuid4()), outcome, utc_now(),
                     json.dumps(details, ensure_ascii=False, sort_keys=True), run_id))
        except sqlite3.DatabaseError as exc:
            raise StoreError(f"could not finish execution run {run_id}: {exc}") from exc

    def latest_journal_state(self, operation_id: str) -> dict[str, Any] | None:
        row = self.connection.execute(
            """SELECT * FROM operation_journal WHERE operation_id = ?
            ORDER BY updated_at DESC, rowid DESC LIMIT 1""", (operation_id,)
        ).fetchone()
        if row is None:
            return None
        result = dict(row)
        try:
            result["detail"] = json.loads(result["detail"])
        except json.JSONDecodeError as exc:
            raise StoreError(f"journal detail is corrupt for {operation_id}: {exc}") from exc
        return result

    def next_plan_version(self, source_inventory_id: str,
                          backup_inventory_id: str) -> int:
        row = self.connection.execute(
            """SELECT MAX(version) AS version FROM change_plans
            WHERE source_inventory_id=? AND backup_inventory_id=?""",
            (source_inventory_id, backup_inventory_id)).fetchone()
        return int(row["version"] or 0) + 1
