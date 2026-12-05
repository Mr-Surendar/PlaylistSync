from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path

import pytest

from playlistsync.compare import (
    Action,
    Classification,
    HashingMode,
    analyze_inventory_difference,
    compare_inventories,
    exclude_protected_folders,
    protected_folder_summary,
)
from playlistsync.cli import _target_paths
from playlistsync.errors import IncompleteInventoryError, UnsupportedCapability
from playlistsync.models import FileEntry, Inventory, InventoryStatus


def inventory(*files: tuple[str, int, int | None], status=InventoryStatus.COMPLETE):
    return Inventory(
        entries=[FileEntry(path, False, size, mtime)
                 for path, size, mtime in files],
        status=status)


def actions(plan, action):
    return [op for op in plan.operations if op.action == action.value]


def test_empty_destination_proposes_copy_without_mutation():
    plan = compare_inventories(
        inventory(("album/song.mp3", 3, 10)), inventory(),
        "source-1", "backup-1")
    assert len(actions(plan, Action.COPY_NEW)) == 1
    assert not actions(plan, Action.QUARANTINE_DELETE)


def test_comparison_honors_cancel_token():
    with pytest.raises(InterruptedError, match="comparison cancelled"):
        compare_inventories(
            inventory(("a.mp3", 1, 1)), inventory(("a.mp3", 1, 1)),
            "source-1", "backup-1", cancelled=lambda: True)


def test_identical_trees_and_unicode_paths_are_metadata_matched():
    source = inventory(("A/song.mp3", 4, 100), ("B/song.mp3", 4, 100),
                       ("தமிழ்/பாடல்.mp3", 7, 100))
    backup = inventory(("A/song.mp3", 4, 101), ("B/song.mp3", 4, 101),
                       ("தமிழ்/பாடல்.mp3", 7, 101))
    plan = compare_inventories(source, backup, "s", "b")
    assert plan.classification_counts[Classification.UNCHANGED_FILE.value] == 3
    assert all(op.verification == "METADATA_MATCHED" for op in plan.operations)


def test_new_modified_and_deleted_with_baseline():
    source = inventory(("same.mp3", 4, 10), ("changed.mp3", 9, 10),
                       ("new.mp3", 1, 10))
    backup = inventory(("same.mp3", 4, 10), ("changed.mp3", 2, 10),
                       ("gone.mp3", 2, 10))
    baseline = {
        "same.mp3": FileEntry("same.mp3", False, 4, 10),
        "changed.mp3": FileEntry("changed.mp3", False, 2, 10),
        "gone.mp3": FileEntry("gone.mp3", False, 2, 10),
    }
    plan = compare_inventories(source, backup, "s", "b", baseline=baseline)
    assert any(op.classification == Classification.NEW_FILE.value
               for op in actions(plan, Action.COPY_NEW))
    assert any(op.classification == Classification.MODIFIED_FILE.value
               for op in actions(plan, Action.UPDATE_FILE))
    assert any(op.backup_path == "gone.mp3"
               for op in actions(plan, Action.QUARANTINE_DELETE))


def test_unique_hash_match_proposes_move_or_rename_only():
    source = inventory(("new/song.mp3", 5, 1))
    backup = inventory(("old/song.mp3", 5, 1))
    digest = hashlib.sha256(b"audio").hexdigest()

    def provider(kind, entry):
        return digest

    plan = compare_inventories(
        source, backup, "s", "b", hashing_mode=HashingMode.TARGETED,
        hash_provider=provider)
    op = next(op for op in plan.operations if op.classification ==
              Classification.POSSIBLE_MOVE.value)
    assert op.action == Action.MOVE_FILE.value
    assert not op.approved


def test_same_parent_unique_hash_match_is_rename():
    source = inventory(("Album/new.mp3", 5, 1))
    backup = inventory(("Album/old.mp3", 5, 1))
    digest = hashlib.sha256(b"audio").hexdigest()
    plan = compare_inventories(
        source, backup, "s", "b", hashing_mode=HashingMode.TARGETED,
        hash_provider=lambda _kind, _entry: digest)
    assert any(op.classification == Classification.POSSIBLE_RENAME.value
               and op.action == Action.RENAME_FILE.value for op in plan.operations)


def test_duplicate_content_is_ambiguous_never_unique_move():
    source = inventory(("src/a.mp3", 5, 1), ("src/b.mp3", 5, 1))
    backup = inventory(("dst/c.mp3", 5, 1), ("dst/d.mp3", 5, 1))
    digest = hashlib.sha256(b"same").hexdigest()
    plan = compare_inventories(
        source, backup, "s", "b", hashing_mode=HashingMode.TARGETED,
        hash_provider=lambda _kind, _entry: digest)
    assert plan.action_counts[Action.REQUIRES_REVIEW.value] == 4
    assert not actions(plan, Action.MOVE_FILE)


def test_duplicate_basename_in_other_folders_is_not_exact_path_match():
    source = inventory(("Phone/song.mp3", 2, 1))
    backup = inventory(("Backup/song.mp3", 2, 1))
    plan = compare_inventories(source, backup, "s", "b")
    assert any(op.classification == Classification.POSSIBLE_MOVE.value
               and op.action == Action.REQUIRES_REVIEW.value for op in plan.operations)
    assert any(op.classification == Classification.BACKUP_ONLY_AT_ADOPTION.value
               for op in plan.operations)


@pytest.mark.parametrize("status", [
    InventoryStatus.INCOMPLETE, InventoryStatus.CANCELLED,
    InventoryStatus.SOURCE_DISCONNECTED, InventoryStatus.ERROR,
])
def test_noncomplete_source_is_rejected_as_comparison_input(status):
    with pytest.raises(IncompleteInventoryError):
        compare_inventories(inventory(("a", 1, 1), status=status),
                            inventory(("b", 1, 1)), "s", "b")


def test_empty_source_cannot_propose_deletion():
    plan = compare_inventories(inventory(), inventory(("old.mp3", 3, 1)), "s", "b",
                               baseline={"old.mp3": FileEntry("old.mp3", False, 3, 1)})
    assert not actions(plan, Action.QUARANTINE_DELETE)
    assert any(op.action == Action.SKIP.value for op in plan.operations)


def test_adoption_blocks_until_release_then_only_proposes():
    source = inventory(("kept.mp3", 1, 1))
    backup = inventory(("old.mp3", 3, 1), ("kept.mp3", 1, 1))
    held = compare_inventories(source, backup, "s", "b")
    assert held.adoption_mode
    assert not actions(held, Action.QUARANTINE_DELETE)
    assert any(op.classification == Classification.BACKUP_ONLY_AT_ADOPTION.value
               and op.action == Action.SKIP.value for op in held.operations)
    released = compare_inventories(
        source, backup, "s", "b", adoption_releases={"old.mp3"})
    assert len(actions(released, Action.QUARANTINE_DELETE)) == 1
    assert not any(op.approved for op in released.operations)


def test_circuit_breaker_trips_on_percent_and_count():
    source = inventory(("keep.mp3", 1, 1))
    backup = inventory(*[(f"folder/{i}.mp3", 1, 1) for i in range(100)])
    source = inventory(("keep.mp3", 999, 1))
    baseline = {entry.rel_path: entry for entry in backup.files}
    plan = compare_inventories(source, backup, "s", "b", baseline=baseline)
    assert plan.deletion_count == 100
    assert plan.circuit_breaker_tripped
    assert plan.status == "REQUIRES_REVIEW"
    assert plan.warnings[0].startswith("MASS-DELETION CIRCUIT BREAKER")
    assert not any(op.approved for op in plan.operations)


def test_same_size_different_or_unreliable_mtime_is_unverified():
    for source_time, backup_time in ((10, 20), (None, 10), (10, 3610)):
        plan = compare_inventories(
            inventory(("x.mp3", 4, source_time)),
            inventory(("x.mp3", 4, backup_time)), "s", "b")
        op = plan.operations[0]
        assert op.classification == Classification.UNVERIFIED.value
        assert op.action == Action.REQUIRES_REVIEW.value


def test_verified_pair_baseline_trusts_unchanged_destination_metadata():
    source = inventory(("written.mp3", 5, 200))
    backup = inventory(("written.mp3", 5, 100))
    baseline = {
        "written.mp3": FileEntry(
            "written.mp3", False, 5, 200, hashlib.sha256(b"audio").hexdigest())
    }
    plan = compare_inventories(
        source, backup, "source-id", "backup-id", baseline=baseline,
        baseline_write_metadata={
            "written.mp3": ("CONTENT_VERIFIED", 5, 100),
        })
    operation = plan.operations[0]
    assert operation.classification == Classification.UNCHANGED_FILE.value
    assert operation.action == Action.SKIP.value
    assert operation.verification == "METADATA_MATCHED"


def test_modified_destination_metadata_does_not_fall_back_to_mtime_match():
    source = inventory(("written.mp3", 5, 200))
    backup = inventory(("written.mp3", 5, 200))
    baseline = {
        "written.mp3": FileEntry(
            "written.mp3", False, 5, 200, hashlib.sha256(b"audio").hexdigest())
    }
    plan = compare_inventories(
        source, backup, "source-id", "backup-id", baseline=baseline,
        baseline_write_metadata={
            "written.mp3": ("CONTENT_VERIFIED", 5, 100),
        })
    operation = plan.operations[0]
    assert operation.classification == Classification.UNVERIFIED.value
    assert operation.action == Action.REQUIRES_REVIEW.value


def test_hashing_unsupported_is_visible_not_silently_trusted():
    def unsupported(_kind, _entry):
        raise UnsupportedCapability("sha256sum unavailable")

    plan = compare_inventories(
        inventory(("x.mp3", 4, 10)), inventory(("x.mp3", 4, 100)),
        "s", "b", hashing_mode=HashingMode.FULL, hash_provider=unsupported)
    assert plan.operations[0].classification == Classification.UNVERIFIED.value
    assert any("sha256sum unavailable" in warning for warning in plan.warnings)


def test_hash_mismatch_proposes_update_and_full_hash_match_verifies_content():
    source = inventory(("x.mp3", 4, 20))
    backup = inventory(("x.mp3", 4, 10))
    digests = {"source": "a" * 64, "backup": "b" * 64}
    mismatch = compare_inventories(
        source, backup, "s", "b", hashing_mode=HashingMode.FULL,
        hash_provider=lambda kind, _entry: digests[kind])
    assert mismatch.operations[0].classification == Classification.MODIFIED_FILE.value
    assert mismatch.operations[0].action == Action.UPDATE_FILE.value
    assert mismatch.operations[0].verification == "CONTENT_VERIFIED"

    match = compare_inventories(
        source, backup, "s", "b", hashing_mode=HashingMode.FULL,
        hash_provider=lambda _kind, _entry: "c" * 64)
    assert match.operations[0].classification == Classification.UNCHANGED_FILE.value
    assert match.operations[0].verification == "CONTENT_VERIFIED"


def test_targeted_hashing_only_visits_same_size_candidates():
    source = inventory(("new/candidate.mp3", 1, 1), ("new/unmatched.mp3", 99, 1))
    backup = inventory(("old/candidate.mp3", 1, 1), ("old/unmatched.mp3", 8, 1))
    calls = []

    def provider(kind, entry):
        calls.append((kind, entry.rel_path))
        return "d" * 64

    compare_inventories(
        source, backup, "s", "b", hashing_mode=HashingMode.TARGETED,
        hash_provider=provider)
    assert set(calls) == {
        ("source", "new/candidate.mp3"),
        ("source", "new/unmatched.mp3"),
        ("backup", "old/candidate.mp3"),
        ("backup", "old/unmatched.mp3"),
    }


def test_targeted_candidate_set_includes_only_additions_deletions_and_update():
    source = inventory(("source-only.mp3", 1, 1), ("same.mp3", 2, 2),
                       ("stable.mp3", 3, 10))
    backup = inventory(("backup-only.mp3", 1, 1), ("same.mp3", 4, 1),
                       ("stable.mp3", 3, 10))
    assert _target_paths(source, backup) == {
        "source": {"source-only.mp3", "same.mp3"},
        "backup": {"backup-only.mp3", "same.mp3"},
    }


def test_baseline_divergence_on_both_sides_is_conflict():
    source = inventory(("song.mp3", 5, 20))
    backup = inventory(("song.mp3", 6, 10))
    baseline = {"song.mp3": FileEntry("song.mp3", False, 4, 1)}
    plan = compare_inventories(source, backup, "s", "b", baseline=baseline)
    assert plan.operations[0].classification == Classification.CONFLICT.value
    assert plan.operations[0].action == Action.REQUIRES_REVIEW.value


def test_case_only_collision_is_flagged_for_review():
    plan = compare_inventories(inventory(("Song.mp3", 1, 1)),
                               inventory(("song.mp3", 1, 1)), "s", "b")
    assert plan.operations[0].classification == Classification.ERROR.value
    assert plan.operations[0].action == Action.REQUIRES_REVIEW.value


def test_metadata_difference_analysis_is_aggregate_only():
    source = inventory(("A/song.mp3", 2, 1), ("same.mp3", 4, 1))
    backup = inventory(("B/song.mp3", 2, 1), ("dup/same.mp3", 4, 1),
                       ("other/same.mp3", 4, 1))
    result = analyze_inventory_difference(source, backup)
    assert result.source_files == 2 and result.backup_files == 3
    assert result.backup_only_count == 3
    assert result.backup_only_matching_source_name_size_elsewhere == 3
    assert result.backup_only_matching_backup_name_size == 2
    assert result.backup_only_by_top_folder["B"]["files"] == 1
    assert result.source_total_bytes == 6 and result.backup_total_bytes == 10
    assert result.backup_only_by_extension[".mp3"] == {"files": 3, "bytes": 10}
    assert result.backup_only_by_size_bytes["4"] == {"files": 2, "bytes": 8}


def test_protected_folder_summary_and_filter_use_exact_top_level_name():
    candidate = "In the world of U1💙-Mp3"
    near_match = "In the world of U1💙"
    source = Inventory([
        FileEntry(near_match, True),
        FileEntry(near_match + "/song.mp3", False, 8, 1),
        FileEntry("Other/song.mp3", False, 2, 1),
    ], InventoryStatus.COMPLETE)
    backup = Inventory([
        FileEntry(near_match, True),
        FileEntry(near_match + "/old.mp3", False, 10, 1),
        FileEntry("Other/old.mp3", False, 3, 1),
    ], InventoryStatus.COMPLETE)
    summary = protected_folder_summary([candidate], source, backup)
    assert summary.items[0]["present_on_phone"] is False
    assert summary.items[0]["present_on_backup"] is False
    assert summary.items[0]["backup_excluded_files"] == 0
    assert summary.non_protected_totals["backup"] == {
        "files": 2, "directories": 1, "total_bytes": 13,
    }

    exact_summary = protected_folder_summary([near_match], source, backup)
    assert exact_summary.items[0]["phone_excluded_files"] == 1
    assert exact_summary.items[0]["backup_excluded_files"] == 1
    assert exact_summary.non_protected_totals["backup"] == {
        "files": 1, "directories": 0, "total_bytes": 3,
    }
    filtered = exclude_protected_folders(source, [near_match])
    assert {e.rel_path for e in filtered.entries} == {"Other/song.mp3"}


def test_adoption_size_candidate_stays_adoption_and_requires_review():
    source = inventory(("new/song.mp3", 3, 1))
    backup = inventory(("old/song.mp3", 3, 1))
    plan = compare_inventories(source, backup, "s", "b")
    assert any(op.classification == Classification.POSSIBLE_MOVE.value
               and op.action == Action.REQUIRES_REVIEW.value for op in plan.operations)
    assert any(op.classification == Classification.BACKUP_ONLY_AT_ADOPTION.value
               and op.action == Action.SKIP.value for op in plan.operations)
    assert not actions(plan, Action.QUARANTINE_DELETE)
