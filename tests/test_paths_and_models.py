import pytest

from playlistsync.errors import UnsafePath
from playlistsync.models import FileEntry, Inventory, InventoryStatus
from playlistsync.paths import safe_join, validate_relative


@pytest.mark.parametrize("bad", [
    "", "/etc/passwd", "../x", "a/../b", "a//b", "a/./b", "C:/x", "a\\b",
    "a/b?.mp3", "CON.mp3", "a/nul", "trailing.dot.", "space ", "a/\x00b",
])
def test_unsafe_paths_rejected(bad):
    with pytest.raises(UnsafePath):
        validate_relative(bad)


@pytest.mark.parametrize("good", [
    "Destiny/song one.mp3", "ILAYARAJA/இசை.mp3", "In the world of U1 -Mp3/a.mp3",
])
def test_unicode_and_spaces_ok(good):
    assert validate_relative(good) == good


def test_safe_join_stays_inside(tmp_path):
    assert safe_join(tmp_path, "a/b.mp3") == tmp_path / "a" / "b.mp3"
    with pytest.raises(UnsafePath):
        safe_join(tmp_path, "../escape.mp3")


def test_symlink_escape_blocked(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    root = tmp_path / "root"
    root.mkdir()
    try:
        (root / "link").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks unavailable")
    with pytest.raises(UnsafePath):
        safe_join(root, "link/file.mp3")


def test_deletion_gate():
    f = FileEntry("a.mp3", False, 1, 1)
    assert Inventory([f], InventoryStatus.COMPLETE).can_support_deletions
    for status in (InventoryStatus.INCOMPLETE, InventoryStatus.CANCELLED,
                   InventoryStatus.SOURCE_DISCONNECTED, InventoryStatus.ERROR):
        assert not Inventory([f], status).can_support_deletions
    assert not Inventory([], InventoryStatus.COMPLETE).can_support_deletions  # empty
    assert not Inventory([f], InventoryStatus.COMPLETE, errors=["x"]).can_support_deletions
