from __future__ import annotations

import hashlib
import os
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest

from playlistsync.compare import Action, HashingMode, compare_inventories
from playlistsync.cli import _parser
from playlistsync.dest import writable_fs
from playlistsync.dest.writable_fs import WritableDestination
from playlistsync.errors import DestinationError, UnsafePath
from playlistsync.execution import CrashInjected, ExecutionEngine
from playlistsync.models import FileEntry, Inventory, InventoryStatus
from playlistsync.source.base import CHUNK_SIZE
from playlistsync.source.fake import FakeFile, FakeSource
from playlistsync.store import InventoryStore, StoreError

SYNTHETIC_VOLUME = "SYNTHETIC-TEST-VOLUME"


def test_cli_has_no_apply_or_execute_command():
    parser = _parser()
    commands = set(parser._subparsers._group_actions[0].choices)
    assert "apply" not in commands
    assert "execute" not in commands


def _configure_writer(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(
        writable_fs, "protected_backup_volume_identity", lambda: "REAL-BACKUP-VOLUME")
    monkeypatch.setattr(
        writable_fs, "protected_backup_volume_identities",
        lambda: {"REAL-BACKUP-VOLUME"})

    def identity(path: Path) -> str:
        if Path(path).name == "same-volume-alias":
            return "REAL-BACKUP-VOLUME"
        return SYNTHETIC_VOLUME

    monkeypatch.setattr(writable_fs, "volume_identity", identity)
    monkeypatch.setattr(
        writable_fs, "_managed_denied_roots",
        lambda: [
            tmp_path / "appdata" / "PlaylistSync",
            tmp_path / "reports",
            writable_fs._resolved(writable_fs.REAL_BACKUP_ROOT),
            writable_fs._resolved(writable_fs.REAL_BACKUP_VOLUME_ROOT),
        ])


def _world(
    tmp_path: Path,
    monkeypatch,
    source_files: dict[str, bytes],
    backup_files: dict[str, bytes] | None = None,
    *,
    action: str = Action.COPY_NEW.value,
    source_class=FakeSource,
    hashing: bool = False,
):
    _configure_writer(monkeypatch, tmp_path)
    backup_files = backup_files or {}
    source_root = tmp_path / "phone"
    backup_root = tmp_path / "backup"
    backup_root.mkdir(parents=True)
    source = source_class(files={
        rel: FakeFile(content, 1_700_000_100) for rel, content in source_files.items()
    })
    backup_entries = []
    for rel, content in backup_files.items():
        path = backup_root.joinpath(*rel.split("/"))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        os.utime(path, (1_700_000_000, 1_700_000_000))
        backup_entries.append(FileEntry(
            rel, False, len(content), int(path.stat().st_mtime)))
    source_inventory = source.enumerate()
    backup_inventory = Inventory(backup_entries, InventoryStatus.COMPLETE)
    store = InventoryStore(tmp_path / "appdata" / "PlaylistSync" / "state.sqlite3")
    session_id = store.new_session()
    source_id = store.save_inventory(
        "source", source_inventory, str(source_root), session_id,
        serial="FAKE0001", model="Synthetic")
    backup_id = store.save_inventory(
        "backup", backup_inventory, str(backup_root), session_id,
        volume_identity=SYNTHETIC_VOLUME)
    baseline = {}
    if action == Action.QUARANTINE_DELETE.value:
        first_backup = next(iter(backup_entries))
        baseline[first_backup.rel_path] = FileEntry(
            first_backup.rel_path, False, first_backup.size, first_backup.mtime)

    def hash_provider(kind: str, entry: FileEntry) -> str:
        if kind == "source":
            return source.source_hash(entry.rel_path)
        data = backup_root.joinpath(*entry.rel_path.split("/")).read_bytes()
        return hashlib.sha256(data).hexdigest()

    plan = compare_inventories(
        source_inventory, backup_inventory, source_id, backup_id,
        source_root=str(source_root), backup_root=str(backup_root),
        session_id=session_id, baseline=baseline,
        hashing_mode=HashingMode.TARGETED if hashing else HashingMode.FAST,
        hash_provider=hash_provider if hashing else None,
        max_deletion_fraction=1.0)
    store.save_plan(plan)
    selected = [op.id for op in plan.operations if op.action == action]
    assert selected, f"test setup did not produce action {action}"
    approval_id = store.record_approval(
        plan.id, plan.version, selected, "FAKE0001", SYNTHETIC_VOLUME)
    destination = WritableDestination(
        backup_root, allowed_roots=[backup_root],
        expected_volume_identity=SYNTHETIC_VOLUME)
    engine = ExecutionEngine(store, source, destination)
    return store, source, backup_root, plan, approval_id, selected, engine


def _snapshot(root: Path):
    return sorted(
        (path.relative_to(root).as_posix(), path.is_dir(),
         path.stat().st_size if path.is_file() else None,
         path.stat().st_mtime_ns)
        for path in root.rglob("*")
    )


def test_copy_new_streams_verifies_and_advances_baseline(tmp_path, monkeypatch):
    content = b"synthetic audio bytes"
    store, _, backup, plan, approval, _, engine = _world(
        tmp_path, monkeypatch, {"Album/new.mp3": content})
    try:
        result = engine.execute(
            plan.id, plan.version, approval,
            report_folder=tmp_path / "reports")
        target = backup / "Album" / "new.mp3"
        assert target.read_bytes() == content
        assert int(target.stat().st_mtime) == 1_700_000_100
        assert result.state == "FULLY_SUCCESSFUL"
        assert result.baseline_advanced
        assert store.baseline_for_pair(
            plan.source_inventory_id, plan.backup_inventory_id
        )["Album/new.mp3"].sha256 == hashlib.sha256(content).hexdigest()
        assert store.baseline_write_metadata_for_pair(
            plan.source_inventory_id, plan.backup_inventory_id
        )["Album/new.mp3"] == (
            "CONTENT_VERIFIED", len(content), 1_700_000_100)
        assert Path(result.json_report).is_file()
        assert Path(result.csv_report).is_file()
        assert not list((backup / ".playlistsync-tmp").glob("*.part"))
    finally:
        store.close()


def test_update_verifies_before_quarantining_old_file(tmp_path, monkeypatch):
    old, new = b"old version", b"new replacement"
    store, _, backup, plan, approval, _, engine = _world(
        tmp_path, monkeypatch, {"song.mp3": new}, {"song.mp3": old},
        action=Action.UPDATE_FILE.value, hashing=True)
    try:
        result = engine.execute(plan.id, plan.version, approval)
        assert result.state == "FULLY_SUCCESSFUL"
        assert (backup / "song.mp3").read_bytes() == new
        assert int((backup / "song.mp3").stat().st_mtime) == 1_700_000_100
        previous = list((backup / ".playlistsync-quarantine").rglob("song.mp3"))
        assert len(previous) == 1
        assert previous[0].read_bytes() == old
    finally:
        store.close()


def test_failed_stream_verification_keeps_update_original_untouched(tmp_path, monkeypatch):
    class TamperedSource(FakeSource):
        def open_read(self, rel_path):
            yield b"baad"

    old = b"old original"
    store, _, backup, plan, approval, _, engine = _world(
        tmp_path, monkeypatch, {"song.mp3": b"good"},
        {"song.mp3": old}, action=Action.UPDATE_FILE.value,
        source_class=TamperedSource, hashing=True)
    try:
        result = engine.execute(plan.id, plan.version, approval)
        assert result.state == "FAILED"
        assert (backup / "song.mp3").read_bytes() == old
        assert not list((backup / ".playlistsync-quarantine").rglob("*"))
    finally:
        store.close()


def test_stream_hash_mismatch_fails_without_final_file(tmp_path, monkeypatch):
    class TamperedSource(FakeSource):
        def open_read(self, rel_path):
            yield b"baad"

    store, _, backup, plan, approval, _, engine = _world(
        tmp_path, monkeypatch, {"new.mp3": b"good"})
    engine.source = TamperedSource(files={
        "new.mp3": FakeFile(b"good", 1_700_000_100)
    })
    engine.source.open_read = TamperedSource.open_read.__get__(engine.source)
    try:
        result = engine.execute(plan.id, plan.version, approval)
        assert result.state == "FAILED"
        assert not (backup / "new.mp3").exists()
    finally:
        store.close()


@pytest.mark.parametrize(
    ("source_files", "backup_files", "action", "source_path", "backup_path"),
    [
        ({"Album/new.mp3": b"same"}, {"Album/old.mp3": b"same"},
         Action.RENAME_FILE.value, "Album/new.mp3", "Album/old.mp3"),
        ({"New/new.mp3": b"same"}, {"Old/old.mp3": b"same"},
         Action.MOVE_FILE.value, "New/new.mp3", "Old/old.mp3"),
    ],
)
def test_hash_verified_rename_and_move(
    tmp_path, monkeypatch, source_files, backup_files, action, source_path, backup_path
):
    store, _, backup, plan, approval, _, engine = _world(
        tmp_path, monkeypatch, source_files, backup_files,
        action=action, hashing=True)
    try:
        result = engine.execute(plan.id, plan.version, approval)
        assert result.state == "FULLY_SUCCESSFUL"
        assert (backup / source_path).read_bytes() == b"same"
        assert not (backup / backup_path).exists()
    finally:
        store.close()


def test_quarantine_delete_and_restore_round_trip(tmp_path, monkeypatch):
    store, _, backup, plan, approval, _, engine = _world(
        tmp_path, monkeypatch, {"keep.mp3": b"keep"},
        {"old.mp3": b"hold me"}, action=Action.QUARANTINE_DELETE.value)
    try:
        result = engine.execute(plan.id, plan.version, approval)
        assert result.state == "FULLY_SUCCESSFUL"
        assert not (backup / "old.mp3").exists()
        restored = engine.restore_quarantine(result.operations[0].operation_id)
        assert restored.read_bytes() == b"hold me"
    finally:
        store.close()


def test_unapproved_operation_cannot_change_destination(tmp_path, monkeypatch):
    store, _, backup, plan, _, _, engine = _world(
        tmp_path, monkeypatch, {"new.mp3": b"synthetic"})
    before = _snapshot(backup)
    try:
        with pytest.raises(StoreError, match="approval does not match"):
            engine.execute(plan.id, plan.version, "not-an-approval")
        assert _snapshot(backup) == before
    finally:
        store.close()


def test_stale_approved_inventory_is_rejected(tmp_path, monkeypatch):
    store, _, _, plan, approval, _, engine = _world(
        tmp_path, monkeypatch, {"new.mp3": b"synthetic"})
    try:
        session_id = store.new_session()
        store.save_inventory(
            "source", Inventory([FileEntry("changed.mp3", False, 1, 1)],
                                InventoryStatus.COMPLETE),
            str(tmp_path / "phone"), session_id, serial="FAKE0001")
        with pytest.raises(StoreError, match="inventories changed"):
            engine.execute(plan.id, plan.version, approval)
    finally:
        store.close()


def test_changed_destination_identity_blocks_execution(tmp_path, monkeypatch):
    store, _, _, plan, approval, _, engine = _world(
        tmp_path, monkeypatch, {"new.mp3": b"synthetic"})
    monkeypatch.setattr(writable_fs, "volume_identity", lambda _path: "OTHER-VOLUME")
    try:
        with pytest.raises(DestinationError, match="identity changed"):
            engine.execute(plan.id, plan.version, approval)
    finally:
        store.close()


def test_destination_root_must_match_approved_inventory(tmp_path, monkeypatch):
    store, _, _, plan, approval, _, engine = _world(
        tmp_path, monkeypatch, {"new.mp3": b"synthetic"})
    other = tmp_path / "other-allowed-root"
    other.mkdir()
    engine.destination = WritableDestination(
        other, allowed_roots=[other], expected_volume_identity=SYNTHETIC_VOLUME)
    engine.destination.add_denied_roots([store.path.parent])
    try:
        with pytest.raises(DestinationError, match="destination root"):
            engine.execute(plan.id, plan.version, approval)
        assert not (other / "new.mp3").exists()
    finally:
        store.close()


def test_missing_destination_blocks_execution_before_mutation(tmp_path, monkeypatch):
    store, _, backup, plan, approval, _, engine = _world(
        tmp_path, monkeypatch, {"new.mp3": b"synthetic"})
    backup.rmdir()
    try:
        with pytest.raises(DestinationError, match="missing or not a directory"):
            engine.execute(plan.id, plan.version, approval)
        assert not backup.exists()
    finally:
        store.close()


def test_expected_source_metadata_change_blocks_execution(tmp_path, monkeypatch):
    store, source, backup, plan, approval, _, engine = _world(
        tmp_path, monkeypatch, {"new.mp3": b"synthetic"})
    source.files["new.mp3"] = FakeFile(b"changed content", 1_700_000_100)
    try:
        result = engine.execute(plan.id, plan.version, approval)
        assert result.state == "FAILED"
        assert not (backup / "new.mp3").exists()
        assert "source size changed" in result.failures[0]
    finally:
        store.close()


def test_unsupported_source_hash_is_explicit_and_does_not_advance_baseline(
    tmp_path, monkeypatch
):
    store, _, backup, plan, approval, _, engine = _world(
        tmp_path, monkeypatch, {"new.mp3": b"synthetic"})
    engine.source.supports_hash = False
    try:
        result = engine.execute(plan.id, plan.version, approval)
        assert result.state == "PARTIALLY_SUCCESSFUL"
        assert result.operations[0].verification == "CONTENT_UNVERIFIED"
        assert not result.baseline_advanced
        assert (backup / "new.mp3").read_bytes() == b"synthetic"
        assert result.warnings
    finally:
        store.close()


def test_no_deletion_executes_without_its_own_approval(tmp_path, monkeypatch):
    store, _, backup, plan, _, _, engine = _world(
        tmp_path, monkeypatch, {"keep.mp3": b"keep"},
        {"old.mp3": b"hold me"}, action=Action.QUARANTINE_DELETE.value)
    before = _snapshot(backup)
    try:
        with pytest.raises(StoreError, match="approval does not match"):
            engine.execute(plan.id, plan.version, "missing-deletion-approval")
        assert _snapshot(backup) == before
    finally:
        store.close()


def test_locked_destination_promotion_restores_previous_update(tmp_path, monkeypatch):
    old, new = b"old version", b"new replacement"
    store, _, backup, plan, approval, _, engine = _world(
        tmp_path, monkeypatch, {"song.mp3": new}, {"song.mp3": old},
        action=Action.UPDATE_FILE.value, hashing=True)
    original_replace = os.replace
    failed = False

    def lock_final_once(source, target):
        nonlocal failed
        if str(target).endswith("song.mp3") and ".playlistsync-tmp" in str(source):
            failed = True
            raise PermissionError("synthetic locked destination")
        return original_replace(source, target)

    monkeypatch.setattr("playlistsync.execution.os.replace", lock_final_once)
    try:
        result = engine.execute(plan.id, plan.version, approval)
        assert result.state == "FAILED"
        assert failed
        assert (backup / "song.mp3").read_bytes() == old
        assert not list((backup / ".playlistsync-quarantine").rglob("song.mp3"))
    finally:
        store.close()


def test_insufficient_space_and_cancel_leave_no_final_file(tmp_path, monkeypatch):
    store, _, backup, plan, approval, _, engine = _world(
        tmp_path, monkeypatch, {"new.mp3": b"synthetic"})
    engine.disk_usage = lambda _path: SimpleNamespace(free=0)
    try:
        result = engine.execute(plan.id, plan.version, approval)
        assert result.state == "FAILED"
        assert not (backup / "new.mp3").exists()
    finally:
        store.close()

    store, source, backup, plan, approval, _, engine = _world(
        tmp_path / "cancel", monkeypatch,
        {"large.mp3": b"x" * (CHUNK_SIZE * 2)})
    cancel = Event()
    try:
        result = engine.execute(
            plan.id, plan.version, approval, cancel=cancel,
            progress=lambda update: cancel.set() if update.bytes_completed else None)
        assert result.state == "CANCELLED"
        assert result.operations[0].bytes_written == CHUNK_SIZE
        assert not (backup / "large.mp3").exists()
        assert not list((backup / ".playlistsync-tmp").glob("*.part"))
    finally:
        store.close()


def test_source_disconnect_mid_copy_stops_run(tmp_path, monkeypatch):
    class DisconnectDuringStream(FakeSource):
        def open_read(self, rel_path):
            data = self._get(rel_path).content
            yield data[:CHUNK_SIZE]
            self.connected = False
            yield data[CHUNK_SIZE:]

    store, _, backup, plan, approval, _, engine = _world(
        tmp_path, monkeypatch, {"large.mp3": b"x" * (CHUNK_SIZE * 2)},
        source_class=DisconnectDuringStream)
    try:
        result = engine.execute(plan.id, plan.version, approval)
        assert result.state == "FAILED"
        assert "disconnected" in result.failures[0]
        assert not (backup / "large.mp3").exists()
    finally:
        store.close()


@pytest.mark.parametrize(
    "crash_state", ["PLANNED", "STARTED", "TEMP_WRITTEN", "VERIFIED", "COMMITTED"])
def test_recovery_cleans_only_journal_owned_temps_and_never_replays(
    tmp_path, monkeypatch, crash_state
):
    store, _, backup, plan, approval, _, engine = _world(
        tmp_path, monkeypatch, {"new.mp3": b"synthetic"})

    def crash(_operation_id, state):
        if state == crash_state:
            raise CrashInjected(state)

    engine.crash_hook = crash
    try:
        with pytest.raises(CrashInjected):
            engine.execute(plan.id, plan.version, approval)
        recovery = engine.recover()
        assert recovery["automatic_replay"] is False
        if crash_state in {"TEMP_WRITTEN", "VERIFIED"}:
            assert recovery["temporary_files_removed"]
            assert not (backup / "new.mp3").exists()
        if crash_state == "COMMITTED":
            assert (backup / "new.mp3").read_bytes() == b"synthetic"
        if crash_state == "COMMITTED":
            assert recovery["inspection_required"] == []
        else:
            assert len(recovery["inspection_required"]) == 1
    finally:
        store.close()


def test_recovery_leaves_unjournalled_temp_alone(tmp_path, monkeypatch):
    store, _, backup, _, _, _, engine = _world(
        tmp_path, monkeypatch, {"new.mp3": b"synthetic"})
    temp = engine.destination.internal_path(
        ".playlistsync-tmp", "not-a-journalled-operation.part")
    engine.destination.ensure_parent(temp)
    temp.write_bytes(b"unowned")
    try:
        result = engine.recover()
        assert result["temporary_files_removed"] == []
        assert temp.read_bytes() == b"unowned"
    finally:
        store.close()


def test_writable_destination_requires_allowlist_and_rejects_protected_roots(
    tmp_path, monkeypatch
):
    _configure_writer(monkeypatch, tmp_path)
    root = tmp_path / "backup"
    root.mkdir()
    with pytest.raises(UnsafePath, match="allowlist"):
        WritableDestination(root, allowed_roots=[]).validate()

    with pytest.raises(UnsafePath):
        WritableDestination(
            writable_fs.REAL_BACKUP_ROOT,
            allowed_roots=[writable_fs.REAL_BACKUP_ROOT])

    alias = tmp_path / "same-volume-alias"
    alias.mkdir()
    with pytest.raises(UnsafePath, match="protected real-backup volume"):
        WritableDestination(alias, allowed_roots=[alias])

    appdata = tmp_path / "appdata" / "PlaylistSync"
    appdata.mkdir(parents=True)
    with pytest.raises(UnsafePath, match="denied application/media root"):
        WritableDestination(appdata, allowed_roots=[appdata])

    reports = tmp_path / "reports"
    reports.mkdir()
    with pytest.raises(UnsafePath, match="denied application/media root"):
        WritableDestination(reports, allowed_roots=[reports])

    if os.name == "nt":
        drive_root = Path(os.environ.get("SystemDrive", "C:") + "\\")
        with pytest.raises(UnsafePath, match="drive roots"):
            WritableDestination(drive_root, allowed_roots=[drive_root])


@pytest.mark.skipif(os.name != "nt", reason="Windows volume identity is required")
def test_saved_backup_volume_identity_blocks_an_alias_on_another_letter(
    tmp_path, monkeypatch
):
    profile = tmp_path / "synthetic-profile"
    monkeypatch.setenv("APPDATA", str(profile))
    database = profile / "PlaylistSync" / "playlistsync.sqlite3"
    store = InventoryStore(database)
    session_id = store.new_session()
    store.save_inventory(
        "backup", Inventory(status=InventoryStatus.COMPLETE),
        str(writable_fs.REAL_BACKUP_ROOT), session_id,
        volume_identity="SAVED-REAL-BACKUP")
    store.close()
    monkeypatch.setattr(
        writable_fs, "protected_backup_volume_identity", lambda: "CURRENT-G-VOLUME")
    identities = writable_fs.protected_backup_volume_identities()
    assert identities == {"CURRENT-G-VOLUME", "SAVED-REAL-BACKUP"}

    alias = tmp_path / "renumbered-backup-volume"
    alias.mkdir()
    monkeypatch.setattr(writable_fs, "volume_identity", lambda _path: "SAVED-REAL-BACKUP")
    with pytest.raises(UnsafePath, match="protected real-backup volume"):
        WritableDestination(alias, allowed_roots=[alias])


def test_path_traversal_and_internal_music_paths_are_rejected(tmp_path, monkeypatch):
    _configure_writer(monkeypatch, tmp_path)
    root = tmp_path / "backup"
    root.mkdir()
    writer = WritableDestination(root, allowed_roots=[root])
    with pytest.raises(UnsafePath):
        writer.music_path("../escape.mp3")
    with pytest.raises(UnsafePath, match="internal folders"):
        writer.music_path(".playlistsync-tmp/hidden.part")
    with pytest.raises(UnsafePath, match="internal folders"):
        writer.music_path("Album/.playlistsync-quarantine/hidden.mp3")


def test_baseline_does_not_advance_after_partial_failure(tmp_path, monkeypatch):
    store, _, backup, plan, approval, selected, engine = _world(
        tmp_path, monkeypatch,
        {"first.mp3": b"new first", "second.mp3": b"new second"})
    with store.connection:
        store.connection.execute(
            """INSERT INTO baseline_files
            (source_identity, source_root, destination_root,
             destination_volume_identity, rel_path, size, mtime, sha256,
             verification, updated_at)
            VALUES ('FAKE0001', ?, ?, ?, 'sentinel.mp3', 8, 1, 'old',
                    'CONTENT_UNVERIFIED', 'earlier')""",
            (store._normalize_scope_root(str(tmp_path / "phone")),
             store._normalize_scope_root(str(backup)), SYNTHETIC_VOLUME))
    baseline_before = store.baseline_for_pair(
        plan.source_inventory_id, plan.backup_inventory_id)
    original_replace = os.replace
    call_count = 0

    def fail_second_replace(source, target):
        nonlocal call_count
        if str(target).endswith("second.mp3"):
            raise PermissionError("synthetic locked target")
        call_count += 1
        return original_replace(source, target)

    monkeypatch.setattr("playlistsync.execution.os.replace", fail_second_replace)
    try:
        result = engine.execute(plan.id, plan.version, approval)
        assert result.state == "PARTIALLY_SUCCESSFUL"
        assert not result.baseline_advanced
        assert store.baseline_for_pair(
            plan.source_inventory_id, plan.backup_inventory_id) == baseline_before
        assert call_count == 1
    finally:
        store.close()
