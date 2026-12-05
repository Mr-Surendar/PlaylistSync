import threading

import pytest

from playlistsync.errors import (AccessDenied, DeviceDisconnected, PathNotFound,
                                 UnsupportedCapability)
from playlistsync.models import InventoryStatus
from playlistsync.source.fake import FakeFile, FakeSource


def make(**kw):
    return FakeSource(files={
        "Destiny/a.mp3": FakeFile(b"x" * 5),
        "Destiny/b.mp3": FakeFile(b"y" * 7),
        "இசை/c.mp3": FakeFile(b"z"),
    }, **kw)


def test_complete_enumeration_and_dirs():
    inv = make().enumerate()
    assert inv.status is InventoryStatus.COMPLETE
    assert len(inv.files) == 3 and inv.total_bytes == 13
    assert {e.rel_path for e in inv.entries if e.is_dir} == {"Destiny", "இசை"}


def test_disconnect_mid_scan_is_not_complete():
    inv = make(disconnect_after=1).enumerate()
    assert inv.status is InventoryStatus.SOURCE_DISCONNECTED
    assert not inv.can_support_deletions


def test_not_connected_at_start():
    assert make(connected=False).enumerate().status is InventoryStatus.SOURCE_DISCONNECTED


def test_denied_subtree_makes_inventory_incomplete():
    inv = make(denied_prefixes={"Destiny/"}).enumerate()
    assert inv.status is InventoryStatus.INCOMPLETE and inv.errors
    assert not inv.can_support_deletions


def test_cancel():
    ev = threading.Event(); ev.set()
    assert make().enumerate(cancel=ev).status is InventoryStatus.CANCELLED


def test_unreliable_timestamps_reported_as_none():
    s = make(reliable_mtime=False)
    assert all(f.mtime is None for f in s.enumerate().files)
    assert not s.capabilities().reliable_mtime


def test_hash_unsupported_not_faked():
    s = make(supports_hash=False)
    with pytest.raises(UnsupportedCapability):
        s.source_hash("Destiny/a.mp3")


def test_missing_vs_denied_vs_disconnected():
    s = make(unreadable={"Destiny/b.mp3"})
    with pytest.raises(PathNotFound):
        s.stat("nope.mp3")
    with pytest.raises(AccessDenied):
        s.stat("Destiny/b.mp3")
    s.connected = False
    with pytest.raises(DeviceDisconnected):
        s.stat("Destiny/a.mp3")


def test_hash_and_stream_match():
    import hashlib
    s = make()
    data = b"".join(s.open_read("Destiny/a.mp3"))
    assert hashlib.sha256(data).hexdigest() == s.source_hash("Destiny/a.mp3")


def test_empty_source_is_suspicious():
    inv = FakeSource().enumerate()
    assert inv.status is InventoryStatus.COMPLETE
    assert not inv.can_support_deletions   # empty never authorises deletions
