from __future__ import annotations

import sqlite3
import csv
import json
import uuid
from pathlib import Path

import pytest

from playlistsync.compare import compare_inventories
from playlistsync import cli
from playlistsync.errors import IncompleteInventoryError
from playlistsync.models import FileEntry, Inventory, InventoryStatus
from playlistsync.store import (
    SCHEMA_VERSION,
    InventoryStore,
    StoreError,
    _MIGRATION_1,
    _MIGRATION_2,
    _MIGRATION_3,
    _MIGRATION_4,
    _MIGRATION_5,
    _MIGRATION_6,
)


def _snap(root: Path):
    return sorted(
        (str(p.relative_to(root)), p.stat().st_size, p.stat().st_mtime_ns)
        for p in root.rglob("*")
    )


def test_fresh_database_migrates_with_wal_foreign_keys_and_required_tables(tmp_path):
    path = tmp_path / "state" / "fresh.sqlite3"
    with InventoryStore(path) as store:
        assert store.connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert store.connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert store.connection.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        tables = {r[0] for r in store.connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        assert {
            "devices", "sync_sessions", "source_inventory", "backup_inventory",
            "baseline_files", "change_plans", "planned_operations",
            "operation_journal", "sync_history", "configuration",
            "inventory_snapshots", "inventory_entries", "adoption_reviews", "hash_cache",
            "plan_approvals", "execution_runs", "execution_baseline_files",
            "real_backup_authorizations",
            "real_backup_authorization_journal",
            "unscoped_baseline_files",
        } <= tables
        baseline_columns = {r[1] for r in store.connection.execute(
            "PRAGMA table_info(baseline_files)")}
        assert {
            "source_identity", "source_root", "destination_root",
            "destination_volume_identity", "rel_path",
            "destination_size", "destination_mtime",
        } <= baseline_columns
        columns = {r[1] for r in store.connection.execute(
            "PRAGMA table_info(planned_operations)")}
        assert {
            "stale", "stale_reason", "source_size", "backup_size",
            "source_mtime", "backup_mtime", "source_sha256", "backup_sha256",
        } <= columns
        indexes = {r[0] for r in store.connection.execute(
            "SELECT name FROM sqlite_master WHERE type='index'")}
        assert "idx_inventory_entries_path" in indexes


def test_older_version_database_migrates_forward(tmp_path):
    path = tmp_path / "old.sqlite3"
    connection = sqlite3.connect(path)
    connection.executescript(_MIGRATION_1)
    connection.execute("PRAGMA user_version = 1")
    connection.close()

    with InventoryStore(path) as store:
        assert store.connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert store.connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='hash_cache'"
        ).fetchone()


def test_corrupt_database_has_clear_error(tmp_path):
    path = tmp_path / "corrupt.sqlite3"
    path.write_bytes(b"not a sqlite database")
    with pytest.raises(StoreError, match="cannot open PlaylistSync database"):
        InventoryStore(path)


def test_only_complete_snapshots_load_for_comparison(tmp_path):
    with InventoryStore(tmp_path / "state.sqlite3") as store:
        session_id = store.new_session()
        incomplete = Inventory(
            [FileEntry("song.mp3", False, 2, 1)],
            InventoryStatus.INCOMPLETE, errors=["permission denied"])
        snapshot_id = store.save_inventory(
            "source", incomplete, "/phone/My Playlist", session_id, serial="S1")
        with pytest.raises(IncompleteInventoryError, match="only COMPLETE"):
            store.load_inventory(snapshot_id)
        assert store.load_inventory(snapshot_id, require_complete=False).status \
            is InventoryStatus.INCOMPLETE


def test_scan_persistence_does_not_change_baseline_or_backup_files(tmp_path):
    backup = tmp_path / "backup"
    backup.mkdir()
    (backup / "song.mp3").write_bytes(b"synthetic")
    state = tmp_path / "appdata" / "state.sqlite3"
    before = _snap(backup)
    with InventoryStore(state) as store:
        with store.connection:
            store.connection.execute(
                """INSERT INTO baseline_files
                (source_identity, source_root, destination_root,
                 destination_volume_identity, rel_path, size, mtime, sha256,
                 verification, updated_at)
                VALUES ('S1', '/phone', ?, 'VOL1', 'song.mp3', 8, 1, 'a',
                        'CONTENT_UNVERIFIED', 'earlier')""",
                (store._normalize_scope_root(str(backup)),))
        baseline_before = store.baseline("S1", "/phone", str(backup), "VOL1")
        destination_scan = Inventory(
            [FileEntry("song.mp3", False, 9, 2)], InventoryStatus.COMPLETE)
        session_id = store.new_session()
        store.save_inventory("backup", destination_scan, str(backup), session_id)
        assert store.baseline("S1", "/phone", str(backup), "VOL1") == baseline_before
        assert _snap(backup) == before
        assert not (backup / ".playlistsync-tmp").exists()
        assert not (backup / ".playlistsync-quarantine").exists()


def test_plan_id_version_and_operation_ids_are_stable():
    source = Inventory([FileEntry("new.mp3", False, 1, 1)], InventoryStatus.COMPLETE)
    backup = Inventory([], InventoryStatus.COMPLETE)
    first = compare_inventories(source, backup, "source-id", "backup-id")
    second = compare_inventories(source, backup, "source-id", "backup-id")
    assert first.id == second.id
    assert first.version == second.version == 1
    assert [op.id for op in first.operations] == [op.id for op in second.operations]
    assert all(str(uuid.UUID(op.id)) == op.id for op in first.operations)


def test_baselines_are_scoped_by_source_and_destination_pair(tmp_path):
    source = Inventory([FileEntry("new.mp3", False, 3, 10)], InventoryStatus.COMPLETE)
    held_backup = Inventory(
        [FileEntry("held.mp3", False, 4, 10)], InventoryStatus.COMPLETE)
    with InventoryStore(tmp_path / "scoped.sqlite3") as store:
        session_id = store.new_session()
        source_id = store.save_inventory(
            "source", source, "/storage/card/My Playlist", session_id, serial="S1")
        c_id = store.save_inventory(
            "backup", Inventory([], InventoryStatus.COMPLETE), "C:\\test\\backup",
            session_id, volume_identity="C-VOLUME")
        g_id = store.save_inventory(
            "backup", held_backup, "G:\\My Playlist", session_id,
            volume_identity="G-VOLUME")
        operation_plan = compare_inventories(
            source, Inventory([], InventoryStatus.COMPLETE),
            source_id, c_id, source_root="/storage/card/My Playlist",
            backup_root="C:\\test\\backup", session_id=session_id)
        store.save_plan(operation_plan)
        selected = [op.id for op in operation_plan.operations
                    if op.action == "COPY_NEW"]
        approval_id = store.record_approval(
            operation_plan.id, operation_plan.version, selected, "S1", "C-VOLUME")
        run_id = "synthetic-c-run"
        store.start_execution_run(
            run_id, operation_plan.id, operation_plan.version, approval_id)
        store.record_execution_stage(
            run_id, operation_plan.id, selected[0], "COMMITTED", {},
            [{"rel_path": "new.mp3", "size": 3, "mtime": 10,
              "sha256": "abc", "verification": "CONTENT_VERIFIED"}])
        store.finish_execution_run(run_id, "FULLY_SUCCESSFUL", {}, True)

        assert store.baseline_for_pair(source_id, c_id)["new.mp3"].sha256 == "abc"
        assert store.baseline_for_pair(source_id, g_id) == {}
        assert store.baseline(
            "S1", "/storage/card/My Playlist", "C:\\test\\backup",
            "OTHER-C-VOLUME") == {}
        g_plan = compare_inventories(
            source, held_backup, source_id, g_id,
            source_root="/storage/card/My Playlist",
            backup_root="G:\\My Playlist", session_id=session_id,
            baseline=store.baseline_for_pair(source_id, g_id))
        assert g_plan.adoption_mode
        assert not any(op.action == "QUARANTINE_DELETE" for op in g_plan.operations)
        assert sum(op.classification == "BACKUP_ONLY_AT_ADOPTION"
                   for op in g_plan.operations) == 1
        with store.connection:
            store.connection.execute(
                """INSERT INTO baseline_files
                (source_identity, source_root, destination_root,
                 destination_volume_identity, rel_path, size, mtime, sha256,
                 verification, updated_at)
                VALUES ('S1', ?, ?, 'G-VOLUME', 'g-only.mp3', 7, 11, 'def',
                        'CONTENT_VERIFIED', 'later')""",
                (store._normalize_scope_root("/storage/card/My Playlist"),
                 store._normalize_scope_root("G:\\My Playlist")))
        assert set(store.baseline_for_pair(source_id, c_id)) == {"new.mp3"}
        assert set(store.baseline_for_pair(source_id, g_id)) == {"g-only.mp3"}


def test_unscoped_legacy_baselines_are_never_used(tmp_path):
    with InventoryStore(tmp_path / "unscoped.sqlite3") as store:
        session_id = store.new_session()
        source_id = store.save_inventory(
            "source", Inventory([], InventoryStatus.COMPLETE),
            "/phone", session_id, serial="S1")
        backup_id = store.save_inventory(
            "backup", Inventory([FileEntry("old.mp3", False, 3, 1)],
                                InventoryStatus.COMPLETE),
            "G:\\My Playlist", session_id, volume_identity="G-VOLUME")
        with store.connection:
            store.connection.execute(
                """INSERT INTO unscoped_baseline_files
                (rel_path, size, verification, updated_at, reason)
                VALUES ('old.mp3', 3, 'CONTENT_VERIFIED', 'now', 'unknown')""")
        assert store.baseline_for_pair(source_id, backup_id) == {}
        plan = compare_inventories(
            Inventory([], InventoryStatus.COMPLETE),
            Inventory([FileEntry("old.mp3", False, 3, 1)],
                      InventoryStatus.COMPLETE),
            source_id, backup_id, session_id=session_id,
            baseline=store.baseline_for_pair(source_id, backup_id))
        assert plan.adoption_mode
        assert not any(op.action == "QUARANTINE_DELETE" for op in plan.operations)


def test_schema_v6_baselines_migrate_by_execution_scope_or_to_unscoped(tmp_path):
    path = tmp_path / "schema-v6.sqlite3"
    connection = sqlite3.connect(path)
    for version, migration in enumerate(
            (_MIGRATION_1, _MIGRATION_2, _MIGRATION_3, _MIGRATION_4,
             _MIGRATION_5, _MIGRATION_6), start=1):
        connection.executescript(migration)
        connection.execute(f"PRAGMA user_version = {version}")
    connection.executescript("""
        INSERT INTO devices(id, serial, model, created_at)
            VALUES ('device', 'SERIAL-1', 'phone', 'now');
        INSERT INTO sync_sessions(id, started_at) VALUES ('session', 'now');
        INSERT INTO inventory_snapshots
            (id, kind, schema_version, status, root, session_id, created_at,
             duration_s, total_bytes, file_count, directory_count,
             errors_json, warnings_json)
            VALUES ('source-snapshot', 'source', 1, 'COMPLETE', '/phone',
                    'session', 'now', 0, 0, 0, 0, '[]', '[]');
        INSERT INTO source_inventory(inventory_id, device_id, serial)
            VALUES ('source-snapshot', 'device', 'SERIAL-1');
        INSERT INTO inventory_snapshots
            (id, kind, schema_version, status, root, session_id, created_at,
             duration_s, total_bytes, file_count, directory_count,
             errors_json, warnings_json)
            VALUES ('backup-snapshot', 'backup', 1, 'COMPLETE',
                    'C:\\\\test\\\\backup', 'session', 'now', 0, 0, 0, 0, '[]', '[]');
        INSERT INTO backup_inventory(inventory_id, volume_identity)
            VALUES ('backup-snapshot', 'C-VOLUME');
        INSERT INTO change_plans
            (id, version, source_inventory_id, backup_inventory_id, created_at,
             status, hashing_mode, warning_json, estimated_copy_bytes,
             deletion_count, circuit_breaker_tripped, adoption_mode, session_id)
            VALUES ('plan', 1, 'source-snapshot', 'backup-snapshot', 'now',
                    'PROPOSAL', 'FAST', '[]', 0, 0, 0, 0, 'session');
        INSERT INTO plan_approvals
            (id, plan_id, plan_version, operation_ids_json, created_at)
            VALUES ('approval', 'plan', 1, '[]', 'now');
        INSERT INTO execution_runs
            (id, plan_id, plan_version, approval_id, session_id, outcome,
             started_at, completed_at, baseline_advanced, details_json)
            VALUES ('run', 'plan', 1, 'approval', 'session', 'FULLY_SUCCESSFUL',
                    'now', 'now', 1, '{}');
        INSERT INTO baseline_files
            (rel_path, size, mtime, sha256, verification, last_sync_id, updated_at)
            VALUES ('known.mp3', 4, 1, 'abcd', 'CONTENT_VERIFIED', 'run', 'now');
        INSERT INTO baseline_files
            (rel_path, size, mtime, sha256, verification, last_sync_id, updated_at)
            VALUES ('unknown.mp3', 5, 1, 'efgh', 'CONTENT_VERIFIED', 'missing', 'now');
    """)
    connection.commit()
    connection.close()

    with InventoryStore(path) as store:
        source_id = "source-snapshot"
        backup_id = "backup-snapshot"
        migrated = store.baseline_for_pair(source_id, backup_id)
        assert set(migrated) == {"known.mp3"}
        assert migrated["known.mp3"].sha256 == "abcd"
        unscoped = store.connection.execute(
            "SELECT rel_path, reason FROM unscoped_baseline_files").fetchall()
        assert len(unscoped) == 1
        assert unscoped[0]["rel_path"] == "unknown.mp3"
        assert "journal" in unscoped[0]["reason"]


def test_review_adoption_state_is_persisted_by_root_and_group(tmp_path):
    with InventoryStore(tmp_path / "state.sqlite3") as store:
        assert store.adoption_releases("G:\\My Playlist") == set()
        store.review_adoption("G:\\My Playlist", "Album", "released")
        assert store.adoption_releases("G:\\My Playlist") == {"Album"}
        store.review_adoption("G:\\My Playlist", "Album", "held")
        assert store.adoption_releases("G:\\My Playlist") == set()


def test_protected_folders_configuration_is_read_exactly(tmp_path):
    with InventoryStore(tmp_path / "state.sqlite3") as store:
        assert store.get_configuration("protected_folders") is None
        assert store.protected_folders() == []
        stored = json.dumps(["In the world of U1💙-Mp3"], ensure_ascii=False)
        with store.connection:
            store.connection.execute(
                "INSERT INTO configuration(key,value,updated_at) VALUES "
                "('protected_folders', ?, 'now')", (stored,))
        assert store.get_configuration("protected_folders") == stored
        assert store.protected_folders() == ["In the world of U1💙-Mp3"]


def test_analyze_count_protected_reports_exact_candidate_and_near_miss(tmp_path,
                                                                      monkeypatch,
                                                                      capsys):
    source_root = "/synthetic/phone"
    backup_root = "S:\\synthetic-backup"
    candidate = "In the world of U1💙-Mp3"
    actual = "In the world of U1💙"
    db = tmp_path / "state" / "state.sqlite3"
    report_path = tmp_path / "reports" / "count.json"
    monkeypatch.setattr(cli, "default_database_path", lambda: db)
    with InventoryStore(db) as store:
        session_id = store.new_session()
        store.save_inventory(
            "source", Inventory([
                FileEntry(actual, True),
                FileEntry(actual + "/song.mp3", False, 8, 1),
                FileEntry("Other/x.mp3", False, 2, 1),
            ], InventoryStatus.COMPLETE), source_root, session_id, serial="S1")
        store.save_inventory(
            "backup", Inventory([
                FileEntry(actual, True),
                FileEntry(actual + "/old.mp3", False, 10, 1),
                FileEntry("Other/y.mp3", False, 3, 1),
            ], InventoryStatus.COMPLETE), backup_root, session_id)
    assert cli.main([
        "analyze", "--source-root", source_root, "--backup-root", backup_root,
        "--count-protected", "--folder-name", candidate,
        "--json-out", str(report_path),
    ]) == 0
    data = json.loads(report_path.read_text(encoding="utf-8"))
    assert data["protected_folders"]["names"] == [candidate]
    assert data["protected_folders"]["items"][0]["present_on_phone"] is False
    assert data["protected_folders"]["items"][0]["present_on_backup"] is False
    assert data["protected_folders"]["non_protected_totals"]["backup"] == {
        "files": 2, "directories": 1, "total_bytes": 13,
    }
    assert data["near_miss_names"][candidate] == [actual]
    output = capsys.readouterr().out
    assert "configured_value_raw" in output
    assert "U+1F499" in output


def test_hash_cache_requires_exact_path_size_and_mtime(tmp_path):
    entry = FileEntry("Album/song.mp3", False, 4, 10)
    with InventoryStore(tmp_path / "state.sqlite3") as store:
        store.put_hash("backup", "G:\\My Playlist", entry, "a" * 64)
        assert store.get_hash("backup", "G:\\My Playlist", entry) == "a" * 64
        assert store.get_hash("backup", "G:\\My Playlist",
                              FileEntry(entry.rel_path, False, 5, 10)) is None
        assert store.get_hash("backup", "G:\\My Playlist",
                              FileEntry(entry.rel_path, False, 4, 11)) is None


def test_backup_cli_scan_is_read_only_and_persists_snapshot(tmp_path, capsys,
                                                           monkeypatch):
    backup = tmp_path / "synthetic-backup"
    backup.mkdir()
    (backup / "song.mp3").write_bytes(b"synthetic")
    before = _snap(backup)
    db = tmp_path / "state" / "state.sqlite3"
    monkeypatch.setattr(cli, "default_database_path", lambda: db)

    assert cli.main([
        "scan-backup", "--root", str(backup),
        "--source-root", str(tmp_path / "synthetic-phone"),
    ]) == 0
    with InventoryStore(db) as store:
        inventory_id = store.latest_inventory_id("backup", str(backup))
        assert inventory_id
        assert store.load_inventory(inventory_id).status is InventoryStatus.COMPLETE
    assert _snap(backup) == before
    assert not (backup / ".playlistsync-tmp").exists()
    assert not (backup / ".playlistsync-quarantine").exists()
    assert "COMPLETE" in capsys.readouterr().out


def test_preview_plan_persists_all_operations_unapproved(tmp_path):
    with InventoryStore(tmp_path / "state.sqlite3") as store:
        session_id = store.new_session()
        source_id = store.save_inventory(
            "source", Inventory([FileEntry("new.mp3", False, 3, 10)],
                                InventoryStatus.COMPLETE),
            "/phone/My Playlist", session_id, serial="S1")
        backup_id = store.save_inventory(
            "backup", Inventory([], InventoryStatus.COMPLETE),
            "G:\\My Playlist", session_id)
        plan = compare_inventories(
            store.load_inventory(source_id), store.load_inventory(backup_id),
            source_id, backup_id, session_id=session_id)
        store.save_plan(plan)
        record = store.get_plan(plan.id)
        assert record["version"] == 1
        assert record["session_id"] == session_id
        assert record["operations"][0]["approved"] == 0
        assert store.next_plan_version(source_id, backup_id) == 2


def test_compare_cli_writes_metadata_only_preview_outside_roots(tmp_path, capsys,
                                                                monkeypatch):
    source_root = tmp_path / "phone" / "My Playlist"
    backup_root = tmp_path / "backup" / "My Playlist"
    source_root.mkdir(parents=True)
    backup_root.mkdir(parents=True)
    db = tmp_path / "appdata" / "state.sqlite3"
    report_path = tmp_path / "reports" / "preview.json"
    csv_path = tmp_path / "reports" / "preview.csv"
    monkeypatch.setattr(cli, "default_database_path", lambda: db)
    with InventoryStore(db) as store:
        session_id = store.new_session()
        store.save_inventory(
            "source", Inventory([FileEntry("தமிழ்/new.mp3", False, 7, 100)],
                                InventoryStatus.COMPLETE),
            str(source_root), session_id, serial="S1")
        store.save_inventory(
            "backup", Inventory([], InventoryStatus.COMPLETE),
            str(backup_root), session_id)

    assert cli.main([
        "compare",
        "--source-root", str(source_root), "--backup-root", str(backup_root),
        "--json-out", str(report_path), "--csv-out", str(csv_path),
    ]) == 0
    import json
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["source_root"] == "My Playlist"
    assert report["backup_root"] == "My Playlist"
    assert report["operations"][0]["action"] == "COPY_NEW"
    assert report["operations"][0]["approved"] is False
    assert report["estimated_bytes_to_copy"] == 7
    assert "audio content" in report["content_policy"]
    assert "protected_folders" in report
    assert report["protected_folders"]["names"] == []
    assert report["protected_folders"]["non_protected_totals"]["phone"]["files"] == 1
    assert csv_path.exists()
    with csv_path.open(encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.DictReader(stream))
    protected_row = next(row for row in rows
                         if row["record_type"] == "protected_folders")
    protected_data = json.loads(protected_row["protected_folders_json"])
    assert protected_data["names"] == []
    assert any(row["record_type"] == "operation" for row in rows)
    assert "plan" in capsys.readouterr().out.lower()

    unsafe_report = db.parent / "reports" / "must-not-replace-db.json"
    assert cli.main([
        "compare",
        "--source-root", str(source_root), "--backup-root", str(backup_root),
        "--json-out", str(unsafe_report),
    ]) == 1
    assert not unsafe_report.exists()
