"""Fake Android device behind the ADB adapter's Spawner seam."""
from __future__ import annotations

import hashlib
import io
import shlex
from dataclasses import dataclass, field

import pytest


class FakeProc:
    def __init__(self, out: bytes, rc: int = 0, err: str = "") -> None:
        self.stdout = io.BytesIO(out)
        self._rc, self._err, self.killed = rc, err, False

    def wait(self, timeout=None) -> int:
        return self._rc

    def kill(self) -> None:
        self.killed = True

    def stderr_text(self) -> str:
        return self._err


@dataclass
class FakePhone:
    files: dict[str, bytes] = field(default_factory=dict)  # absolute path -> data
    mtime: int = 1_700_000_000
    connected: bool = True
    state: str = "device"
    denied_prefixes: tuple[str, ...] = ()
    has_sha256sum: bool = True
    drop_after_enum: bool = False
    calls: list[list[str]] = field(default_factory=list)
    procs: list[FakeProc] = field(default_factory=list)

    def _dirs(self, root: str) -> set[str]:
        d = {root}
        for p in self.files:
            parts = p.split("/")
            for i in range(len(root.split("/")) + 1, len(parts)):
                d.add("/".join(parts[:i]))
        return d

    def __call__(self, argv, merge):
        argv = list(argv)
        self.calls.append(argv)
        p = self._dispatch(argv)
        self.procs.append(p)
        return p

    def _dispatch(self, argv):
        if argv[1] == "devices":
            return FakeProc(f"List of devices attached\nSER123\t{self.state} "
                            f"usb:1 model:Redmi_Note_11\n\n".encode())
        if not self.connected:
            return FakeProc(b"error: device offline\n", 1)
        sub = argv[3]
        if sub == "get-state":
            return FakeProc(b"device\n" if self.state == "device" else b"offline\n")
        cmd = argv[4]
        tok = shlex.split(cmd)
        if sub == "shell" and tok[:2] == ["command", "-v"]:
            if tok[2] == "sha256sum" and not self.has_sha256sum:
                return FakeProc(b"", 1)
            return FakeProc(f"/system/bin/{tok[2]}\n".encode())
        if tok[0] == "find":
            root = tok[1]
            lines, rc = [], 0
            for d in sorted(self._dirs(root)):
                lines.append(f"directory|4096|{self.mtime}|{d}")
            for path, data in sorted(self.files.items()):
                if any(path.startswith(x) for x in self.denied_prefixes):
                    lines.append(f"find: '{path}': Permission denied")
                    rc = 1
                    continue
                lines.append(f"regular file|{len(data)}|{self.mtime}|{path}")
            if self.drop_after_enum:
                self.connected = False
            return FakeProc(("\n".join(lines) + "\n").encode(), rc)
        if tok[0] == "stat":
            path = tok[-1]
            if any(path.startswith(x) for x in self.denied_prefixes):
                return FakeProc(f"stat: '{path}': Permission denied\n".encode(), 1)
            if path not in self.files:
                return FakeProc(
                    f"stat: '{path}': No such file or directory\n".encode(), 1)
            return FakeProc(
                f"regular file|{len(self.files[path])}|{self.mtime}|{path}\n".encode())
        if tok[0] == "cat":
            return FakeProc(self.files[tok[1]])
        if tok[0] == "sha256sum":
            if not self.has_sha256sum:
                return FakeProc(b"sh: sha256sum: not found\n", 127)
            h = hashlib.sha256(self.files[tok[1]]).hexdigest()
            return FakeProc(f"{h}  {tok[1]}\n".encode())
        return FakeProc(b"unknown\n", 1)


@pytest.fixture
def phone() -> FakePhone:
    root = "/storage/F002-EAF4/My Playlist"
    return FakePhone(files={
        f"{root}/Destiny/song one.mp3": b"aaa" * 10,
        f"{root}/ILAYARAJA/இசை.mp3": b"bbb" * 20,
        f"{root}/In the world of U1/x.mp3": b"ccc",
    })


ROOT = "/storage/F002-EAF4/My Playlist"
