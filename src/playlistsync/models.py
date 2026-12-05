"""Transport-independent domain model.

Nothing here knows about ADB, MTP, Qt, or SQLite.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


class InventoryStatus(str, Enum):
    COMPLETE = "COMPLETE"
    INCOMPLETE = "INCOMPLETE"
    CANCELLED = "CANCELLED"
    SOURCE_DISCONNECTED = "SOURCE_DISCONNECTED"
    ERROR = "ERROR"


class VerificationStatus(str, Enum):
    """How much we actually know about a file's content."""
    METADATA_MATCHED = "METADATA_MATCHED"      # path+size(+mtime) agree; not proof
    CONTENT_VERIFIED = "CONTENT_VERIFIED"      # a real hash comparison succeeded
    CONTENT_UNVERIFIED = "CONTENT_UNVERIFIED"  # no hash available/computed
    POSSIBLY_CHANGED = "POSSIBLY_CHANGED"
    VERIFICATION_FAILED = "VERIFICATION_FAILED"


@dataclass(frozen=True)
class FileEntry:
    """One file or directory observed by an adapter.

    rel_path is POSIX-style ('Album/track.mp3'), validated, never absolute.
    mtime is whole seconds since the epoch, or None when the transport
    cannot supply a trustworthy value.
    sha256 is only set when it was really computed.
    """
    rel_path: str
    is_dir: bool
    size: int | None = None
    mtime: int | None = None
    sha256: str | None = None


@dataclass(frozen=True)
class Capabilities:
    """What a transport can *demonstrably* do. Defaults are pessimistic."""
    name: str
    can_enumerate: bool = False
    reliable_mtime: bool = False
    mtime_resolution_s: int | None = None
    can_stream_read: bool = False
    source_side_hash: bool = False
    notes: tuple[str, ...] = ()


@dataclass(frozen=True)
class DeviceInfo:
    identifier: str            # e.g. ADB serial
    state: str                 # 'device', 'unauthorized', 'offline', ...
    description: str = ""

    @property
    def usable(self) -> bool:
        return self.state == "device"


@dataclass
class Inventory:
    """A snapshot of a folder tree plus an honest statement of completeness."""
    entries: list[FileEntry] = field(default_factory=list)
    status: InventoryStatus = InventoryStatus.ERROR
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    duration_s: float = 0.0

    @property
    def files(self) -> list[FileEntry]:
        return [e for e in self.entries if not e.is_dir]

    @property
    def total_bytes(self) -> int:
        return sum(e.size or 0 for e in self.files)

    @property
    def can_support_deletions(self) -> bool:
        """Only a COMPLETE, error-free, non-empty inventory may ever be used
        to propose deletions. An empty result is treated as suspicious."""
        return (
            self.status is InventoryStatus.COMPLETE
            and not self.errors
            and len(self.files) > 0
        )
