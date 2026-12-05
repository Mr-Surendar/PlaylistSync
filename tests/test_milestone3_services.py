from __future__ import annotations

import json
import threading

import pytest

from playlistsync.compare import Action, compare_inventories
from playlistsync.errors import DeviceDisconnected, IncompleteInventoryError, UnsafePath
from playlistsync.models import DeviceInfo, FileEntry, Inventory, InventoryStatus
from playlistsync.services import (ApprovalBlocked, IdentityStatus,
                                   PlaylistSyncService)
from playlistsync.store import InventoryStore


SOURCE_ROOT = "/synthetic/phone/My Playlist"


def _snapshot(root):
    return sorted(
        (str(path.relative_to(root)), path.stat().st_size, path.stat().st_mtime_ns)
        for path in root.rglob("*")
    )


def _create_saved_plan(db_path, backup_root):
    source = Inventory(
        [FileEntry("New/song.mp3", False, 6, 100)],
        InventoryStatus.COMPLETE)
    backup = Inventory(
        [FileEntry("Old/kept.mp3", False, 4, 100)],
        InventoryStatus.COMPLETE)
    with InventoryStore(db_path) as store:
        session_id = store.new_session()
        source_id = store.save_inventory(
            "source", source, SOURCE_ROOT, session_id, serial="SERIAL-1")
        backup_id = store.save_inventory(
            "backup", backup, str(backup_root), session_id,
            volume_identity="VOLUME-1")
        plan = compare_inventories(
            source, backup, source_id, backup_id, session_id=session_id)
        store.save_plan(plan)
        store.finish_session(session_id, plan.status)
    return plan


def _service(db_path, backup_root, identity=None):
    current = identity or IdentityStatus(
        "device", "SERIAL-1", True, "VOLUME-1")
    return PlaylistSyncService(
        SOURCE_ROOT, str(backup_root), "SERIAL-1",
        database_path=db_path, identity_provider=lambda _plan_id: current)


def test_approval_is_bound_to_plan_version_and_exact_operation_ids(tmp_path):
    backup = tmp_path / "backup"
    backup.mkdir()
    (backup / "kept.mp3").write_bytes(b"safe")
    before = _snapshot(backup)
    db_path = tmp_path / "state" / "state.sqlite3"
    plan = _create_saved_plan(db_path, backup)
    service = _service(db_path, backup)
    copy = next(op for op in plan.operations if op.action == Action.COPY_NEW.value)

    with pytest.raises(ApprovalBlocked, match="version"):
        service.approve(plan.id, plan.version + 1, [copy.id])

    approval_id = service.approve(plan.id, plan.version, [copy.id])
    assert approval_id
    with InventoryStore(db_path) as store:
        row = store.connection.execute(
            "SELECT plan_version, operation_ids_json FROM plan_approvals "
            "WHERE id = ?", (approval_id,)).fetchone()
        assert row["plan_version"] == plan.version
        assert json.loads(row["operation_ids_json"]) == [copy.id]
        saved = store.get_plan(plan.id)
        assert next(op for op in saved["operations"] if op["id"] == copy.id)["approved"]
    assert _snapshot(backup) == before


def test_latest_inventory_change_marks_plan_stale_and_blocks_approval(tmp_path):
    backup = tmp_path / "backup"
    backup.mkdir()
    db_path = tmp_path / "state.sqlite3"
    plan = _create_saved_plan(db_path, backup)
    service = _service(db_path, backup)
    with InventoryStore(db_path) as store:
        session_id = store.new_session()
        store.save_inventory(
            "backup", Inventory([FileEntry("Old/kept.mp3", False, 4, 101)],
                                InventoryStatus.COMPLETE),
            str(backup), session_id, volume_identity="VOLUME-1")
    freshness = service.validate_freshness(plan.id)
    assert not freshness.fresh
    assert freshness.stale_operation_ids
    copy = next(op for op in plan.operations if op.action == Action.COPY_NEW.value)
    with pytest.raises(ApprovalBlocked, match="stale"):
        service.approve(plan.id, plan.version, [copy.id])


def test_changed_destination_identity_invalidates_and_marks_plan_stale(tmp_path):
    backup = tmp_path / "backup"
    backup.mkdir()
    db_path = tmp_path / "state.sqlite3"
    plan = _create_saved_plan(db_path, backup)
    service = _service(
        db_path, backup,
        IdentityStatus("device", "SERIAL-1", True, "DIFFERENT-VOLUME"))
    freshness = service.validate_freshness(plan.id)
    assert not freshness.fresh
    assert any("volume identity changed" in reason for reason in freshness.reasons)
    assert len(freshness.stale_operation_ids) == len(plan.operations)
    copy = next(op for op in plan.operations if op.action == Action.COPY_NEW.value)
    with pytest.raises(ApprovalBlocked):
        service.approve(plan.id, plan.version, [copy.id])


def test_deletion_requires_a_separate_explicit_confirmation(tmp_path):
    backup = tmp_path / "backup"
    backup.mkdir()
    db_path = tmp_path / "state.sqlite3"
    plan = _create_saved_plan(db_path, backup)
    with InventoryStore(db_path) as store:
        source = Inventory([FileEntry("New/song.mp3", False, 6, 100)],
                           InventoryStatus.COMPLETE)
        old_backup = Inventory(
            [FileEntry("New/song.mp3", False, 6, 100),
             FileEntry("Old/gone.mp3", False, 4, 100)],
            InventoryStatus.COMPLETE)
        session_id = store.new_session()
        source_id = store.save_inventory(
            "source", source, SOURCE_ROOT, session_id, serial="SERIAL-1")
        backup_id = store.save_inventory(
            "backup", old_backup, str(backup), session_id,
            volume_identity="VOLUME-1")
        deletion_plan = compare_inventories(
            source, old_backup, source_id, backup_id,
            baseline={entry.rel_path: entry for entry in old_backup.files})
        store.save_plan(deletion_plan)
    service = _service(db_path, backup)
    deletion = next(op for op in deletion_plan.operations
                    if op.action == Action.QUARANTINE_DELETE.value)
    with pytest.raises(ApprovalBlocked, match="separate explicit confirmation"):
        service.approve(
            deletion_plan.id, deletion_plan.version, [deletion.id],
            confirm_deletions=False)
    assert service.approve(
        deletion_plan.id, deletion_plan.version, [deletion.id],
        confirm_deletions=True)


def test_cancelled_backup_scan_is_persisted_incomplete_without_mutation(tmp_path):
    backup = tmp_path / "backup"
    backup.mkdir()
    (backup / "song.mp3").write_bytes(b"synthetic")
    before = _snapshot(backup)
    cancel = threading.Event()
    cancel.set()
    service = PlaylistSyncService(
        SOURCE_ROOT, str(backup), "SERIAL-1",
        database_path=tmp_path / "appdata" / "state.sqlite3")

    with pytest.raises(IncompleteInventoryError, match="CANCELLED"):
        service.scan_backup(cancel, lambda _message: None)
    with InventoryStore(tmp_path / "appdata" / "state.sqlite3") as store:
        inventory_id = store.latest_inventory_id("backup", str(backup))
        assert store.inventory_metadata(inventory_id)["status"] == "CANCELLED"
    assert _snapshot(backup) == before


def test_disconnected_source_is_saved_as_incomplete_not_empty_complete(tmp_path):
    class UnauthorizedSource:
        def discover(self):
            return [DeviceInfo("SERIAL-1", "unauthorized")]

    service = PlaylistSyncService(
        SOURCE_ROOT, str(tmp_path / "backup"), "SERIAL-1",
        database_path=tmp_path / "appdata" / "state.sqlite3",
        source_factory=lambda _serial, _root, _adb: UnauthorizedSource())

    with pytest.raises(IncompleteInventoryError, match="SOURCE_DISCONNECTED"):
        service.scan_source(threading.Event(), lambda _message: None)
    with InventoryStore(tmp_path / "appdata" / "state.sqlite3") as store:
        inventory_id = store.latest_inventory_id("source", SOURCE_ROOT)
        inventory = store.load_inventory(inventory_id, require_complete=False)
        assert inventory.status is InventoryStatus.SOURCE_DISCONNECTED
        assert "unauthorized" in inventory.errors[0]


def test_disconnected_source_blocks_comparison_instead_of_appearing_deleted(tmp_path):
    backup = tmp_path / "backup"
    backup.mkdir()
    db_path = tmp_path / "appdata" / "state.sqlite3"
    _create_saved_plan(db_path, backup)

    class OfflineSource:
        def discover(self):
            return []

    service = PlaylistSyncService(
        SOURCE_ROOT, str(backup), "SERIAL-1", database_path=db_path,
        source_factory=lambda _serial, _root, _adb: OfflineSource())
    with pytest.raises(IncompleteInventoryError, match="SOURCE_DISCONNECTED"):
        service.scan_source(threading.Event(), lambda _message: None)
    with pytest.raises(IncompleteInventoryError, match="most recent.*incomplete"):
        service.compare_latest("FAST", threading.Event(), lambda _message: None)


def test_report_folder_rejects_backup_and_application_data_overlap(tmp_path):
    backup = tmp_path / "backup"
    backup.mkdir()
    db_path = tmp_path / "appdata" / "state.sqlite3"
    service = PlaylistSyncService(SOURCE_ROOT, str(backup), database_path=db_path)
    with pytest.raises(UnsafePath):
        service.validate_report_folder(str(backup))
    with pytest.raises(UnsafePath):
        service.validate_report_folder(str(db_path.parent))


def test_report_export_writes_only_to_validated_external_folder(tmp_path):
    backup = tmp_path / "backup"
    backup.mkdir()
    (backup / "kept.mp3").write_bytes(b"synthetic")
    before = _snapshot(backup)
    db_path = tmp_path / "appdata" / "state.sqlite3"
    plan = _create_saved_plan(db_path, backup)
    service = _service(db_path, backup)
    json_path, csv_path = service.export_reports(plan.id, str(tmp_path / "reports"))
    assert json_path.is_file()
    assert csv_path.is_file()
    report = json.loads(json_path.read_text(encoding="utf-8"))
    assert report["plan_id"] == plan.id
    assert report["content_policy"] == "No audio content is included."
    assert _snapshot(backup) == before
