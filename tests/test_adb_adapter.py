import hashlib
import shlex
import threading

import pytest
from conftest import ROOT, FakePhone

from playlistsync.errors import (AccessDenied, PathNotFound, TransportError,
                                 UnsafePath, UnsupportedCapability)
from playlistsync.models import InventoryStatus
from playlistsync.source.adb import AdbSourceAdapter


def adapter(phone, root=ROOT):
    return AdbSourceAdapter("SER123", root, spawner=phone)


def test_discover_parses_states(phone):
    phone.state = "unauthorized"
    devs = adapter(phone).discover()
    assert devs[0].identifier == "SER123" and not devs[0].usable


def test_enumerate_complete_with_unicode_and_spaces(phone):
    inv = adapter(phone).enumerate()
    assert inv.status is InventoryStatus.COMPLETE, inv.errors
    paths = {e.rel_path for e in inv.files}
    assert paths == {"Destiny/song one.mp3", "ILAYARAJA/இசை.mp3",
                     "In the world of U1/x.mp3"}
    assert inv.can_support_deletions


def test_permission_denied_makes_incomplete(phone):
    phone.denied_prefixes = (f"{ROOT}/Destiny",)
    inv = adapter(phone).enumerate()
    assert inv.status is InventoryStatus.INCOMPLETE
    assert any("Permission denied" in e for e in inv.errors)
    assert not inv.can_support_deletions


def test_disconnect_after_scan_is_not_complete(phone):
    phone.drop_after_enum = True
    inv = adapter(phone).enumerate()
    assert inv.status is InventoryStatus.SOURCE_DISCONNECTED


def test_not_connected(phone):
    phone.connected = False
    assert adapter(phone).enumerate().status is InventoryStatus.SOURCE_DISCONNECTED


def test_cancel_kills_process(phone):
    ev = threading.Event(); ev.set()
    inv = adapter(phone).enumerate(cancel=ev)
    assert inv.status is InventoryStatus.CANCELLED
    assert phone.procs[-1].killed


def test_empty_root_is_suspicious(phone):
    phone.files.clear()
    inv = adapter(phone).enumerate()
    assert inv.warnings and not inv.can_support_deletions


def test_hostile_root_cannot_inject_commands():
    evil = "/sdcard/x'; rm -rf /sdcard; echo '"
    seen = []

    class P:
        def __call__(self, argv, merge):
            seen.append(list(argv))
            from conftest import FakeProc
            if argv[3] == "get-state":
                return FakeProc(b"device\n")
            return FakeProc(b"")
    AdbSourceAdapter("S", evil, spawner=P()).enumerate()
    cmd = next(a[4] for a in seen if a[3] == "exec-out")
    tokens = shlex.split(cmd)           # what the device shell will see
    assert tokens[:2] == ["find", evil]  # hostile path stays ONE argument
    assert all(isinstance(x, str) for x in seen[0])


def test_hostile_relative_paths_rejected(phone):
    a = adapter(phone)
    for bad in ["../../data/x", "/etc/passwd", "a/../../b"]:
        with pytest.raises(UnsafePath):
            a.stat(bad)


def test_stat_missing_vs_denied(phone):
    phone.denied_prefixes = (f"{ROOT}/Destiny",)
    a = adapter(phone)
    with pytest.raises(PathNotFound):
        a.stat("nope.mp3")
    with pytest.raises(AccessDenied):
        a.stat("Destiny/song one.mp3")


def test_read_and_device_hash_agree(phone):
    a = adapter(phone)
    caps = a.probe()
    assert caps.source_side_hash and caps.can_enumerate
    data = b"".join(a.open_read("Destiny/song one.mp3"))
    assert hashlib.sha256(data).hexdigest() == a.source_hash("Destiny/song one.mp3")


def test_no_sha256sum_is_reported_not_faked(phone):
    phone.has_sha256sum = False
    a = adapter(phone)
    assert not a.probe().source_side_hash
    with pytest.raises(UnsupportedCapability):
        a.source_hash("Destiny/song one.mp3")


def test_short_read_detected(phone):
    a = adapter(phone)
    real = phone._dispatch

    def truncating(argv):
        p = real(argv)
        if argv[3] == "exec-out" and argv[4].startswith("cat"):
            from conftest import FakeProc
            return FakeProc(p.stdout.read()[:-1])
        return p
    phone._dispatch = truncating
    with pytest.raises(TransportError, match="short/long read"):
        b"".join(a.open_read("Destiny/song one.mp3"))


def test_only_readonly_device_commands_are_ever_issued(phone):
    a = adapter(phone)
    a.probe(); a.enumerate(); a.stat("Destiny/song one.mp3")
    b"".join(a.open_read("Destiny/song one.mp3")); a.source_hash("Destiny/song one.mp3")
    allowed = {"find", "stat", "cat", "sha256sum", "command"}
    for argv in phone.calls:
        if len(argv) > 4:
            assert shlex.split(argv[4])[0] in allowed, argv
        assert argv[0] == "adb"
