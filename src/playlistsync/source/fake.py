"""Deterministic in-memory source for tests and demo mode.

Fault injection knobs let tests reproduce disconnects, missing hashing,
unreliable timestamps, unreadable files and incomplete scans without a phone.
"""
from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass, field
from typing import Iterator

from ..errors import (AccessDenied, DeviceDisconnected, PathNotFound,
                      UnsupportedCapability)
from ..models import (Capabilities, DeviceInfo, FileEntry, Inventory,
                      InventoryStatus)
from ..paths import validate_relative
from .base import CHUNK_SIZE, CancelToken, ProgressCallback, SourceAdapter


@dataclass
class FakeFile:
    content: bytes
    mtime: int = 1_700_000_000


@dataclass
class FakeSource(SourceAdapter):
    files: dict[str, FakeFile] = field(default_factory=dict)
    connected: bool = True
    supports_hash: bool = True
    reliable_mtime: bool = True
    unreadable: set[str] = field(default_factory=set)
    disconnect_after: int | None = None   # drop connection after N entries
    denied_prefixes: set[str] = field(default_factory=set)

    def capabilities(self) -> Capabilities:
        return Capabilities(
            name="fake", can_enumerate=True,
            reliable_mtime=self.reliable_mtime,
            mtime_resolution_s=1 if self.reliable_mtime else None,
            can_stream_read=True, source_side_hash=self.supports_hash)

    def discover(self) -> list[DeviceInfo]:
        return [DeviceInfo("FAKE0001", "device" if self.connected else "offline",
                           "Fake phone")]

    def is_connected(self) -> bool:
        return self.connected

    def enumerate(self, cancel: CancelToken | None = None,
                  progress: ProgressCallback | None = None) -> Inventory:
        inv = Inventory()
        t0 = time.monotonic()
        if not self.connected:
            inv.status = InventoryStatus.SOURCE_DISCONNECTED
            inv.errors.append("device not connected")
            return inv
        dirs: set[str] = set()
        seen = 0
        for rel in sorted(self.files):
            if cancel is not None and cancel.is_set():
                inv.status = InventoryStatus.CANCELLED
                return inv
            if self.disconnect_after is not None and seen >= self.disconnect_after:
                self.connected = False
                inv.status = InventoryStatus.SOURCE_DISCONNECTED
                inv.errors.append("device disconnected during scan")
                return inv
            if any(rel.startswith(p) for p in self.denied_prefixes):
                inv.errors.append(f"access denied: {rel}")
                continue
            validate_relative(rel)
            parts = rel.split("/")
            for i in range(1, len(parts)):
                dirs.add("/".join(parts[:i]))
            f = self.files[rel]
            inv.entries.append(FileEntry(
                rel, False, len(f.content),
                f.mtime if self.reliable_mtime else None))
            seen += 1
            if progress:
                progress(seen)
        inv.entries.extend(FileEntry(d, True) for d in sorted(dirs))
        inv.status = (InventoryStatus.INCOMPLETE if inv.errors
                      else InventoryStatus.COMPLETE)
        inv.duration_s = time.monotonic() - t0
        return inv

    def _get(self, rel: str) -> FakeFile:
        if not self.connected:
            raise DeviceDisconnected("device not connected")
        if rel in self.unreadable or any(rel.startswith(p)
                                         for p in self.denied_prefixes):
            raise AccessDenied(rel)
        if rel not in self.files:
            raise PathNotFound(rel)
        return self.files[rel]

    def stat(self, rel_path: str) -> FileEntry:
        f = self._get(rel_path)
        return FileEntry(rel_path, False, len(f.content),
                         f.mtime if self.reliable_mtime else None)

    def open_read(self, rel_path: str) -> Iterator[bytes]:
        data = self._get(rel_path).content
        for i in range(0, len(data), CHUNK_SIZE):
            yield data[i:i + CHUNK_SIZE]

    def source_hash(self, rel_path: str) -> str:
        if not self.supports_hash:
            raise UnsupportedCapability("fake source configured without hashing")
        return hashlib.sha256(self._get(rel_path).content).hexdigest()
