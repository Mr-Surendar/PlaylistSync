import os
from pathlib import Path

import pytest

from playlistsync.dest.readonly_fs import ReadOnlyDestination
from playlistsync.errors import ReadOnlyViolation
from playlistsync.models import InventoryStatus


def snapshot(root: Path):
    return sorted((str(p.relative_to(root)), p.stat().st_size, p.stat().st_mtime_ns)
                  for p in root.rglob("*"))


@pytest.fixture
def backup(tmp_path):
    root = tmp_path / "My Playlist"
    (root / "Destiny").mkdir(parents=True)
    (root / "Destiny" / "a.mp3").write_bytes(b"x" * 10)
    (root / "இசை").mkdir()
    (root / "இசை" / "b.mp3").write_bytes(b"y" * 4)
    (root / ".playlistsync-quarantine").mkdir()
    (root / ".playlistsync-quarantine" / "old.mp3").write_bytes(b"q")
    return root


def test_enumerates_and_ignores_internal_dirs(backup):
    inv = ReadOnlyDestination(backup).enumerate()
    assert inv.status is InventoryStatus.COMPLETE
    assert {f.rel_path for f in inv.files} == {"Destiny/a.mp3", "இசை/b.mp3"}


def test_scan_changes_nothing_and_creates_nothing(backup):
    before = snapshot(backup)
    dest = ReadOnlyDestination(backup)
    dest.validate(); dest.enumerate()
    assert snapshot(backup) == before          # no temp files, no quarantine, no mtime change


def test_no_quarantine_created_when_absent(tmp_path):
    root = tmp_path / "b"; root.mkdir(); (root / "a.mp3").write_bytes(b"1")
    ReadOnlyDestination(root).enumerate()
    assert not (root / ".playlistsync-quarantine").exists()
    assert not (root / ".playlistsync-tmp").exists()


@pytest.mark.parametrize("op", ["write_file", "copy_in", "mkdir", "rename",
                                "delete", "quarantine"])
def test_every_mutator_raises(backup, op):
    before = snapshot(backup)
    with pytest.raises(ReadOnlyViolation):
        getattr(ReadOnlyDestination(backup), op)("a", "b")
    assert snapshot(backup) == before


def test_missing_drive_is_error_not_empty(tmp_path):
    inv = ReadOnlyDestination(tmp_path / "G_missing").enumerate()
    assert inv.status is InventoryStatus.ERROR and inv.errors
    assert not inv.can_support_deletions
    assert not (tmp_path / "G_missing").exists()   # never created


def test_root_must_be_directory(tmp_path):
    f = tmp_path / "file"; f.write_text("x")
    assert not ReadOnlyDestination(f).validate().ok


def test_overlap_with_app_data_rejected(backup):
    st = ReadOnlyDestination(backup, forbidden_roots=[backup / "Destiny"]).validate()
    assert not st.ok and "overlaps" in st.problems[0]


def test_symlink_not_followed(backup, tmp_path):
    secret = tmp_path / "secret"; secret.mkdir(); (secret / "s.mp3").write_bytes(b"s")
    try:
        (backup / "link").symlink_to(secret, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks unavailable")
    inv = ReadOnlyDestination(backup).enumerate()
    assert "link/s.mp3" not in {f.rel_path for f in inv.files}
    assert any("symlink" in w for w in inv.warnings)


@pytest.mark.skipif(os.name == "nt", reason="chmod semantics differ on Windows")
@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root ignores perms")
def test_unreadable_directory_makes_inventory_incomplete(backup):
    d = backup / "Destiny"; d.chmod(0)
    try:
        inv = ReadOnlyDestination(backup).enumerate()
        assert inv.status is InventoryStatus.INCOMPLETE
    finally:
        d.chmod(0o755)


def test_unsafe_name_flagged(backup):
    (backup / "bad.").write_bytes(b"1") if os.name != "nt" else None
    inv = ReadOnlyDestination(backup).enumerate()
    if os.name != "nt":
        assert inv.status is InventoryStatus.INCOMPLETE
