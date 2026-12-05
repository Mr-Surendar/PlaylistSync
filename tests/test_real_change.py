from __future__ import annotations

import io
import os
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from playlistsync import cli
from playlistsync.compare import Action, HashingMode, compare_inventories
from playlistsync.dest import readonly_fs, writable_fs
from playlistsync.dest.base import DestinationStatus
from playlistsync.dest.readonly_fs import ReadOnlyDestination
from playlistsync.dest.writable_fs import WritableDestination
from playlistsync.errors import DestinationError
from playlistsync.execution import ExecutionEngine
from playlistsync.models import DeviceInfo
from playlistsync.real_backup import (
    AUTHORIZATION_PHRASE,
    MAX_REAL_CHANGE_COUNT,
    RealChangeAuthorizationManager,
)
from playlistsync.real_change import (
    MINIMUM_FREE_SPACE_MARGIN,
    RealChangePreflightError,
    RealChangeRunner,
)
from playlistsync.source.fake import FakeFile, FakeSource
from playlistsync.store import InventoryStore, StoreError

FAKE_VOLUME = "FAKE-REAL-CHANGE-VOLUME"
FAKE_OTHER_VOLUME = "FAKE-OTHER-VOLUME"
FAKE_SERIAL = "FAKE0001"
SOURCE_ROOT = "/storage/F002-EAF4/My Playlist"
UPDATE_PATH = "Albums/updated.flac"
DELETE_PATH = "Albums/removed.mp3"
SIGNING_KEY = b"synthetic-only real-change authorization signing key"


class SyntheticSource(FakeSource):
    def discover(self):
        state = "device" if self.connected else "offline"
        return [DeviceInfo(FAKE_SERIAL, state, "Synthetic phone")]

    def probe(self):
        return self.capabilities()


class SyntheticReadOnlyDestination(ReadOnlyDestination):
    def validate(self):
        if not self.root.exists() or not self.root.is_dir():
            return DestinationStatus(
                False, str(self.root), ["destination missing"], None)
        return DestinationStatus(True, str(self.root), [], FAKE_VOLUME)


def _snapshot(root: Path):
    return sorted(
        (path.relative_to(root).as_posix(), path.is_dir(),
         path.stat().st_size if path.is_file() else None,
         int(path.stat().st_mtime))
        for path in root.rglob("*"))


def _world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    root = tmp_path / "fake-real-volume" / "My Playlist"
    volume_root = root.parent
    root.mkdir(parents=True)
    appdata = tmp_path / "appdata" / "PlaylistSync"
    appdata.mkdir(parents=True)
    reports = tmp_path / "reports"
    reports.mkdir()
    monkeypatch.setattr(writable_fs, "REAL_BACKUP_ROOT", root)
    monkeypatch.setattr(writable_fs, "REAL_BACKUP_VOLUME_ROOT", volume_root)
    monkeypatch.setattr(writable_fs, "_managed_denied_roots", lambda: [
        root.resolve(), volume_root.resolve(), appdata.resolve(), reports.resolve()])
    monkeypatch.setattr(
        writable_fs, "protected_backup_volume_identity", lambda: FAKE_VOLUME)
    monkeypatch.setattr(
        writable_fs, "protected_backup_volume_identities", lambda: {FAKE_VOLUME})

    def identity(path: Path) -> str:
        resolved = Path(path).resolve(strict=False)
        return (FAKE_VOLUME if resolved == root.resolve()
                or root.resolve() in resolved.parents
                or resolved == volume_root.resolve()
                else FAKE_OTHER_VOLUME)

    monkeypatch.setattr(writable_fs, "volume_identity", identity)
    monkeypatch.setattr(readonly_fs, "volume_identity", identity)

    source = SyntheticSource(files={
        UPDATE_PATH: FakeFile(b"new phone version", 1_700_000_100),
        "Albums/unchanged.mp3": FakeFile(b"unchanged phone file", 1_700_000_101),
    })
    update = root / UPDATE_PATH
    delete = root / DELETE_PATH
    update.parent.mkdir(parents=True, exist_ok=True)
    update.write_bytes(b"old backup version")
    delete.write_bytes(b"retained backup only")
    for path in (update, delete):
        os.utime(path, (1_700_000_000, 1_700_000_000))

    source_inventory = source.enumerate()
    backup_inventory = SyntheticReadOnlyDestination(root).enumerate()
    store = InventoryStore(appdata / "state.sqlite3")
    session_id = store.new_session()
    source_id = store.save_inventory(
        "source", source_inventory, SOURCE_ROOT, session_id,
        serial=FAKE_SERIAL, model="Synthetic")
    backup_id = store.save_inventory(
        "backup", backup_inventory, str(root), session_id,
        volume_identity=FAKE_VOLUME)
    baseline = {
        entry.rel_path: entry for entry in backup_inventory.files
    }
    plan = compare_inventories(
        source_inventory, backup_inventory, source_id, backup_id,
        source_root=SOURCE_ROOT, backup_root=str(root),
        session_id=session_id, baseline=baseline,
        hashing_mode=HashingMode.FAST, max_deletion_fraction=1.0,
        max_deletions=MAX_REAL_CHANGE_COUNT)
    store.save_plan(plan)
    delete_entry = next(
        entry for entry in backup_inventory.files if entry.rel_path == DELETE_PATH)
    with store.connection:
        store.connection.execute(
            """UPDATE change_plans SET adoption_mode=0 WHERE id=?""",
            (plan.id,))
        store.connection.execute(
            """INSERT INTO planned_operations
            (id,plan_id,classification,action,source_path,backup_path,size,
             verification,reason,backup_mtime,backup_size)
            VALUES (?,?,'MISSING_FROM_SOURCE','QUARANTINE_DELETE',NULL,?,?,
                    'CONTENT_UNVERIFIED','synthetic selected quarantine',
                    ?,?)""",
            (str(uuid.uuid4()), plan.id, DELETE_PATH, delete_entry.size,
             delete_entry.mtime, delete_entry.size))
    manager_refs = []

    def manager_factory(store_arg, **kwargs):
        manager = RealChangeAuthorizationManager(
            store_arg, signing_key=SIGNING_KEY, **kwargs)
        manager_refs.append(manager)
        return manager

    output = io.StringIO()
    runner = RealChangeRunner(
        store, source_root=SOURCE_ROOT, serial=FAKE_SERIAL,
        backup_root=root,
        source_factory=lambda _serial, _root, _adb: source,
        readonly_factory=SyntheticReadOnlyDestination,
        volume_identity_provider=lambda _path: FAKE_VOLUME,
        disk_usage=lambda _path: SimpleNamespace(
            free=MINIMUM_FREE_SPACE_MARGIN + 1_000_000),
        input_fn=lambda _prompt: "",
        output=output, report_folder=reports,
        writer_factory=WritableDestination,
        engine_factory=ExecutionEngine,
        authorization_manager_factory=manager_factory,
    )
    return {
        "root": root, "reports": reports, "store": store, "source": source,
        "plan": plan, "runner": runner, "output": output,
        "manager_refs": manager_refs, "update_path": update,
        "delete_path": delete,
    }


def _answers(world, values):
    pending = iter(values)
    prompts = []

    def answer(prompt):
        prompts.append(prompt)
        return next(pending)

    world["runner"].input_fn = answer
    world["prompts"] = prompts


def _candidate_number(world, action: str) -> int:
    summary, *_ = world["runner"].preflight(world["plan"].id)
    return next(
        int(item["number"]) for item in summary.candidates
        if item["action"] == action)


def _record_counts(store: InventoryStore) -> dict[str, int]:
    tables = ("plan_approvals", "real_backup_authorizations",
              "operation_journal", "execution_runs")
    return {
        table: int(store.connection.execute(
            f"SELECT COUNT(*) FROM {table}").fetchone()[0])
        for table in tables
    }


def test_real_change_cli_scope_and_dry_run_are_read_only(tmp_path, monkeypatch):
    world = _world(tmp_path, monkeypatch)
    try:
        before_tree = _snapshot(world["root"])
        before_db = _record_counts(world["store"])
        assert world["runner"].run(world["plan"].id, dry_run=True) is None
        assert _snapshot(world["root"]) == before_tree
        assert _record_counts(world["store"]) == before_db
        assert not list(world["reports"].iterdir())
        command = cli._parser()._subparsers._group_actions[0].choices["real-change"]
        options = {
            option for action in command._actions for option in action.option_strings
        }
        assert options == {"-h", "--help", "--plan", "--dry-run"}
        with pytest.raises(SystemExit):
            cli._parser().parse_args([
                "real-change", "--plan", world["plan"].id, "--include-copies"])
    finally:
        world["store"].close()


def test_no_selection_is_default_and_writes_nothing(tmp_path, monkeypatch):
    world = _world(tmp_path, monkeypatch)
    _answers(world, [""])
    try:
        before_tree = _snapshot(world["root"])
        before_db = _record_counts(world["store"])
        assert world["runner"].run(world["plan"].id) is None
        assert _snapshot(world["root"]) == before_tree
        assert _record_counts(world["store"]) == before_db
        assert "nothing was approved or written" in world["output"].getvalue()
    finally:
        world["store"].close()


def test_selected_update_retains_old_version_and_leaves_delete_unselected(
    tmp_path, monkeypatch
):
    world = _world(tmp_path, monkeypatch)
    update_number = _candidate_number(world, Action.UPDATE_FILE.value)
    _answers(world, [
        str(update_number), world["plan"].id, AUTHORIZATION_PHRASE,
    ])
    try:
        outcome = world["runner"].run(world["plan"].id)
        assert outcome is not None and outcome.verdict == "PASS", outcome.reasons
        assert world["update_path"].read_bytes() == b"new phone version"
        assert world["delete_path"].read_bytes() == b"retained backup only"
        authorization = outcome.execution["real_backup_authorization"]
        assert authorization["scope"] == "UPDATE_QUARANTINE"
        assert authorization["operation_count"] == 1
        assert authorization["operation_ids"] == outcome.preflight[
            "selected_operation_ids"]
        assert outcome.verification["authorization_status"] == "EXPIRED"
        assert outcome.verification["updated_hashes"][0]["matches"]
        previous = world["root"] / ".playlistsync-quarantine" / "previous"
        retained = list(previous.rglob("updated.flac"))
        assert len(retained) == 1
        assert retained[0].read_bytes() == b"old backup version"
        assert outcome.execution["operations"][0]["action"] == Action.UPDATE_FILE.value
        assert Path(outcome.json_report).is_file()
        assert Path(outcome.csv_report).is_file()
        with pytest.raises(StoreError, match="not issued"):
            world["manager_refs"][0].consume(
                authorization["id"], plan_id=world["plan"].id,
                plan_version=world["plan"].version,
                operation_ids=authorization["operation_ids"],
                backup_root=world["root"], volume_identity=FAKE_VOLUME,
                source_serial=FAKE_SERIAL)
    finally:
        world["store"].close()


def test_selected_quarantine_requires_second_confirmation_and_never_deletes(
    tmp_path, monkeypatch
):
    world = _world(tmp_path, monkeypatch)
    delete_number = _candidate_number(world, Action.QUARANTINE_DELETE.value)
    _answers(world, [
        str(delete_number), world["plan"].id, AUTHORIZATION_PHRASE,
        "wrong quarantine phrase",
    ])
    try:
        before_tree = _snapshot(world["root"])
        before_db = _record_counts(world["store"])
        with pytest.raises(RealChangePreflightError, match="quarantine confirmation"):
            world["runner"].run(world["plan"].id)
        assert _snapshot(world["root"]) == before_tree
        assert _record_counts(world["store"]) == before_db
        assert world["delete_path"].read_bytes() == b"retained backup only"
    finally:
        world["store"].close()


def test_selected_quarantine_is_retained_and_unselected_update_is_untouched(
    tmp_path, monkeypatch
):
    world = _world(tmp_path, monkeypatch)
    delete_number = _candidate_number(world, Action.QUARANTINE_DELETE.value)
    _answers(world, [
        str(delete_number), world["plan"].id, AUTHORIZATION_PHRASE,
        "QUARANTINE 1 FILES",
    ])
    try:
        outcome = world["runner"].run(world["plan"].id)
        assert outcome is not None and outcome.verdict == "PASS", outcome.reasons
        assert not world["delete_path"].exists()
        assert world["update_path"].read_bytes() == b"old backup version"
        assert len(outcome.execution["operations"]) == 1
        assert outcome.execution["operations"][0]["action"] == (
            Action.QUARANTINE_DELETE.value)
        assert outcome.verification["removed_files"] == [DELETE_PATH]
        assert len(outcome.verification["quarantine_files"]) == 1
    finally:
        world["store"].close()


def test_quarantine_operation_can_be_restored_by_operation_id(
    tmp_path, monkeypatch
):
    world = _world(tmp_path, monkeypatch)
    delete_number = _candidate_number(world, Action.QUARANTINE_DELETE.value)
    _answers(world, [
        str(delete_number), world["plan"].id, AUTHORIZATION_PHRASE,
        "QUARANTINE 1 FILES",
    ])
    try:
        outcome = world["runner"].run(world["plan"].id)
        assert outcome is not None and outcome.verdict == "PASS", outcome.reasons
        operation_id = outcome.preflight["selected_operation_ids"][0]
        assert not world["delete_path"].exists()

        fake_authorization = SimpleNamespace(
            backup_root=str(world["root"].resolve()),
            volume_identity=FAKE_VOLUME,
        )
        restore_writer = WritableDestination(
            world["root"], allowed_roots=[world["root"]],
            expected_volume_identity=FAKE_VOLUME,
            real_backup_authorization=fake_authorization,
            authorization_signature_verifier=lambda _auth: True,
            authorization_write_gate=lambda *_args: True,
        )
        restorer = ExecutionEngine(world["store"], world["source"], restore_writer)
        restored = restorer.restore_quarantine(operation_id)
        assert restored == world["delete_path"]
        assert restored.read_bytes() == b"retained backup only"
    finally:
        world["store"].close()


def test_failed_update_verification_preserves_old_backup_version(
    tmp_path, monkeypatch
):
    world = _world(tmp_path, monkeypatch)
    update_number = _candidate_number(world, Action.UPDATE_FILE.value)
    world["source"].source_hash = lambda _path: "0" * 64
    _answers(world, [str(update_number), world["plan"].id, AUTHORIZATION_PHRASE])
    try:
        outcome = world["runner"].run(world["plan"].id)
        assert outcome is not None and outcome.verdict == "FAIL"
        assert world["update_path"].read_bytes() == b"old backup version"
        assert not (world["root"] / ".playlistsync-quarantine").exists()
        assert not (world["root"] / ".playlistsync-tmp").exists()
        assert outcome.execution["operations"][0]["state"] == "FAILED"
    finally:
        world["store"].close()


@pytest.mark.parametrize("selection", ["0", "1,1", "all"])
def test_invalid_selection_is_rejected_without_writes(tmp_path, monkeypatch, selection):
    world = _world(tmp_path, monkeypatch)
    _answers(world, [selection])
    try:
        before_tree = _snapshot(world["root"])
        before_db = _record_counts(world["store"])
        with pytest.raises(RealChangePreflightError):
            world["runner"].run(world["plan"].id)
        assert _snapshot(world["root"]) == before_tree
        assert _record_counts(world["store"]) == before_db
    finally:
        world["store"].close()


def test_plan_change_after_summary_blocks_approval(tmp_path, monkeypatch):
    world = _world(tmp_path, monkeypatch)
    update_number = _candidate_number(world, Action.UPDATE_FILE.value)
    before_tree = _snapshot(world["root"])
    before_db = _record_counts(world["store"])
    values = iter([str(update_number), world["plan"].id, AUTHORIZATION_PHRASE])
    changed = False

    def answer(_prompt):
        nonlocal changed
        value = next(values)
        if value == AUTHORIZATION_PHRASE and not changed:
            changed = True
            with world["store"].connection:
                world["store"].connection.execute(
                    "UPDATE planned_operations SET reason=? WHERE id=?",
                    ("changed after summary", next(
                        op.id for op in world["plan"].operations
                        if op.action == Action.UPDATE_FILE.value)))
        return value

    world["runner"].input_fn = answer
    try:
        with pytest.raises(RealChangePreflightError, match="plan changed"):
            world["runner"].run(world["plan"].id)
        assert _snapshot(world["root"]) == before_tree
        assert _record_counts(world["store"]) == before_db
    finally:
        world["store"].close()


def test_plan_with_copy_and_other_actions_only_selects_update_and_delete(
    tmp_path, monkeypatch
):
    world = _world(tmp_path, monkeypatch)
    store, plan = world["store"], world["plan"]
    copy_id = str(uuid.uuid4())
    with store.connection:
        store.connection.execute(
            """INSERT INTO planned_operations
            (id,plan_id,classification,action,source_path,backup_path,size,
             verification,reason)
            VALUES (?,?,'NEW_FILE','COPY_NEW','new.mp3',NULL,4,
                    'CONTENT_UNVERIFIED','synthetic excluded copy')""",
            (copy_id, plan.id))
        store.connection.execute(
            """INSERT INTO planned_operations
            (id,plan_id,classification,action,source_path,backup_path,size,
             verification,reason)
            VALUES (?,?,'POSSIBLE_RENAME','RENAME_FILE','renamed.mp3',
                    'old.mp3',4,'CONTENT_UNVERIFIED','synthetic excluded rename')""",
            (str(uuid.uuid4()), plan.id))
    update_number = _candidate_number(world, Action.UPDATE_FILE.value)
    _answers(world, [str(update_number), plan.id, AUTHORIZATION_PHRASE])
    try:
        outcome = world["runner"].run(plan.id)
        assert outcome is not None and outcome.verdict == "PASS", outcome.reasons
        assert outcome.preflight["excluded_actions"]["COPY_NEW"] == 1
        assert outcome.preflight["excluded_actions"]["RENAME_FILE"] == 1
        assert all(item["action"] == Action.UPDATE_FILE.value
                   for item in outcome.execution["operations"])
        assert copy_id not in outcome.preflight["selected_operation_ids"]
    finally:
        store.close()


def test_real_change_refuses_stale_inventory_and_wrong_volume(
    tmp_path, monkeypatch
):
    world = _world(tmp_path, monkeypatch)
    original_identity = world["runner"].volume_identity_provider
    world["runner"].volume_identity_provider = lambda _path: FAKE_OTHER_VOLUME
    try:
        with pytest.raises(DestinationError, match="volume identity mismatch"):
            world["runner"].run(world["plan"].id, dry_run=True)
        assert _record_counts(world["store"])["plan_approvals"] == 0
    finally:
        world["runner"].volume_identity_provider = original_identity
        world["store"].close()


def test_real_change_refuses_stale_fresh_inventory(tmp_path, monkeypatch):
    world = _world(tmp_path, monkeypatch)
    world["source"].files["Albums/unchanged.mp3"].content += b"changed"
    try:
        with pytest.raises(RealChangePreflightError, match="plan is stale"):
            world["runner"].run(world["plan"].id, dry_run=True)
        assert _record_counts(world["store"])["plan_approvals"] == 0
    finally:
        world["store"].close()


def test_real_change_enforces_candidate_count_cap(tmp_path, monkeypatch):
    world = _world(tmp_path, monkeypatch)
    with world["store"].connection:
        for index in range(MAX_REAL_CHANGE_COUNT):
            world["store"].connection.execute(
                """INSERT INTO planned_operations
                (id,plan_id,classification,action,source_path,backup_path,size,
                 verification,reason)
                VALUES (?,?,'MISSING_FROM_SOURCE','QUARANTINE_DELETE',NULL,
                        ?,1,'CONTENT_UNVERIFIED','synthetic cap candidate')""",
                (str(uuid.uuid4()), world["plan"].id,
                 f"cap/{index}.mp3"))
    try:
        with pytest.raises(RealChangePreflightError, match="limit is 50"):
            world["runner"].run(world["plan"].id, dry_run=True)
        assert _record_counts(world["store"])["plan_approvals"] == 0
    finally:
        world["store"].close()


def test_insufficient_update_space_stops_before_authorization(
    tmp_path, monkeypatch
):
    world = _world(tmp_path, monkeypatch)
    update_number = _candidate_number(world, Action.UPDATE_FILE.value)
    _answers(world, [str(update_number)])
    world["runner"].disk_usage = lambda _path: SimpleNamespace(
        free=MINIMUM_FREE_SPACE_MARGIN)
    try:
        before_tree = _snapshot(world["root"])
        before_db = _record_counts(world["store"])
        with pytest.raises(DestinationError, match="insufficient G: free space"):
            world["runner"].run(world["plan"].id)
        assert _snapshot(world["root"]) == before_tree
        assert _record_counts(world["store"]) == before_db
    finally:
        world["store"].close()


@pytest.mark.parametrize(
    "typed_plan, typed_phrase, message",
    [
        ("wrong-plan", AUTHORIZATION_PHRASE, "plan ID"),
        ("PLAN", "wrong phrase", "phrase"),
    ],
)
def test_wrong_typed_authorization_writes_nothing(
    tmp_path, monkeypatch, typed_plan, typed_phrase, message
):
    world = _world(tmp_path, monkeypatch)
    update_number = _candidate_number(world, Action.UPDATE_FILE.value)
    plan_answer = world["plan"].id if typed_plan == "PLAN" else typed_plan
    _answers(world, [str(update_number), plan_answer, typed_phrase])
    try:
        before_tree = _snapshot(world["root"])
        before_db = _record_counts(world["store"])
        with pytest.raises(RealChangePreflightError, match=message):
            world["runner"].run(world["plan"].id)
        assert _snapshot(world["root"]) == before_tree
        assert _record_counts(world["store"]) == before_db
    finally:
        world["store"].close()


def test_post_run_scan_detects_unselected_extra_file(tmp_path, monkeypatch):
    world = _world(tmp_path, monkeypatch)
    update_number = _candidate_number(world, Action.UPDATE_FILE.value)
    _answers(world, [str(update_number), world["plan"].id, AUTHORIZATION_PHRASE])
    root = world["root"]

    class ExtraFileEngine(ExecutionEngine):
        def execute(self, *args, **kwargs):
            result = super().execute(*args, **kwargs)
            (root / "unexpected.mp3").write_bytes(b"not approved")
            return result

    original = world["runner"]
    runner = RealChangeRunner(
        original.store, source_root=SOURCE_ROOT, serial=FAKE_SERIAL,
        backup_root=root, source_factory=original.source_factory,
        readonly_factory=original.readonly_factory,
        volume_identity_provider=original.volume_identity_provider,
        disk_usage=original.disk_usage, input_fn=original.input_fn,
        output=original.output, report_folder=world["reports"],
        writer_factory=original.writer_factory,
        engine_factory=ExtraFileEngine,
        authorization_manager_factory=original.authorization_manager_factory,
    )
    try:
        outcome = runner.run(world["plan"].id)
        assert outcome is not None and outcome.verdict == "FAIL"
        assert any("unexpected files added" in reason for reason in outcome.reasons)
    finally:
        world["store"].close()
