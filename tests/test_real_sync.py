from __future__ import annotations

import io
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from playlistsync import cli
from playlistsync.compare import Action, compare_inventories
from playlistsync.dest import readonly_fs, writable_fs
from playlistsync.dest.base import DestinationStatus
from playlistsync.dest.readonly_fs import ReadOnlyDestination
from playlistsync.dest.writable_fs import WritableDestination
from playlistsync.errors import DestinationError, DeviceDisconnected, UnsafePath
from playlistsync.execution import ExecutionEngine
from playlistsync.models import DeviceInfo, FileEntry
from playlistsync.real_backup import (
    AUTHORIZATION_PHRASE,
    MAX_SYNC_BYTES,
    MAX_SYNC_COUNT,
    RealSyncAuthorizationManager,
)
from playlistsync.real_copy import MINIMUM_FREE_SPACE_MARGIN
from playlistsync.real_sync import RealSyncPreflightError, RealSyncRunner
from playlistsync.source.fake import FakeFile, FakeSource
from playlistsync.store import InventoryStore, StoreError

VOLUME = "FAKE-SYNC-VOLUME"
SERIAL = "FAKE0001"
SOURCE_ROOT = "/storage/fake/My Playlist"
NEW_PATH = "Album/new.mp3"
UPDATE_PATH = "Album/update.flac"
DELETE_PATH = "Album/remove.mp3"
REVIEW_SOURCE_PATH = "Phone/renamed.mp3"
REVIEW_BACKUP_PATH = "Phone/oldname.mp3"
SIGNING_KEY = b"synthetic-only real-sync authorization key material"


class SyntheticSource(FakeSource):
    root = SOURCE_ROOT

    def discover(self):
        state = "device" if self.connected else "offline"
        return [DeviceInfo(SERIAL, state, "Synthetic phone")]

    def probe(self):
        return self.capabilities()


class SyntheticReadOnlyDestination(ReadOnlyDestination):
    def validate(self):
        if not self.root.exists() or not self.root.is_dir():
            return DestinationStatus(False, str(self.root), ["missing"], None)
        return DestinationStatus(True, str(self.root), [], VOLUME)


class FailingCopySource(SyntheticSource):
    def open_read(self, rel_path):
        if rel_path == NEW_PATH:
            yield b"tampered"
            return
        yield from super().open_read(rel_path)


def _snapshot(root: Path):
    return sorted(
        (path.relative_to(root).as_posix(), path.is_dir(),
         path.stat().st_size if path.is_file() else None,
         int(path.stat().st_mtime))
        for path in root.rglob("*"))


def _world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, failing=False):
    root = tmp_path / "fake-volume" / "My Playlist"
    volume_root = root.parent
    root.mkdir(parents=True)
    appdata = tmp_path / "appdata" / "PlaylistSync"
    appdata.mkdir(parents=True)
    reports = tmp_path / "reports"
    reports.mkdir()
    monkeypatch.setattr(writable_fs, "REAL_BACKUP_ROOT", root)
    monkeypatch.setattr(writable_fs, "REAL_BACKUP_VOLUME_ROOT", volume_root)
    monkeypatch.setattr(
        writable_fs, "protected_backup_volume_identity", lambda: VOLUME)
    monkeypatch.setattr(
        writable_fs, "protected_backup_volume_identities", lambda: {VOLUME})
    monkeypatch.setattr(writable_fs, "_managed_denied_roots", lambda: [
        root.resolve(), volume_root.resolve(), appdata.resolve(), reports.resolve()])

    def identity(path: Path):
        resolved = Path(path).resolve(strict=False)
        return VOLUME if resolved == root.resolve() or root.resolve() in resolved.parents \
            or resolved == volume_root.resolve() else "OTHER-VOLUME"

    monkeypatch.setattr(writable_fs, "volume_identity", identity)
    monkeypatch.setattr(readonly_fs, "volume_identity", identity)

    source_files = {
        NEW_PATH: FakeFile(b"new copy", 1_700_000_100),
        UPDATE_PATH: FakeFile(b"new phone update", 1_700_000_101),
        "Album/keep.mp3": FakeFile(b"keep", 1_700_000_200),
        REVIEW_SOURCE_PATH: FakeFile(b"same", 1_700_000_300),
    }
    source_files.update({
        f"Common/{index:02}.mp3": FakeFile(b"common", 1_700_000_400)
        for index in range(25)
    })
    source_type = FailingCopySource if failing else SyntheticSource
    source = source_type(files=source_files)
    backup_files = {
        UPDATE_PATH: (b"old", 1_700_000_000),
        DELETE_PATH: (b"remove", 1_700_000_000),
        "Album/keep.mp3": (b"keep", 1_700_000_200),
        REVIEW_BACKUP_PATH: (b"same", 1_700_000_000),
    }
    backup_files.update({
        f"Common/{index:02}.mp3": (b"common", 1_700_000_400)
        for index in range(25)
    })
    for rel_path, (content, mtime) in backup_files.items():
        target = root.joinpath(*rel_path.split("/"))
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        os.utime(target, (mtime, mtime))

    store = InventoryStore(appdata / "state.sqlite3")
    root_key = store._normalize_scope_root(str(root))
    with store.connection:
        for rel_path, (content, mtime) in backup_files.items():
            store.connection.execute(
                """INSERT INTO baseline_files
                (source_identity, source_root, destination_root,
                 destination_volume_identity, rel_path, size, mtime, sha256,
                 verification, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, NULL, 'CONTENT_UNVERIFIED', 'seed')""",
                (SERIAL, store._normalize_scope_root(SOURCE_ROOT), root_key,
                 VOLUME, rel_path, len(content), mtime))

    manager_refs = []

    def manager_factory(store_arg, **kwargs):
        manager = RealSyncAuthorizationManager(
            store_arg, signing_key=SIGNING_KEY, **kwargs)
        manager_refs.append(manager)
        return manager

    output = io.StringIO()
    runner = RealSyncRunner(
        store, source_root=SOURCE_ROOT, serial=SERIAL, backup_root=root,
        source_factory=lambda _serial, _root, _adb: source,
        readonly_factory=SyntheticReadOnlyDestination,
        volume_identity_provider=lambda _path: VOLUME,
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
        "runner": runner, "output": output, "manager_refs": manager_refs,
        "backup_files": backup_files,
    }


def _count_rows(store, table):
    return int(store.connection.execute(
        f"SELECT COUNT(*) FROM {table}").fetchone()[0])


def _answers(world, values):
    pending = iter(values)
    world["runner"].input_fn = lambda _prompt: next(pending)


def test_sync_parser_has_only_dry_run_and_legacy_help_prefers_sync():
    parser = cli._parser()
    commands = parser._subparsers._group_actions[0].choices
    sync = commands["sync"]
    options = {
        option for action in sync._actions for option in action.option_strings
    }
    assert options == {"-h", "--help", "--dry-run"}
    help_text = parser.format_help()
    assert "sync is preferred" in help_text
    with pytest.raises(SystemExit):
        parser.parse_args(["sync", "--include-deletions"])


def test_sync_dry_run_is_read_only_for_music_and_execution_state(tmp_path, monkeypatch):
    world = _world(tmp_path, monkeypatch)
    try:
        before_tree = _snapshot(world["root"])
        state_before = {
            table: _count_rows(world["store"], table)
            for table in (
                "sync_sessions", "inventory_snapshots", "source_inventory",
                "backup_inventory", "inventory_entries", "change_plans",
                "planned_operations", "plan_approvals",
                "real_backup_authorizations", "operation_journal",
                "execution_runs",
            )
        }
        assert world["runner"].run(dry_run=True) is None
        assert _snapshot(world["root"]) == before_tree
        assert state_before == {
            table: _count_rows(world["store"], table)
            for table in state_before
        }
        assert not list(world["reports"].iterdir())
        assert "DRY RUN" in world["output"].getvalue()
    finally:
        world["store"].close()


def test_sync_selection_runs_copy_then_update_then_quarantine(tmp_path, monkeypatch):
    world = _world(tmp_path, monkeypatch)
    _answers(world, [
        "", "3", AUTHORIZATION_PHRASE,
        "QUARANTINE 1 FILES",
    ])
    original_input = world["runner"].input_fn

    def answer(prompt):
        if prompt.startswith("Type the exact plan ID"):
            return prompt.split("(", 1)[1].split(")", 1)[0]
        return original_input(prompt)

    world["runner"].input_fn = answer
    try:
        outcome = world["runner"].run()
        assert outcome is not None and outcome.verdict == "PASS", (
            f"{outcome.reasons}\n"
            f"actual quarantine entries: "
            f"{outcome.verification.get('quarantine_additions')}\n"
            f"expected quarantine entries: "
            f"{outcome.verification.get('expected_quarantine_additions')}")
        assert [item["action"] for item in outcome.execution["operations"]] == [
            Action.COPY_NEW.value, Action.UPDATE_FILE.value,
            Action.QUARANTINE_DELETE.value,
        ]
        assert (world["root"] / NEW_PATH).read_bytes() == b"new copy"
        assert (world["root"] / UPDATE_PATH).read_bytes() == b"new phone update"
        assert not (world["root"] / DELETE_PATH).exists()
        quarantined = [
            path.read_bytes()
            for path in (world["root"] / ".playlistsync-quarantine").rglob("*")
            if path.is_file()
        ]
        assert sorted(quarantined) == [b"old", b"remove"]
        assert (world["root"] / "Album/keep.mp3").read_bytes() == b"keep"
        assert outcome.verification["authorization_status"] == "EXPIRED"
        assert outcome.execution["real_backup_authorization"]["scope"] == "SYNC"
        assert Path(outcome.json_report).is_file()
        assert Path(outcome.csv_report).is_file()
        assert not (world["root"] / ".playlistsync-tmp").exists()
        assert _count_rows(world["store"], "real_backup_authorizations") == 1
        authorization = outcome.execution["real_backup_authorization"]
        manager = world["manager_refs"][0]
        with pytest.raises(StoreError, match="does not match"):
            manager.consume(
                authorization["id"], plan_id=outcome.plan_id,
                plan_version=outcome.plan_version,
                operation_ids=authorization["operation_ids"] + ["outside-plan"],
                backup_root=world["root"], volume_identity=VOLUME,
                source_serial=SERIAL)
        with pytest.raises(StoreError, match="not issued"):
            manager.consume(
                authorization["id"], plan_id=outcome.plan_id,
                plan_version=outcome.plan_version,
                operation_ids=authorization["operation_ids"],
                backup_root=world["root"], volume_identity=VOLUME,
                source_serial=SERIAL)
        with pytest.raises(UnsafePath):
            WritableDestination(world["root"], allowed_roots=[world["root"]])

        source_inventory = world["source"].enumerate()
        readonly = SyntheticReadOnlyDestination(world["root"])
        backup_inventory = readonly.enumerate()
        session_id = world["store"].new_session()
        source_id = world["store"].save_inventory(
            "source", source_inventory, SOURCE_ROOT, session_id,
            serial=SERIAL)
        backup_id = world["store"].save_inventory(
            "backup", backup_inventory, str(world["root"]), session_id,
            volume_identity=VOLUME)
        plan = compare_inventories(
            source_inventory, backup_inventory, source_id, backup_id,
            baseline=world["store"].baseline_for_pair(source_id, backup_id),
            baseline_write_metadata=world["store"].baseline_write_metadata_for_pair(
                source_id, backup_id))
        written = next(
            item for item in plan.operations if item.source_path == NEW_PATH)
        updated = next(
            item for item in plan.operations if item.source_path == UPDATE_PATH)
        assert written.action == Action.SKIP.value
        assert written.verification == "METADATA_MATCHED"
        assert updated.action == Action.SKIP.value
        assert updated.verification == "METADATA_MATCHED"
    finally:
        world["store"].close()


def test_quarantine_items_are_not_selected_by_default(tmp_path, monkeypatch):
    world = _world(tmp_path, monkeypatch)
    _answers(world, ["1,2", ""])
    try:
        before = _snapshot(world["root"])
        result = world["runner"].run()
        assert result is None
        assert _snapshot(world["root"]) == before
        assert _count_rows(world["store"], "plan_approvals") == 0
        assert "nothing was approved or written" in world["output"].getvalue()
    finally:
        world["store"].close()


def test_sync_wrong_plan_confirmation_writes_nothing(tmp_path, monkeypatch):
    world = _world(tmp_path, monkeypatch)
    _answers(world, ["2", "", "wrong-plan", AUTHORIZATION_PHRASE])
    try:
        before = _snapshot(world["root"])
        with pytest.raises(RealSyncPreflightError, match="plan ID"):
            world["runner"].run()
        assert _snapshot(world["root"]) == before
        assert _count_rows(world["store"], "plan_approvals") == 0
        assert _count_rows(world["store"], "real_backup_authorizations") == 0
    finally:
        world["store"].close()


def test_sync_wrong_phrase_writes_nothing(tmp_path, monkeypatch):
    world = _world(tmp_path, monkeypatch)

    def answer(prompt):
        if prompt.startswith("Numbers to deselect"):
            return "2"
        if prompt.startswith("Quarantine numbers"):
            return ""
        if prompt.startswith("Type the exact plan ID"):
            return prompt.split("(", 1)[1].split(")", 1)[0]
        if prompt.startswith("Type exactly"):
            return "not the phrase"
        return ""

    world["runner"].input_fn = answer
    try:
        before = _snapshot(world["root"])
        with pytest.raises(RealSyncPreflightError, match="phrase"):
            world["runner"].run()
        assert _snapshot(world["root"]) == before
        assert _count_rows(world["store"], "plan_approvals") == 0
        assert _count_rows(world["store"], "real_backup_authorizations") == 0
    finally:
        world["store"].close()


def test_stale_inventory_after_summary_is_refused_before_approval(tmp_path, monkeypatch):
    world = _world(tmp_path, monkeypatch)
    injected = False

    def answer(prompt):
        nonlocal injected
        if prompt.startswith("Numbers to deselect"):
            return "2"
        if prompt.startswith("Quarantine numbers"):
            return ""
        if prompt.startswith("Type the exact plan ID"):
            return prompt.split("(", 1)[1].split(")", 1)[0]
        if prompt.startswith("Type exactly"):
            if not injected:
                injected = True
                (world["root"] / "late-file.mp3").write_bytes(b"late")
            return AUTHORIZATION_PHRASE
        return ""

    world["runner"].input_fn = answer
    try:
        with pytest.raises(RealSyncPreflightError, match="stale"):
            world["runner"].run()
        assert _count_rows(world["store"], "plan_approvals") == 0
        assert _count_rows(world["store"], "real_backup_authorizations") == 0
    finally:
        world["store"].close()


def test_copy_failure_stops_before_update_and_quarantine(tmp_path, monkeypatch):
    world = _world(tmp_path, monkeypatch, failing=True)
    _answers(world, ["", "3", AUTHORIZATION_PHRASE,
                     "QUARANTINE 1 FILES"])
    original_input = world["runner"].input_fn

    def answer(prompt):
        if prompt.startswith("Type the exact plan ID"):
            return prompt.split("(", 1)[1].split(")", 1)[0]
        return original_input(prompt)

    world["runner"].input_fn = answer
    try:
        outcome = world["runner"].run()
        assert outcome is not None and outcome.verdict == "FAIL"
        assert outcome.execution["state"] == "FAILED"
        assert outcome.execution["operations"][0]["action"] == Action.COPY_NEW.value
        assert (world["root"] / UPDATE_PATH).read_bytes() == b"old"
        assert (world["root"] / DELETE_PATH).read_bytes() == b"remove"
        assert not (world["root"] / NEW_PATH).exists()
        assert not (world["root"] / ".playlistsync-tmp").exists()
    finally:
        world["store"].close()


def test_post_run_extra_file_causes_fail_verdict(tmp_path, monkeypatch):
    world = _world(tmp_path, monkeypatch)

    class ExtraFileEngine(ExecutionEngine):
        def execute(self, *args, **kwargs):
            result = super().execute(*args, **kwargs)
            (world["root"] / "unexpected.mp3").write_bytes(b"unexpected")
            return result

    world["runner"].engine_factory = ExtraFileEngine
    _answers(world, ["2", "", AUTHORIZATION_PHRASE])
    original_input = world["runner"].input_fn

    def answer(prompt):
        if prompt.startswith("Type the exact plan ID"):
            return prompt.split("(", 1)[1].split(")", 1)[0]
        return original_input(prompt)

    world["runner"].input_fn = answer
    try:
        outcome = world["runner"].run()
        assert outcome is not None and outcome.verdict == "FAIL"
        assert any("added files differ" in reason for reason in outcome.reasons)
    finally:
        world["store"].close()


def test_post_run_modified_unselected_file_causes_fail_verdict(tmp_path, monkeypatch):
    world = _world(tmp_path, monkeypatch)

    class ModifiedFileEngine(ExecutionEngine):
        def execute(self, *args, **kwargs):
            result = super().execute(*args, **kwargs)
            (world["root"] / "Album/keep.mp3").write_bytes(b"modified")
            return result

    world["runner"].engine_factory = ModifiedFileEngine
    _answers(world, ["2", "", AUTHORIZATION_PHRASE])
    original_input = world["runner"].input_fn

    def answer(prompt):
        if prompt.startswith("Type the exact plan ID"):
            return prompt.split("(", 1)[1].split(")", 1)[0]
        return original_input(prompt)

    world["runner"].input_fn = answer
    try:
        outcome = world["runner"].run()
        assert outcome is not None and outcome.verdict == "FAIL"
        assert any("changed files differ" in reason for reason in outcome.reasons)
    finally:
        world["store"].close()


def test_disconnected_phone_blocks_before_plan_or_approval(tmp_path, monkeypatch):
    world = _world(tmp_path, monkeypatch)
    world["source"].connected = False
    try:
        with pytest.raises(DeviceDisconnected):
            world["runner"].run(dry_run=True)
        assert _count_rows(world["store"], "plan_approvals") == 0
        assert _count_rows(world["store"], "real_backup_authorizations") == 0
    finally:
        world["store"].close()


def test_caps_are_fixed_code_constants_not_cli_options():
    assert MAX_SYNC_COUNT == 50
    assert MAX_SYNC_BYTES == 10_000_000_000


def test_sync_refuses_candidate_count_over_cap(tmp_path, monkeypatch):
    world = _world(tmp_path, monkeypatch)
    source = world["source"]
    source.files.update({
        f"New/{index:02}.mp3": FakeFile(b"new", 1_700_000_500)
        for index in range(48)
    })
    try:
        with pytest.raises(RealSyncPreflightError, match="candidate"):
            world["runner"].run(dry_run=True)
        assert _count_rows(world["store"], "plan_approvals") == 0
    finally:
        world["store"].close()


def test_sync_refuses_candidate_byte_total_over_cap(tmp_path, monkeypatch):
    world = _world(tmp_path, monkeypatch)
    source = world["source"]
    original_enumerate = source.enumerate

    def oversized_inventory(*args, **kwargs):
        inventory = original_enumerate(*args, **kwargs)
        inventory.entries = [
            FileEntry(entry.rel_path, entry.is_dir,
                      MAX_SYNC_BYTES + 1 if entry.rel_path == NEW_PATH else entry.size,
                      entry.mtime, entry.sha256)
            for entry in inventory.entries
        ]
        return inventory

    source.enumerate = oversized_inventory
    try:
        with pytest.raises(RealSyncPreflightError, match="total"):
            world["runner"].run(dry_run=True)
        assert _count_rows(world["store"], "plan_approvals") == 0
    finally:
        world["store"].close()


def test_sync_authorization_rejects_review_items(tmp_path, monkeypatch):
    world = _world(tmp_path, monkeypatch)
    try:
        summary, *_ = world["runner"]._preflight(persist=True)
        plan = world["store"].get_plan(summary.plan_id)
        review_operation = next(
            item for item in plan["operations"]
            if item["action"] == Action.REQUIRES_REVIEW.value)
        manager = RealSyncAuthorizationManager(
            world["store"], signing_key=SIGNING_KEY,
            real_backup_root=world["root"])
        answers = iter((summary.plan_id, AUTHORIZATION_PHRASE))
        with pytest.raises(StoreError, match="not an eligible sync proposal"):
            manager.create(
                plan_id=summary.plan_id, plan_version=summary.plan_version,
                operation_ids=[review_operation["id"]],
                volume_identity=VOLUME,
                expected_plan_fingerprint=summary.fingerprint,
                input_fn=lambda _prompt: next(answers))
        assert _count_rows(world["store"], "real_backup_authorizations") == 0
    finally:
        world["store"].close()


def test_wrong_volume_free_space_and_leftover_staging_block_preflight(
    tmp_path, monkeypatch
):
    world = _world(tmp_path, monkeypatch)
    try:
        world["runner"].volume_identity_provider = lambda _path: "WRONG-VOLUME"
        with pytest.raises(DestinationError, match="volume"):
            world["runner"].run(dry_run=True)
    finally:
        world["store"].close()

    world = _world(tmp_path / "space", monkeypatch)
    try:
        world["runner"].disk_usage = lambda _path: SimpleNamespace(free=1)
        with pytest.raises(DestinationError, match="free space"):
            world["runner"].run(dry_run=True)
    finally:
        world["store"].close()

    world = _world(tmp_path / "staging", monkeypatch)
    try:
        staging = world["root"] / ".playlistsync-tmp"
        staging.mkdir()
        (staging / "leftover.part").write_bytes(b"partial")
        with pytest.raises(RealSyncPreflightError, match="leftover"):
            world["runner"].run(dry_run=True)
    finally:
        world["store"].close()
