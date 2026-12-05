"""ADB source adapter (read-only).

Safety properties
-----------------
* No host shell is ever used: adb is invoked with an argv list.
* The one string that reaches the *device* shell is built exclusively from
  fixed command text plus ``shlex.quote``-d paths. A path can therefore never
  become a command.
* Only read-only device commands are issued: ``find``, ``stat``,
  ``sha256sum``, ``cat``, ``command -v``. Nothing writes to the phone.
* Anything unparseable or erroring during enumeration marks the inventory
  INCOMPLETE, which forbids deletion proposals downstream.
* Missing vs. denied is decided from the device's own error text
  (``No such file`` vs ``Permission denied``), never inferred from emptiness.

Whether these commands behave on a given Android build (toybox version,
scoped-storage restrictions on the SD card) is *unverified until the
diagnostic has been run on the real phone*.
"""
from __future__ import annotations

import re
import shlex
import subprocess
import tempfile
import threading
import time
from typing import BinaryIO, Callable, Iterator, Protocol, Sequence

from ..errors import (AccessDenied, DeviceDisconnected, PathNotFound,
                      TransportError, TransportTimeout, UnsafePath,
                      UnsupportedCapability)
from ..models import (Capabilities, DeviceInfo, FileEntry, Inventory,
                      InventoryStatus)
from ..paths import validate_relative
from .base import CHUNK_SIZE, CancelToken, ProgressCallback, SourceAdapter

_MAX_RECORDED_ERRORS = 200
_STAT_FMT = "%F|%s|%Y|%n"
_STAT_LINE = re.compile(r"^([a-z ]+)\|(\d+)\|(\d+)\|(.+)$")
_DISCONNECT_MARKERS = ("device offline", "no devices/emulators",
                       "not found", "closed", "device unauthorized",
                       "protocol fault", "more than one device")


class ProcessLike(Protocol):
    stdout: BinaryIO

    def wait(self, timeout: float | None = None) -> int: ...
    def kill(self) -> None: ...
    def stderr_text(self) -> str: ...


Spawner = Callable[[Sequence[str], bool], ProcessLike]


class _PopenProcess:
    """Thin wrapper over subprocess.Popen satisfying ProcessLike."""

    def __init__(self, argv: Sequence[str], merge_stderr: bool) -> None:
        self._err = None if merge_stderr else tempfile.TemporaryFile()
        try:
            self._p = subprocess.Popen(  # noqa: S603 (argv list, no shell)
                list(argv), stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT if merge_stderr else self._err,
                shell=False)
        except FileNotFoundError as exc:
            raise TransportError(f"adb executable not found: {argv[0]!r}") from exc
        assert self._p.stdout is not None
        self.stdout = self._p.stdout

    def wait(self, timeout: float | None = None) -> int:
        return self._p.wait(timeout)

    def kill(self) -> None:
        try:
            self._p.kill()
        except ProcessLookupError:
            pass

    def stderr_text(self) -> str:
        if self._err is None:
            return ""
        self._err.seek(0)
        return self._err.read().decode("utf-8", "replace")


def default_spawner(argv: Sequence[str], merge_stderr: bool) -> ProcessLike:
    return _PopenProcess(argv, merge_stderr)


def _looks_disconnected(text: str) -> bool:
    low = text.lower()
    return any(m in low for m in _DISCONNECT_MARKERS)


def _classify(text: str, rel: str) -> TransportError:
    low = text.lower()
    if _looks_disconnected(text) and "no such file" not in low:
        return DeviceDisconnected(text.strip() or "device unavailable")
    if "permission denied" in low or "operation not permitted" in low:
        return AccessDenied(f"{rel}: {text.strip()}")
    if "no such file" in low:
        return PathNotFound(f"{rel}: {text.strip()}")
    return TransportError(f"{rel}: {text.strip() or 'unknown failure'}")


class AdbSourceAdapter(SourceAdapter):
    def __init__(self, serial: str, root: str, adb_path: str = "adb",
                 spawner: Spawner = default_spawner,
                 timeout_s: float = 60.0) -> None:
        if not root.startswith("/"):
            raise UnsafePath("ADB root must be an absolute Android path")
        self.serial = serial
        self.root = root.rstrip("/") or "/"
        self.adb = adb_path
        self._spawn = spawner
        self.timeout_s = timeout_s
        self._caps: Capabilities | None = None

    # ---- command plumbing -------------------------------------------------
    def _argv(self, *args: str) -> list[str]:
        return [self.adb, "-s", self.serial, *args]

    def _abs(self, rel: str) -> str:
        return f"{self.root}/{validate_relative(rel)}"

    def _run(self, argv: Sequence[str], merge: bool = False,
             timeout: float | None = None) -> tuple[int, bytes, str]:
        """Run to completion with a hard timeout. Returns (rc, stdout, stderr)."""
        proc = self._spawn(argv, merge)
        timed_out = threading.Event()

        def _kill() -> None:
            timed_out.set()
            proc.kill()

        timer = threading.Timer(timeout or self.timeout_s, _kill)
        timer.start()
        try:
            out = proc.stdout.read()
            rc = proc.wait()
        finally:
            timer.cancel()
        if timed_out.is_set():
            raise TransportTimeout(f"command timed out: {' '.join(argv[:4])} ...")
        return rc, out, proc.stderr_text()

    # ---- discovery / connection ------------------------------------------
    def discover(self) -> list[DeviceInfo]:
        rc, out, err = self._run([self.adb, "devices", "-l"], merge=True)
        if rc != 0:
            raise TransportError(f"adb devices failed: {out.decode('utf-8','replace')}")
        devices: list[DeviceInfo] = []
        for line in out.decode("utf-8", "replace").splitlines():
            line = line.strip()
            if (not line or line.startswith("List of devices")
                    or line.startswith("*")):
                continue
            parts = line.split(None, 2)
            if len(parts) >= 2:
                devices.append(DeviceInfo(parts[0], parts[1],
                                          parts[2] if len(parts) > 2 else ""))
        return devices

    def is_connected(self) -> bool:
        try:
            rc, out, _ = self._run(self._argv("get-state"), merge=True, timeout=10)
        except TransportError:
            return False
        return rc == 0 and out.decode("utf-8", "replace").strip() == "device"

    # ---- capability probe -------------------------------------------------
    def probe(self) -> Capabilities:
        """Actually test what the device supports (read-only commands)."""
        notes: list[str] = []

        def has(cmd: str) -> bool:
            try:
                rc, out, _ = self._run(
                    self._argv("shell", f"command -v {shlex.quote(cmd)}"),
                    merge=True, timeout=15)
            except TransportError:
                return False
            return rc == 0 and bool(out.strip())

        can_enum = has("find") and has("stat")
        can_hash = has("sha256sum")
        can_read = has("cat")
        if not can_enum:
            notes.append("device lacks find and/or stat")
        if not can_hash:
            notes.append("no sha256sum on device: source-side hashing unavailable")
        self._caps = Capabilities(
            name="adb", can_enumerate=can_enum, reliable_mtime=can_enum,
            mtime_resolution_s=1 if can_enum else None,
            can_stream_read=can_read, source_side_hash=can_hash,
            notes=tuple(notes))
        return self._caps

    def capabilities(self) -> Capabilities:
        return self._caps or Capabilities(
            name="adb", notes=("not probed yet; call probe()",))

    # ---- enumeration ------------------------------------------------------
    def enumerate(self, cancel: CancelToken | None = None,
                  progress: ProgressCallback | None = None) -> Inventory:
        inv = Inventory()
        t0 = time.monotonic()

        def err(msg: str) -> None:
            if len(inv.errors) < _MAX_RECORDED_ERRORS:
                inv.errors.append(msg)
            elif len(inv.errors) == _MAX_RECORDED_ERRORS:
                inv.errors.append("further errors suppressed")

        if not self.is_connected():
            inv.status = InventoryStatus.SOURCE_DISCONNECTED
            inv.errors.append("device not connected")
            return inv

        cmd = (f"find {shlex.quote(self.root)} "
               f"-exec stat -c {shlex.quote(_STAT_FMT)} {{}} +")
        proc = self._spawn(self._argv("exec-out", cmd), True)
        cancelled = False
        kill_timer = threading.Timer(3600, proc.kill)  # absolute safety net
        kill_timer.start()
        prefix = self.root + "/"
        try:
            for raw in proc.stdout:
                if cancel is not None and cancel.is_set():
                    cancelled = True
                    proc.kill()
                    break
                try:
                    line = raw.decode("utf-8").rstrip("\n").rstrip("\r")
                except UnicodeDecodeError:
                    err("undecodable (non-UTF-8) path in listing")
                    continue
                if not line:
                    continue
                m = _STAT_LINE.match(line)
                if not m:
                    err(f"unparsed output: {line[:200]}")
                    continue
                ftype, size, mtime, path = m.groups()
                if path == self.root:
                    continue
                if not path.startswith(prefix):
                    err(f"entry outside root: {path[:200]}")
                    continue
                if ftype == "symbolic link":
                    inv.warnings.append(f"symlink skipped: {path[len(prefix):]}")
                    continue
                is_dir = ftype == "directory"
                if not is_dir and not ftype.startswith("regular"):
                    inv.warnings.append(f"special file skipped ({ftype}): "
                                        f"{path[len(prefix):]}")
                    continue
                try:
                    rel = validate_relative(path[len(prefix):])
                except UnsafePath as exc:
                    err(f"unsafe name: {exc}")
                    continue
                inv.entries.append(FileEntry(
                    rel, is_dir, None if is_dir else int(size),
                    None if is_dir else int(mtime)))
                if progress and len(inv.entries) % 200 == 0:
                    progress(len(inv.entries))
            rc = proc.wait()
        finally:
            kill_timer.cancel()
        inv.duration_s = time.monotonic() - t0
        if progress:
            progress(len(inv.entries))

        if cancelled:
            inv.status = InventoryStatus.CANCELLED
        elif not self.is_connected():
            inv.status = InventoryStatus.SOURCE_DISCONNECTED
            err("device disconnected during or right after scan")
        elif rc != 0:
            err(f"find/stat exited with status {rc}")
            inv.status = InventoryStatus.INCOMPLETE
        elif inv.errors:
            inv.status = InventoryStatus.INCOMPLETE
        else:
            inv.status = InventoryStatus.COMPLETE
        if not inv.files and inv.status is InventoryStatus.COMPLETE:
            inv.warnings.append("source root contains zero files; "
                                "treated as suspicious, not as 'all deleted'")
        return inv

    # ---- single-file operations ------------------------------------------
    def stat(self, rel_path: str) -> FileEntry:
        path = self._abs(rel_path)
        rc, out, err = self._run(self._argv(
            "exec-out", f"stat -c {shlex.quote(_STAT_FMT)} {shlex.quote(path)}"),
            merge=True)
        text = out.decode("utf-8", "replace")
        m = _STAT_LINE.match(text.strip().splitlines()[0]) if text.strip() else None
        if rc != 0 or not m:
            raise _classify(text or err, rel_path)
        ftype, size, mtime, _ = m.groups()
        is_dir = ftype == "directory"
        return FileEntry(rel_path, is_dir, None if is_dir else int(size),
                         None if is_dir else int(mtime))

    def open_read(self, rel_path: str) -> Iterator[bytes]:
        entry = self.stat(rel_path)
        if entry.is_dir:
            raise TransportError(f"{rel_path} is a directory")
        path = self._abs(rel_path)
        proc = self._spawn(self._argv("exec-out", f"cat {shlex.quote(path)}"),
                           False)
        total = 0
        try:
            while True:
                chunk = proc.stdout.read(CHUNK_SIZE)
                if not chunk:
                    break
                total += len(chunk)
                yield chunk
            rc = proc.wait()
        except GeneratorExit:
            proc.kill()
            raise
        if rc != 0:
            raise _classify(proc.stderr_text(), rel_path)
        if total != entry.size:
            raise TransportError(
                f"short/long read for {rel_path}: got {total}, stat said {entry.size}")

    def source_hash(self, rel_path: str) -> str:
        if self._caps is not None and not self._caps.source_side_hash:
            raise UnsupportedCapability("device has no sha256sum")
        path = self._abs(rel_path)
        rc, out, err = self._run(
            self._argv("exec-out", f"sha256sum {shlex.quote(path)}"),
            merge=True, timeout=max(self.timeout_s, 600))
        text = out.decode("utf-8", "replace").strip()
        if "not found" in text.lower() and "sha256sum" in text.lower():
            raise UnsupportedCapability("sha256sum not found on device")
        token = text.split()[0] if text else ""
        if rc != 0 or not re.fullmatch(r"[0-9a-f]{64}", token):
            raise _classify(text or err, rel_path)
        return token
