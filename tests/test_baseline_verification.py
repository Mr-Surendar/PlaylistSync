from __future__ import annotations

import hashlib
import os
from pathlib import Path

from playlistsync.baseline_verification import verify_unverified_plan
from playlistsync.compare import Action, HashingMode, compare_inventories
from playlistsync.dest.base import DestinationStatus
from playlistsync.dest.readonly_fs import ReadOnlyDestination
from playlistsync.models import FileEntry, InventoryStatus
from playlistsync.source.fake import FakeFile, FakeSource
from playlistsync.store import InventoryStore

SOURCE_ROOT = "/storage/fake/My Playlist"
VOLUME = "SYNTHETIC-VOLUME"


class SyntheticSource(FakeSource):
    root = SOURCE_ROOT

    def probe(self):
        return self.capabilities()


class SyntheticReadOnlyDestination(ReadOnlyDestination):
    def validate(self):
        return DestinationStatus(True, str(self.root), [], VOLUME)


def _world(tmp_path: Path, content_on_backup: bytes):
    root = tmp_path / "fake-volume" / "My Playlist"
    root.mkdir(parents=True)
    target = root / "Album" / "track.flac"
    target.parent.mkdir()
    target.write_bytes(content_on_backup)
    os.utime(target, (100, 100))
    source = SyntheticSource(files={
        "Album/track.flac": FakeFile(b"synthetic", 200),
    })
    source_inventory = source.enumerate()
    backup_inventory = SyntheticReadOnlyDestination(root).enumerate()
    store = InventoryStore(tmp_path / "appdata" / "state.sqlite3")
    session_id = store.new_session()
    source_id = store.save_inventory(
        "source", source_inventory, SOURCE_ROOT, session_id,
        serial="FAKE0001")
    backup_id = store.save_inventory(
        "backup", backup_inventory, str(root), session_id,
        volume_identity=VOLUME)
    with store.connection:
        store.connection.execute(
            """INSERT INTO baseline_files
            (source_identity, source_root, destination_root,
             destination_volume_identity, rel_path, size, mtime, sha256,
             verification, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'CONTENT_VERIFIED', 'old')""",
            ("FAKE0001", store._normalize_scope_root(SOURCE_ROOT),
             store._normalize_scope_root(str(root)), VOLUME,
             "Album/track.flac", 9, 200, hashlib.sha256(b"old").hexdigest()))
    plan = compare_inventories(
        source_inventory, backup_inventory, source_id, backup_id,
        source_root=SOURCE_ROOT, backup_root=str(root),
        baseline=store.baseline_for_pair(source_id, backup_id),
        baseline_write_metadata=store.baseline_write_metadata_for_pair(
            source_id, backup_id),
        hashing_mode=HashingMode.FAST)
    assert len(plan.operations) == 1
    assert plan.operations[0].action == Action.REQUIRES_REVIEW.value
    store.save_plan(plan)
    return store, source, root, plan


def _verify(store, source, root, plan):
    return verify_unverified_plan(
        store, plan.id, source, root,
        expected_serial="FAKE0001", expected_volume_identity=VOLUME,
        readonly_factory=SyntheticReadOnlyDestination,
        volume_identity_provider=lambda _path: VOLUME)


def test_targeted_hash_confirms_then_records_exact_pair_baseline(tmp_path):
    store, source, root, plan = _world(tmp_path, b"synthetic")
    try:
        report = _verify(store, source, root, plan)
        assert report["files_checked"] == 1
        assert report["files_matched"] == 1
        assert report["source_bytes_hashed_on_device"] == 9
        assert report["destination_bytes_hashed_locally"] == 9
        baseline = store.baseline_for_pair(
            plan.source_inventory_id, plan.backup_inventory_id)
        assert baseline["Album/track.flac"].sha256 == hashlib.sha256(
            b"synthetic").hexdigest()
        metadata = store.baseline_write_metadata_for_pair(
            plan.source_inventory_id, plan.backup_inventory_id)
        assert metadata["Album/track.flac"] == ("CONTENT_VERIFIED", 9, 100)
        next_plan = compare_inventories(
            store.load_inventory(plan.source_inventory_id),
            store.load_inventory(plan.backup_inventory_id),
            plan.source_inventory_id, plan.backup_inventory_id,
            baseline=baseline, baseline_write_metadata=metadata)
        assert next_plan.operations[0].action == Action.SKIP.value
        assert next_plan.operations[0].verification == "METADATA_MATCHED"
    finally:
        store.close()


def test_targeted_hash_mismatch_does_not_leave_trusted_baseline(tmp_path):
    store, source, root, plan = _world(tmp_path, b"synthetix")
    try:
        report = _verify(store, source, root, plan)
        assert report["files_mismatched"] == 1
        assert report["mismatches"] == ["Album/track.flac"]
        baseline = store.baseline_for_pair(
            plan.source_inventory_id, plan.backup_inventory_id)
        assert baseline["Album/track.flac"].sha256 is None
        metadata = store.baseline_write_metadata_for_pair(
            plan.source_inventory_id, plan.backup_inventory_id)
        assert metadata["Album/track.flac"] == (
            "CONTENT_UNVERIFIED", None, None)
    finally:
        store.close()
