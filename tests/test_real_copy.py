from __future__ import annotations

import io
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from playlistsync import cli
from playlistsync.compare import Action, HashingMode, compare_inventories
from playlistsync.dest import readonly_fs, writable_fs
from playlistsync.dest.base import DestinationStatus
from playlistsync.dest.readonly_fs import ReadOnlyDestination
from playlistsync.errors import DeviceDisconnected, DestinationError
from playlistsync.execution import ExecutionEngine
from playlistsync.models import DeviceInfo
from playlistsync.real_backup import (
    AUTHORIZATION_PHRASE,
    RealBackupAuthorizationManager,
)
from playlistsync.real_copy import (
    MAX_COPY_BYTES,
    MAX_COPY_COUNT,
    MINIMUM_FREE_SPACE_MARGIN,
    RealCopyPreflightError,
    RealCopyRunner,
)
from playlistsync.source.fake import FakeFile, FakeSource
from playlistsync.source.base import CHUNK_SIZE
from playlistsync.store import InventoryStore, StoreError

FAKE_VOLUME = "FAKE-G-VOLUME"
FAKE_OTHER_VOLUME = "FAKE-OTHER-VOLUME"
FAKE_SERIAL = "48da8768"
FAKE_SOURCE_ROOT = "/storage/F002-EAF4/My Playlist"
FAKE_HELD_PATHS = (
    [f"Am I dreaming 💭/held-{i}.mp3" for i in range(3)]
    + ["Destiny 🪷/held-0.mp3", "ILAYARAJA/held-0.mp3"]
    + [f"In the world of U1💙/held-{i}.mp3" for i in range(7)]
)
FAKE_COPY_PATHS = (
    [f"Am I dreaming 💭/copy-{i}.mp3" for i in range(4)]
    + [f"Destiny 🪷/copy-{i}.mp3" for i in range(2)]
    + ["ILAYARAJA/copy-0.mp3"]
    + [f"In the world of U1💙/copy-{i}.mp3" for i in range(8)]
)
UPDATE_PATH = "In the world of U1💙/Aarariraro - K. J. Yesudas.flac"


class SyntheticPhone(FakeSource):
    def discover(self):
        return [DeviceInfo(FAKE_SERIAL, "device", "Synthetic Redmi")]

    def probe(self):
        return self.capabilities()


class SyntheticReadOnlyDestination(ReadOnlyDestination):
    def validate(self):
        if not self.root.exists() or not self.root.is_dir():
            return DestinationStatus(False, str(self.root), ["destination missing"], None)
        return DestinationStatus(True, str(self.root), [], FAKE_VOLUME)


def _snapshot(root: Path):
    return sorted(
        (path.relative_to(root).as_posix(), path.is_dir(),
         path.stat().st_size if path.is_file() else None,
         path.stat().st_mtime_ns)
        for path in root.rglob("*"))


def _world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *,
           wrong_hash: bool = False, large_copy_files: bool = False,
           copy_count: int | None = None):
    root = tmp_path / "fake-real-volume" / "My Playlist"
    root.mkdir(parents=True)
    volume_root = root.parent
    appdata = tmp_path / "appdata" / "PlaylistSync"
    appdata.mkdir(parents=True)
    reports = tmp_path / "reports"
    reports.mkdir()
    monkeypatch.setattr(writable_fs, "REAL_BACKUP_ROOT", root)
    monkeypatch.setattr(writable_fs, "REAL_BACKUP_VOLUME_ROOT", volume_root)
    monkeypatch.setattr(writable_fs, "_managed_denied_roots",
                        lambda: [root.resolve(), volume_root.resolve(),
                                 appdata.resolve(), reports.resolve()])
    monkeypatch.setattr(writable_fs, "protected_backup_volume_identity",
                        lambda: FAKE_VOLUME)
    monkeypatch.setattr(writable_fs, "protected_backup_volume_identities",
                        lambda: {FAKE_VOLUME})

    def identity(path: Path) -> str:
        resolved = Path(path).resolve(strict=False)
        return FAKE_VOLUME if resolved == root.resolve() or root.resolve() in resolved.parents \
            or resolved == volume_root.resolve() else FAKE_OTHER_VOLUME

    monkeypatch.setattr(writable_fs, "volume_identity", identity)
    monkeypatch.setattr(readonly_fs, "volume_identity", identity)

    copy_paths = list(FAKE_COPY_PATHS)
    if copy_count is not None:
        while len(copy_paths) < copy_count:
            copy_paths.append(
                f"In the world of U1💙/synthetic-copy-{len(copy_paths)}.mp3")
        copy_paths = copy_paths[:copy_count]
    source_files = {
        rel: FakeFile(
            b"x" * ((CHUNK_SIZE + 1000 + i * 10) if large_copy_files
                    else (1000 + i * 10)),
            1_700_000_100)
        for i, rel in enumerate(copy_paths)
    }
    source_files[UPDATE_PATH] = FakeFile(b"p" * 5000, 1_700_000_101)
    source = SyntheticPhone(files=source_files)
    for i, rel in enumerate(FAKE_HELD_PATHS):
        path = root.joinpath(*rel.split("/"))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"h" * (10_000 + i * 10))
    old_update = root.joinpath(*UPDATE_PATH.split("/"))
    old_update.parent.mkdir(parents=True, exist_ok=True)
    old_update.write_bytes(b"b" * 5100)

    source_inventory = source.enumerate()
    backup_inventory = SyntheticReadOnlyDestination(root).enumerate()
    store = InventoryStore(appdata / "state.sqlite3")
    session_id = store.new_session()
    source_id = store.save_inventory(
        "source", source_inventory, FAKE_SOURCE_ROOT, session_id,
        serial=FAKE_SERIAL, model="Synthetic Redmi")
    backup_id = store.save_inventory(
        "backup", backup_inventory, str(root), session_id,
        volume_identity=FAKE_VOLUME)
    plan = compare_inventories(
        source_inventory, backup_inventory, source_id, backup_id,
        source_root=FAKE_SOURCE_ROOT, backup_root=str(root),
        session_id=session_id, baseline={}, hashing_mode=HashingMode.FAST,
        max_deletion_fraction=1.0, max_deletions=100)
    store.save_plan(plan)
    manager_refs: list[RealBackupAuthorizationManager] = []

    def manager_factory(store_arg, **kwargs):
        manager = RealBackupAuthorizationManager(
            store_arg, signing_key=b"test signing key that is never used outside tmp",
            **kwargs)
        manager_refs.append(manager)
        return manager

    output = io.StringIO()
    runner = RealCopyRunner(
        store, source_root=FAKE_SOURCE_ROOT, serial=FAKE_SERIAL,
        backup_root=root, source_factory=lambda _serial, _root, _adb: source,
        readonly_factory=SyntheticReadOnlyDestination,
        volume_identity_provider=lambda _path: FAKE_VOLUME,
        disk_usage=lambda _path: SimpleNamespace(
            free=MINIMUM_FREE_SPACE_MARGIN + sum(
                len(file.content) for file in source_files.values())),
        input_fn=lambda _prompt: "",
        output=output, report_folder=reports,
        authorization_manager_factory=manager_factory)
    if wrong_hash:
        source.source_hash = lambda _path: "0" * 64
    return {
        "root": root, "reports": reports, "store": store, "source": source,
        "plan": plan, "runner": runner, "output": output,
        "manager_refs": manager_refs, "source_files": source_files,
        "copy_paths": copy_paths,
    }


def _answer_runner(world, answers):
    iterator = iter(answers)
    prompts = []

    def answer(prompt):
        prompts.append(prompt)
        return next(iterator)

    world["runner"].input_fn = answer
    world["prompts"] = prompts


def _record_counts(store: InventoryStore) -> dict[str, int]:
    tables = ("plan_approvals", "real_backup_authorizations",
              "operation_journal", "execution_runs")
    return {
        table: int(store.connection.execute(
            f"SELECT COUNT(*) FROM {table}").fetchone()[0])
        for table in tables
    }


def test_real_copy_dry_run_is_read_only_and_cli_has_no_scope_widening_flags(
    tmp_path, monkeypatch
):
    world = _world(tmp_path, monkeypatch)
    try:
        before_tree = _snapshot(world["root"])
        before_db = _record_counts(world["store"])
        assert world["runner"].run(world["plan"].id, dry_run=True) is None
        assert _snapshot(world["root"]) == before_tree
        assert _record_counts(world["store"]) == before_db
        assert not list(world["reports"].iterdir())
        assert (f"Authorization scope: {len(world['copy_paths'])} "
                "COPY_NEW operations;") in world["output"].getvalue()
        assert "Deletions in this run: 0" in world["output"].getvalue()

        command = cli._parser()._subparsers._group_actions[0].choices["real-copy"]
        options = {
            option for action in command._actions for option in action.option_strings
        }
        assert options == {"-h", "--help", "--plan", "--dry-run"}
        with pytest.raises(SystemExit):
            cli._parser().parse_args([
                "real-copy", "--plan", world["plan"].id, "--include-updates"])
    finally:
        world["store"].close()


@pytest.mark.parametrize(
    "answers, message",
    [
        (("wrong-plan", AUTHORIZATION_PHRASE), "plan ID"),
        (("PLAN", "wrong phrase"), "phrase"),
    ],
)
def test_wrong_typed_authorization_writes_nothing(
    tmp_path, monkeypatch, answers, message
):
    world = _world(tmp_path, monkeypatch)
    _answer_runner(world, (world["plan"].id if answers[0] == "PLAN" else answers[0],
                           answers[1]))
    try:
        before_tree = _snapshot(world["root"])
        before_db = _record_counts(world["store"])
        with pytest.raises(RealCopyPreflightError, match=message):
            world["runner"].run(world["plan"].id)
        assert _snapshot(world["root"]) == before_tree
        assert _record_counts(world["store"]) == before_db
        assert not list(world["reports"].iterdir())
    finally:
        world["store"].close()


@pytest.mark.parametrize("failure", [
    "stale", "missing-phone", "wrong-volume", "insufficient-space",
    "existing-target", "leftover-temp",
])
def test_preflight_failures_abort_without_approval_or_writes(
    tmp_path, monkeypatch, failure
):
    world = _world(tmp_path, monkeypatch)
    root = world["root"]
    if failure == "stale":
        world["source"].files[FAKE_COPY_PATHS[0]].content += b"changed"
    elif failure == "missing-phone":
        world["source"].connected = False
    elif failure == "wrong-volume":
        world["runner"].volume_identity_provider = lambda _path: FAKE_OTHER_VOLUME
    elif failure == "insufficient-space":
        world["runner"].disk_usage = lambda _path: SimpleNamespace(
            free=MINIMUM_FREE_SPACE_MARGIN)
    elif failure == "existing-target":
        target = root.joinpath(*FAKE_COPY_PATHS[0].split("/"))
        target.write_bytes(b"already here")
    elif failure == "leftover-temp":
        (root / ".playlistsync-tmp").mkdir()

    try:
        before_tree = _snapshot(root)
        before_db = _record_counts(world["store"])
        with pytest.raises((RealCopyPreflightError, DeviceDisconnected,
                            DestinationError)):
            world["runner"].run(world["plan"].id)
        assert _snapshot(root) == before_tree
        assert _record_counts(world["store"]) == before_db
        assert not list(world["reports"].iterdir())
    finally:
        world["store"].close()


def test_real_copy_runs_only_copy_new_and_expires_authorization_once(
    tmp_path, monkeypatch
):
    world = _world(tmp_path, monkeypatch)
    _answer_runner(world, (world["plan"].id, AUTHORIZATION_PHRASE))
    store = world["store"]
    try:
        result = world["runner"].run(world["plan"].id)
        assert result is not None
        assert result.verdict == "PASS", result.reasons
        assert world["prompts"] == [
            f"Type the exact plan ID to authorize ({world['plan'].id}):",
            "Type exactly 'APPLY TO REAL BACKUP':",
        ]
        copy_count = len(world["copy_paths"])
        assert result.verification["observed_added_paths"] == copy_count
        assert result.verification["observed_added_files"] == copy_count
        assert result.verification["removed_paths"] == 0
        assert result.verification["changed_existing_paths"] == 0
        assert result.verification["internal_folders_absent"]
        assert result.verification["authorization_status"] == "EXPIRED"
        assert {"CREATED", "USED", "EXPIRED"} <= {
            event["event"] for event in result.verification["authorization_events"]}
        assert len(result.verification["hashes"]) == copy_count
        assert all(item["matches"] for item in result.verification["hashes"])
        assert not (world["root"] / ".playlistsync-tmp").exists()
        assert not (world["root"] / ".playlistsync-quarantine").exists()
        assert Path(result.json_report).is_file()
        assert Path(result.csv_report).is_file()
        assert all(op["action"] == Action.COPY_NEW.value
                   for op in result.execution["operations"])
        assert all(
            str(uuid.UUID(row["id"])) == row["id"]
            for row in store.get_plan(world["plan"].id)["operations"])
        assert sum(bool(op["approved"]) for op in store.get_plan(
            world["plan"].id)["operations"]) == copy_count
        authorization = result.execution["real_backup_authorization"]
        assert authorization["operation_count"] == copy_count
        assert authorization["total_bytes"] == sum(
            len(world["source_files"][path].content)
            for path in world["copy_paths"])
        assert len(authorization["operation_ids"]) == copy_count
        assert not any(
            row["approved"] for row in store.get_plan(world["plan"].id)["operations"]
            if row["action"] == Action.UPDATE_FILE.value)
        auth_id = result.execution["real_backup_authorization"]["id"]
        manager = world["manager_refs"][0]
        with pytest.raises(StoreError, match="not issued"):
            manager.consume(
                auth_id, plan_id=world["plan"].id,
                plan_version=world["plan"].version,
                operation_ids=list(result.execution["real_backup_authorization"][
                    "operation_ids"]),
                backup_root=world["root"], volume_identity=FAKE_VOLUME,
                source_serial=FAKE_SERIAL)
    finally:
        store.close()


@pytest.mark.parametrize("copy_count", [1, 16])
def test_real_copy_executes_the_plan_copy_count(
    tmp_path, monkeypatch, copy_count
):
    world = _world(tmp_path, monkeypatch, copy_count=copy_count)
    _answer_runner(world, (world["plan"].id, AUTHORIZATION_PHRASE))
    try:
        result = world["runner"].run(world["plan"].id)
        assert result is not None and result.verdict == "PASS"
        authorization = result.execution["real_backup_authorization"]
        expected_ids = {
            row["id"] for row in world["store"].get_plan(
                world["plan"].id)["operations"]
            if row["action"] == Action.COPY_NEW.value
        }
        assert authorization["operation_count"] == copy_count
        assert set(authorization["operation_ids"]) == expected_ids
        assert authorization["total_bytes"] == sum(
            len(world["source_files"][path].content)
            for path in world["copy_paths"])
        assert len(result.execution["operations"]) == copy_count
        assert result.verification["observed_added_files"] == copy_count
        assert (f"Authorization scope: {copy_count} COPY_NEW operations; "
                in world["output"].getvalue())
        assert all((world["root"] / path).is_file()
                   for path in world["copy_paths"])
    finally:
        world["store"].close()


def test_real_copy_refuses_plan_with_zero_copy_new_operations(
    tmp_path, monkeypatch
):
    world = _world(tmp_path, monkeypatch)
    store = world["store"]
    with store.connection:
        store.connection.execute(
            "DELETE FROM planned_operations WHERE plan_id=? AND action=?",
            (world["plan"].id, Action.COPY_NEW.value))
    try:
        before_tree = _snapshot(world["root"])
        before_db = _record_counts(store)
        with pytest.raises(RealCopyPreflightError, match="no COPY_NEW"):
            world["runner"].run(world["plan"].id)
        assert _snapshot(world["root"]) == before_tree
        assert _record_counts(store) == before_db
    finally:
        store.close()


def test_real_copy_refuses_more_than_the_copy_count_cap(
    tmp_path, monkeypatch
):
    world = _world(tmp_path, monkeypatch, copy_count=MAX_COPY_COUNT + 1)
    try:
        with pytest.raises(RealCopyPreflightError, match="limit is 50"):
            world["runner"].run(world["plan"].id, dry_run=True)
        assert _record_counts(world["store"])["plan_approvals"] == 0
    finally:
        world["store"].close()


def test_real_copy_refuses_more_than_the_copy_byte_cap(
    tmp_path, monkeypatch
):
    world = _world(tmp_path, monkeypatch)
    store = world["store"]
    copy_id = next(
        row["id"] for row in store.get_plan(world["plan"].id)["operations"]
        if row["action"] == Action.COPY_NEW.value)
    with store.connection:
        store.connection.execute(
            "UPDATE planned_operations SET size=? WHERE id=?",
            (MAX_COPY_BYTES + 1, copy_id))
    try:
        with pytest.raises(RealCopyPreflightError, match="limit is"):
            world["runner"].run(world["plan"].id, dry_run=True)
        assert _record_counts(store)["plan_approvals"] == 0
    finally:
        store.close()


@pytest.mark.parametrize("mutation", ["added", "removed"])
def test_plan_operation_change_after_summary_blocks_authorization(
    tmp_path, monkeypatch, mutation
):
    world = _world(tmp_path, monkeypatch)
    store = world["store"]
    before_tree = _snapshot(world["root"])
    prompts = []
    changed = False

    def answer(prompt):
        nonlocal changed
        prompts.append(prompt)
        if prompt == "Type exactly 'APPLY TO REAL BACKUP':" and not changed:
            changed = True
            with store.connection:
                if mutation == "added":
                    store.connection.execute(
                        """INSERT INTO planned_operations
                        (id,plan_id,classification,action,verification,reason)
                        VALUES (?,?, 'UNCHANGED_FILE','SKIP',
                                'CONTENT_UNVERIFIED','synthetic new operation')""",
                        (str(uuid.uuid4()), world["plan"].id))
                else:
                    store.connection.execute(
                        """DELETE FROM planned_operations
                        WHERE id=(SELECT id FROM planned_operations
                                  WHERE plan_id=? AND action='SKIP' LIMIT 1)""",
                        (world["plan"].id,))
        return (world["plan"].id if len(prompts) == 1
                else AUTHORIZATION_PHRASE)

    world["runner"].input_fn = answer
    try:
        before_db = _record_counts(store)
        with pytest.raises(RealCopyPreflightError, match="plan changed after the summary"):
            world["runner"].run(world["plan"].id)
        after_db = _record_counts(store)
        assert after_db["plan_approvals"] == before_db["plan_approvals"] == 0
        assert after_db["real_backup_authorizations"] == 0
        assert _snapshot(world["root"]) == before_tree
    finally:
        store.close()


def test_plan_with_update_and_delete_proposals_still_approves_only_copy_new(
    tmp_path, monkeypatch
):
    world = _world(tmp_path, monkeypatch)
    store, plan = world["store"], world["plan"]
    delete_id = str(uuid.uuid4())
    with store.connection:
        store.connection.execute(
            """INSERT INTO planned_operations
            (id, plan_id, classification, action, source_path, backup_path,
             size, verification, reason, approved)
            VALUES (?, ?, 'MISSING_FROM_SOURCE', 'QUARANTINE_DELETE', NULL,
                    'Held/not-for-this-run.mp3', 7, 'CONTENT_UNVERIFIED',
                    'synthetic excluded proposal', 0)""",
            (delete_id, plan.id))
        store.connection.executemany(
            """INSERT INTO planned_operations
            (id, plan_id, classification, action, source_path, backup_path,
             size, verification, reason, approved)
            VALUES (?, ?, ?, ?, ?, ?, 9, 'CONTENT_VERIFIED',
                    'synthetic excluded proposal', 0)""",
            [
                (str(uuid.uuid4()), plan.id, "POSSIBLE_RENAME",
                 "RENAME_FILE", "renamed.mp3", "old-name.mp3"),
                (str(uuid.uuid4()), plan.id, "POSSIBLE_MOVE",
                 "MOVE_FILE", "moved.mp3", "old-location/moved.mp3"),
            ])
    _answer_runner(world, (plan.id, AUTHORIZATION_PHRASE))
    try:
        outcome = world["runner"].run(plan.id)
        assert outcome is not None and outcome.verdict == "PASS"
        assert outcome.preflight["excluded_other_actions"]["UPDATE_FILE"] == 1
        assert outcome.preflight["excluded_other_actions"]["QUARANTINE_DELETE"] == 1
        assert outcome.preflight["excluded_other_actions"]["RENAME_FILE"] == 1
        assert outcome.preflight["excluded_other_actions"]["MOVE_FILE"] == 1
        assert outcome.preflight["held_count"] == len(FAKE_HELD_PATHS)
        assert outcome.preflight["excluded_classifications"][
            "BACKUP_ONLY_AT_ADOPTION"] == len(FAKE_HELD_PATHS)
        summary = world["output"].getvalue()
        assert "Excluded UPDATE_FILE: 1" in summary
        assert "Held backup-only items excluded: 12" in summary
        assert '"QUARANTINE_DELETE": 1' in summary
        assert '"RENAME_FILE": 1' in summary
        assert '"MOVE_FILE": 1' in summary
        assert all(op["action"] == Action.COPY_NEW.value
                   for op in outcome.execution["operations"])
        assert outcome.preflight["excluded_other_actions"]["SKIP"] > 0
        approved = [
            row["id"] for row in store.get_plan(plan.id)["operations"]
            if row["approved"]]
        assert len(approved) == len(world["copy_paths"])
        assert delete_id not in approved
    finally:
        store.close()


def test_failed_copy_stops_at_first_failure_and_reports_fail(
    tmp_path, monkeypatch
):
    world = _world(tmp_path, monkeypatch, wrong_hash=True)
    _answer_runner(world, (world["plan"].id, AUTHORIZATION_PHRASE))
    try:
        outcome = world["runner"].run(world["plan"].id)
        assert outcome is not None and outcome.verdict == "FAIL"
        assert outcome.execution["state"] == "FAILED"
        assert len(outcome.execution["operations"]) == 1
        assert not (world["root"] / ".playlistsync-tmp").exists()
        assert not (world["root"] / ".playlistsync-quarantine").exists()
        assert len(list(world["reports"].glob("real-copy-*.json"))) == 1
    finally:
        world["store"].close()


def test_cancel_mid_copy_removes_temp_and_does_not_promote_current_file(
    tmp_path, monkeypatch
):
    world = _world(tmp_path, monkeypatch, large_copy_files=True)
    _answer_runner(world, (world["plan"].id, AUTHORIZATION_PHRASE))

    class CancellingRunner(RealCopyRunner):
        completed_path: str | None = None

        def _progress(self, update):
            super()._progress(update)
            if update.files_completed > 0 and self.completed_path is None:
                self.completed_path = update.current_file
            elif (self.completed_path is not None
                  and update.current_file != self.completed_path
                  and self._active_cancel is not None):
                self._active_cancel.set()

    original = world["runner"]
    runner = CancellingRunner(
        original.store, source_root=FAKE_SOURCE_ROOT, serial=FAKE_SERIAL,
        backup_root=world["root"], source_factory=original.source_factory,
        readonly_factory=original.readonly_factory,
        volume_identity_provider=original.volume_identity_provider,
        disk_usage=original.disk_usage, input_fn=original.input_fn,
        output=original.output, report_folder=world["reports"],
        writer_factory=original.writer_factory,
        authorization_manager_factory=original.authorization_manager_factory)
    try:
        outcome = runner.run(world["plan"].id)
        assert outcome is not None
        assert outcome.execution["state"] == "PARTIALLY_SUCCESSFUL"
        operation_states = [
            (item["path"], item["state"])
            for item in outcome.execution["operations"]]
        committed_paths = [path for path, state in operation_states
                           if state == "COMMITTED"]
        assert len(committed_paths) == 1
        cancelled_journal_ids = [
            item["id"] for item in world["store"].get_plan(
                world["plan"].id)["operations"]
            if (world["store"].latest_journal_state(item["id"]) or {}).get(
                "state") == "CANCELLED"]
        assert len(cancelled_journal_ids) == 1
        assert (world["root"] / committed_paths[0]).is_file()
        cancelled_path = next(
            item["path"] for item in outcome.execution["operations"]
            if item["operation_id"] == cancelled_journal_ids[0])
        assert not (world["root"] / cancelled_path).exists()
        assert not list((world["root"] / ".playlistsync-tmp").glob("*.part"))
        assert not (world["root"] / ".playlistsync-tmp").exists()
        assert not (world["root"] / ".playlistsync-quarantine").exists()
    finally:
        world["store"].close()


@pytest.mark.parametrize("mutation", ["extra", "modified"])
def test_post_run_verification_detects_extra_or_modified_file(
    tmp_path, monkeypatch, mutation
):
    world = _world(tmp_path, monkeypatch)
    _answer_runner(world, (world["plan"].id, AUTHORIZATION_PHRASE))
    root = world["root"]

    class MutatingEngine(ExecutionEngine):
        def execute(self, *args, **kwargs):
            result = super().execute(*args, **kwargs)
            if mutation == "extra":
                (root / "In the world of U1💙" / "unexpected.mp3").write_bytes(b"extra")
            else:
                path = root / FAKE_HELD_PATHS[0]
                path.write_bytes(b"modified held backup")
            return result

    original = world["runner"]
    runner = RealCopyRunner(
        original.store, source_root=FAKE_SOURCE_ROOT, serial=FAKE_SERIAL,
        backup_root=root, source_factory=original.source_factory,
        readonly_factory=original.readonly_factory,
        volume_identity_provider=original.volume_identity_provider,
        disk_usage=original.disk_usage, input_fn=original.input_fn,
        output=original.output, report_folder=world["reports"],
        engine_factory=MutatingEngine,
        authorization_manager_factory=original.authorization_manager_factory)
    try:
        outcome = runner.run(world["plan"].id)
        assert outcome is not None and outcome.verdict == "FAIL"
        assert outcome.reasons
    finally:
        world["store"].close()
