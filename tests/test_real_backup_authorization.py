from __future__ import annotations

import os
import uuid
from dataclasses import replace
from pathlib import Path

import pytest

from playlistsync.compare import Action, HashingMode, compare_inventories
from playlistsync.dest import readonly_fs, writable_fs
from playlistsync.dest.writable_fs import WritableDestination
from playlistsync.errors import DestinationError
from playlistsync.execution import ExecutionEngine
from playlistsync.models import FileEntry, Inventory, InventoryStatus
from playlistsync.real_backup import (
    AUTHORIZATION_PHRASE,
    RealBackupAuthorizationManager,
)
from playlistsync.source.fake import FakeFile, FakeSource
from playlistsync.store import InventoryStore, StoreError

FAKE_REAL_VOLUME = "FAKE-REAL-BACKUP-VOLUME"
FAKE_OTHER_VOLUME = "FAKE-OTHER-VOLUME"
SIGNING_KEY = b"synthetic-only signing key for authorization tests"


def _real_world(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    source_files: dict[str, bytes],
    backup_files: dict[str, bytes] | None = None,
    *,
    now: list[float] | None = None,
    baseline_override: dict[str, FileEntry] | None = None,
):
    root = tmp_path / "fake-real-volume" / "My Playlist"
    volume_root = root.parent
    root.mkdir(parents=True)
    appdata = tmp_path / "appdata" / "PlaylistSync"
    appdata.mkdir(parents=True)
    reports = tmp_path / "reports"
    reports.mkdir()
    monkeypatch.setattr(writable_fs, "REAL_BACKUP_ROOT", root)
    monkeypatch.setattr(writable_fs, "REAL_BACKUP_VOLUME_ROOT", volume_root)
    monkeypatch.setattr(
        writable_fs, "protected_backup_volume_identity",
        lambda: FAKE_REAL_VOLUME)
    monkeypatch.setattr(
        writable_fs, "protected_backup_volume_identities",
        lambda: {FAKE_REAL_VOLUME})
    monkeypatch.setattr(
        writable_fs, "_managed_denied_roots",
        lambda: [
            writable_fs._resolved(root),
            writable_fs._resolved(volume_root),
            writable_fs._resolved(appdata),
            writable_fs._resolved(reports),
        ])

    def fake_identity(path: Path) -> str:
        resolved = Path(path).resolve(strict=False)
        if resolved == root or root in resolved.parents or resolved == volume_root:
            return FAKE_REAL_VOLUME
        return FAKE_OTHER_VOLUME

    monkeypatch.setattr(writable_fs, "volume_identity", fake_identity)
    monkeypatch.setattr(readonly_fs, "volume_identity", fake_identity)

    source_root = tmp_path / "phone"
    source = FakeSource(files={
        rel: FakeFile(content, 1_700_000_100)
        for rel, content in source_files.items()
    })
    backup_entries = []
    for rel, content in (backup_files or {}).items():
        path = root.joinpath(*rel.split("/"))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        os.utime(path, (1_700_000_000, 1_700_000_000))
        backup_entries.append(FileEntry(
            rel, False, len(content), int(path.stat().st_mtime)))

    source_inventory = source.enumerate()
    backup_inventory = Inventory(backup_entries, InventoryStatus.COMPLETE)
    store = InventoryStore(appdata / "state.sqlite3")
    session_id = store.new_session()
    source_id = store.save_inventory(
        "source", source_inventory, str(source_root), session_id,
        serial="FAKE0001", model="Synthetic")
    backup_id = store.save_inventory(
        "backup", backup_inventory, str(root), session_id,
        volume_identity=FAKE_REAL_VOLUME)
    baseline = baseline_override
    if baseline is None:
        baseline = {
            entry.rel_path: entry for entry in backup_entries
        } if backup_files else {}
    plan = compare_inventories(
        source_inventory, backup_inventory, source_id, backup_id,
        source_root=str(source_root), backup_root=str(root),
        session_id=session_id, baseline=baseline,
        hashing_mode=HashingMode.FAST, max_deletion_fraction=1.0,
        max_deletions=50)
    store.save_plan(plan)
    selected = [
        operation.id for operation in plan.operations
        if operation.action == Action.COPY_NEW.value
    ]
    approval_id = store.record_approval(
        plan.id, plan.version, selected, "FAKE0001", FAKE_REAL_VOLUME)
    clock_values = now if now is not None else [1_800_000_000.0]
    manager = RealBackupAuthorizationManager(
        store, signing_key=SIGNING_KEY, real_backup_root=root,
        clock=lambda: clock_values[0])
    return store, source, root, plan, selected, approval_id, manager, clock_values


def _authorize(manager, plan, operation_ids, volume=FAKE_REAL_VOLUME):
    answers = iter((plan.id, AUTHORIZATION_PHRASE))
    return manager.create(
        plan_id=plan.id,
        plan_version=plan.version,
        operation_ids=operation_ids,
        volume_identity=volume,
        input_fn=lambda _prompt: next(answers),
    )


def _writer(root: Path, authorization, manager):
    return WritableDestination(
        root, allowed_roots=[root],
        expected_volume_identity=authorization.volume_identity,
        real_backup_authorization=authorization,
        authorization_signature_verifier=manager.verify_signature,
        authorization_write_gate=manager.writer_is_authorized,
    )


def test_real_backup_without_authorization_remains_denied(tmp_path, monkeypatch):
    store, _, root, *_ = _real_world(
        tmp_path, monkeypatch, {"new.mp3": b"synthetic"})
    try:
        with pytest.raises(writable_fs.UnsafePath):
            WritableDestination(root, allowed_roots=[root])
    finally:
        store.close()


def test_real_backup_requires_exact_typed_plan_and_phrase(tmp_path, monkeypatch):
    store, _, _, plan, selected, _, manager, _ = _real_world(
        tmp_path, monkeypatch, {"new.mp3": b"synthetic"})
    try:
        with pytest.raises(StoreError, match="typed plan ID"):
            manager.create(
                plan_id=plan.id, plan_version=plan.version,
                operation_ids=selected, volume_identity=FAKE_REAL_VOLUME,
                input_fn=lambda _prompt: "wrong")
        with pytest.raises(StoreError, match="phrase"):
            answers = iter((plan.id, "apply"))
            manager.create(
                plan_id=plan.id, plan_version=plan.version,
                operation_ids=selected, volume_identity=FAKE_REAL_VOLUME,
                input_fn=lambda _prompt: next(answers))
        with pytest.raises(StoreError, match="version"):
            answers = iter((plan.id, AUTHORIZATION_PHRASE))
            manager.create(
                plan_id=plan.id, plan_version=plan.version + 1,
                operation_ids=selected, volume_identity=FAKE_REAL_VOLUME,
                input_fn=lambda _prompt: next(answers))
        with pytest.raises(StoreError, match="outside the plan"):
            _authorize(manager, plan, [*selected, "extra-operation-id"])
    finally:
        store.close()


def test_real_backup_authorization_rejects_wrong_volume_and_operation_types(
    tmp_path, monkeypatch
):
    store, _, _, plan, selected, _, manager, _ = _real_world(
        tmp_path, monkeypatch,
        {"new.mp3": b"new content with a distinct size",
         "updated.mp3": b"new version"},
        {"updated.mp3": b"old", "removed.mp3": b"old"})
    assert selected, [(op.classification, op.action, op.source_path,
                       op.backup_path) for op in plan.operations]
    try:
        with pytest.raises(DestinationError, match="volume identity"):
            _authorize(manager, plan, selected, volume="WRONG-VOLUME")
        operations = {op.id: op for op in plan.operations}
        update = next(op.id for op in plan.operations
                      if op.action == Action.UPDATE_FILE.value)
        deletion = next(op.id for op in plan.operations
                        if op.action == Action.QUARANTINE_DELETE.value)
        with pytest.raises(StoreError, match="not an eligible COPY_NEW"):
            _authorize(manager, plan, [update])
        with pytest.raises(StoreError, match="not an eligible COPY_NEW"):
            _authorize(manager, plan, [deletion])
        assert operations[update].action == Action.UPDATE_FILE.value
    finally:
        store.close()


def test_real_backup_authorization_rejects_held_adoption_items(
    tmp_path, monkeypatch
):
    store, _, _, plan, _, _, manager, _ = _real_world(
        tmp_path, monkeypatch, {}, {"held.mp3": b"backup only"},
        baseline_override={})
    held = next(
        op for op in plan.operations
        if op.classification == "BACKUP_ONLY_AT_ADOPTION")
    answers = iter((plan.id, AUTHORIZATION_PHRASE))
    try:
        with pytest.raises(StoreError, match="not an eligible COPY_NEW"):
            manager.create(
                plan_id=plan.id, plan_version=plan.version,
                operation_ids=[held.id], volume_identity=FAKE_REAL_VOLUME,
                input_fn=lambda _prompt: next(answers))
    finally:
        store.close()


def test_authorization_is_signed_and_binds_execution_fields(tmp_path, monkeypatch):
    store, _, root, plan, selected, approval, manager, _ = _real_world(
        tmp_path, monkeypatch, {"new.mp3": b"synthetic"})
    authorization = _authorize(manager, plan, selected)
    assert authorization.operation_ids == tuple(sorted(selected))
    assert authorization.operation_count == len(selected)
    assert authorization.total_bytes == sum(
        operation.size or 0 for operation in plan.operations
        if operation.action == Action.COPY_NEW.value)
    assert authorization.plan_fingerprint
    assert manager.load(authorization.id) == authorization
    tampered = replace(
        authorization,
        operation_ids=(*authorization.operation_ids, "extra-operation-id"))
    try:
        assert not manager.verify_signature(tampered)
        writer = _writer(root, authorization, manager)
        writer.real_backup_authorization = tampered
        with pytest.raises(writable_fs.UnsafePath):
            writer.validate()
        with pytest.raises(StoreError, match="does not match"):
            manager.consume(
                authorization.id, plan_id="wrong-plan",
                plan_version=plan.version, operation_ids=selected,
                backup_root=root, volume_identity=FAKE_REAL_VOLUME,
                source_serial="FAKE0001")
        with pytest.raises(StoreError, match="does not match"):
            manager.consume(
                authorization.id, plan_id=plan.id,
                plan_version=plan.version + 1, operation_ids=selected,
                backup_root=root, volume_identity=FAKE_REAL_VOLUME,
                source_serial="FAKE0001")
        with pytest.raises(StoreError, match="does not match"):
            manager.consume(
                authorization.id, plan_id=plan.id,
                plan_version=plan.version,
                operation_ids=[*selected, "extra-operation-id"],
                backup_root=root, volume_identity=FAKE_REAL_VOLUME,
                source_serial="FAKE0001")
        with pytest.raises(StoreError, match="does not match"):
            manager.consume(
                authorization.id, plan_id=plan.id,
                plan_version=plan.version, operation_ids=selected,
                backup_root=root, volume_identity="WRONG-VOLUME",
                source_serial="FAKE0001")
        with pytest.raises(StoreError, match="does not match"):
            manager.consume(
                authorization.id, plan_id=plan.id,
                plan_version=plan.version, operation_ids=selected,
                backup_root=root, volume_identity=FAKE_REAL_VOLUME,
                source_serial="OTHER-SERIAL")
        assert approval
    finally:
        store.close()


@pytest.mark.parametrize("mutation", ["added", "removed"])
def test_authorization_rejects_plan_operation_changes(
    tmp_path, monkeypatch, mutation
):
    store, _, root, plan, selected, _, manager, _ = _real_world(
        tmp_path, monkeypatch, {"new.mp3": b"synthetic"})
    authorization = _authorize(manager, plan, selected)
    with store.connection:
        if mutation == "added":
            store.connection.execute(
                """INSERT INTO planned_operations
                (id,plan_id,classification,action,verification,reason)
                VALUES (?,?, 'UNCHANGED_FILE','SKIP',
                        'CONTENT_UNVERIFIED','synthetic new operation')""",
                (str(uuid.uuid4()), plan.id))
        else:
            store.connection.execute(
                "DELETE FROM planned_operations WHERE id=?",
                (selected[0],))
    try:
        with pytest.raises(StoreError, match="plan changed after authorization"):
            manager.consume(
                authorization.id, plan_id=plan.id,
                plan_version=plan.version, operation_ids=selected,
                backup_root=root, volume_identity=FAKE_REAL_VOLUME,
                source_serial="FAKE0001")
        assert manager.load(authorization.id).status == "ISSUED"
    finally:
        store.close()


def test_expired_and_already_used_authorizations_are_rejected(tmp_path, monkeypatch):
    store, _, root, plan, selected, _, manager, clock = _real_world(
        tmp_path, monkeypatch, {"new.mp3": b"synthetic"})
    expired = _authorize(manager, plan, selected)
    clock[0] = expired.expires_at
    with pytest.raises(StoreError, match="expired"):
        manager.consume(
            expired.id, plan_id=plan.id, plan_version=plan.version,
            operation_ids=selected, backup_root=root,
            volume_identity=FAKE_REAL_VOLUME, source_serial="FAKE0001")
    assert [event["event"] for event in manager.events(expired.id)] == [
        "CREATED", "EXPIRED"]

    # A fresh plan is needed because the source/destination pair remains unchanged;
    # a distinct authorization ID can be issued against this same approved plan.
    clock[0] = 1_800_000_000.0
    used = _authorize(manager, plan, selected)
    manager.consume(
        used.id, plan_id=plan.id, plan_version=plan.version,
        operation_ids=selected, backup_root=root,
        volume_identity=FAKE_REAL_VOLUME, source_serial="FAKE0001")
    with pytest.raises(StoreError, match="not issued"):
        manager.consume(
            used.id, plan_id=plan.id, plan_version=plan.version,
            operation_ids=selected, backup_root=root,
            volume_identity=FAKE_REAL_VOLUME, source_serial="FAKE0001")
    store.close()


def test_correct_real_backup_authorization_writes_exactly_once(tmp_path, monkeypatch):
    store, source, root, plan, selected, approval, manager, _ = _real_world(
        tmp_path, monkeypatch, {"new.mp3": b"synthetic new"})
    authorization = _authorize(manager, plan, selected)
    destination = _writer(root, authorization, manager)
    engine = ExecutionEngine(
        store, source, destination,
        real_backup_authorization_manager=manager)
    try:
        result = engine.execute(
            plan.id, plan.version, approval,
            real_backup_authorization_id=authorization.id)
        assert result.state == "FULLY_SUCCESSFUL"
        assert (root / "new.mp3").read_bytes() == b"synthetic new"
        assert manager.load(authorization.id).status == "EXPIRED"
        assert [event["event"] for event in manager.events(authorization.id)] == [
            "CREATED", "USED", "EXPIRED"]
        assert [event["event"] for event in result.real_backup_authorization["events"]] == [
            "CREATED", "USED", "EXPIRED"]
        with pytest.raises(StoreError, match="already has an execution journal"):
            engine.execute(
                plan.id, plan.version, approval,
                real_backup_authorization_id=authorization.id)
    finally:
        store.close()


def test_real_backup_authorization_rejects_existing_file_without_overwrite(
    tmp_path, monkeypatch
):
    store, source, root, plan, selected, approval, manager, _ = _real_world(
        tmp_path, monkeypatch, {"new.mp3": b"source"})
    authorization = _authorize(manager, plan, selected)
    existing = root / "new.mp3"
    existing.write_bytes(b"do not overwrite")
    destination = _writer(root, authorization, manager)
    engine = ExecutionEngine(
        store, source, destination,
        real_backup_authorization_manager=manager)
    try:
        result = engine.execute(
            plan.id, plan.version, approval,
            real_backup_authorization_id=authorization.id)
        assert result.state == "FAILED"
        assert "paths differ" in result.failures[0]
        assert existing.read_bytes() == b"do not overwrite"
    finally:
        store.close()


def test_real_backup_rechecks_inventory_immediately_before_promotion(
    tmp_path, monkeypatch
):
    store, source, root, plan, selected, approval, manager, _ = _real_world(
        tmp_path, monkeypatch, {"new.mp3": b"source content"})
    authorization = _authorize(manager, plan, selected)
    original_open_read = source.open_read
    injected = False

    def mutate_during_stream(rel_path):
        nonlocal injected
        yield from original_open_read(rel_path)
        if not injected:
            injected = True
            (root / "unexpected.mp3").write_bytes(b"external change")

    source.open_read = mutate_during_stream
    destination = _writer(root, authorization, manager)
    engine = ExecutionEngine(
        store, source, destination,
        real_backup_authorization_manager=manager)
    try:
        result = engine.execute(
            plan.id, plan.version, approval,
            real_backup_authorization_id=authorization.id)
        assert result.state == "FAILED"
        assert "paths differ" in result.failures[0]
        assert not (root / "new.mp3").exists()
        assert (root / "unexpected.mp3").read_bytes() == b"external change"
        assert not list((root / ".playlistsync-tmp").glob("*.part"))
    finally:
        (root / "unexpected.mp3").unlink(missing_ok=True)
        store.close()


def test_real_backup_authorization_rejects_changed_identity_and_other_root(
    tmp_path, monkeypatch
):
    store, source, root, plan, selected, approval, manager, _ = _real_world(
        tmp_path, monkeypatch, {"new.mp3": b"source"})
    authorization = _authorize(manager, plan, selected)
    destination = _writer(root, authorization, manager)
    monkeypatch.setattr(
        writable_fs, "volume_identity", lambda _path: FAKE_OTHER_VOLUME)
    engine = ExecutionEngine(
        store, source, destination,
        real_backup_authorization_manager=manager)
    try:
        with pytest.raises(writable_fs.DestinationError, match="identity changed"):
            engine.execute(
                plan.id, plan.version, approval,
                real_backup_authorization_id=authorization.id)
        alias = root.parent / "alias"
        alias.mkdir()
        with pytest.raises(writable_fs.UnsafePath):
            WritableDestination(
                alias, allowed_roots=[alias],
                expected_volume_identity=FAKE_REAL_VOLUME,
                real_backup_authorization=authorization,
                authorization_signature_verifier=manager.verify_signature,
                authorization_write_gate=manager.writer_is_authorized)
    finally:
        store.close()


def test_general_denylist_stays_active_for_every_other_root(tmp_path, monkeypatch):
    store, _, root, plan, selected, _, manager, _ = _real_world(
        tmp_path, monkeypatch, {"new.mp3": b"source"})
    authorization = _authorize(manager, plan, selected)
    alias = root.parent / "alias"
    alias.mkdir()
    try:
        with pytest.raises(writable_fs.UnsafePath):
            WritableDestination(alias, allowed_roots=[alias])
        with pytest.raises(writable_fs.UnsafePath):
            WritableDestination(
                alias, allowed_roots=[alias],
                expected_volume_identity=FAKE_REAL_VOLUME,
                real_backup_authorization=authorization,
                authorization_signature_verifier=manager.verify_signature,
                authorization_write_gate=manager.writer_is_authorized)
        assert root == Path(authorization.backup_root)
    finally:
        store.close()
