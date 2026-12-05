"""The transport-independent source contract.

The sync engine depends ONLY on this interface. ADB, MTP and the fake test
adapter all implement it. Adapters are strictly read-only by construction:
there is no write method on this interface.
"""
from __future__ import annotations

import threading
from abc import ABC, abstractmethod
from typing import Callable, Iterator

from ..models import Capabilities, DeviceInfo, FileEntry, Inventory

CancelToken = threading.Event
ProgressCallback = Callable[[int], None]  # called with entries seen so far
CHUNK_SIZE = 1024 * 1024


class SourceAdapter(ABC):
    @abstractmethod
    def capabilities(self) -> Capabilities:
        """Report demonstrated capabilities. Pessimistic by default."""

    @abstractmethod
    def discover(self) -> list[DeviceInfo]:
        """List candidate devices without touching their files."""

    @abstractmethod
    def is_connected(self) -> bool:
        """True only if the configured device is currently usable."""

    @abstractmethod
    def enumerate(
        self,
        cancel: CancelToken | None = None,
        progress: ProgressCallback | None = None,
    ) -> Inventory:
        """Recursively list the source root.

        MUST return an Inventory whose status honestly reflects completeness:
        any unreadable subtree, parse failure, disconnect or cancel means
        status != COMPLETE. Must never raise for partial failures.
        """

    @abstractmethod
    def stat(self, rel_path: str) -> FileEntry:
        """Metadata for one file. Raises PathNotFound vs AccessDenied
        distinctly."""

    @abstractmethod
    def open_read(self, rel_path: str) -> Iterator[bytes]:
        """Stream file content in bounded chunks."""

    @abstractmethod
    def source_hash(self, rel_path: str) -> str:
        """SHA-256 computed on the source side. Raises UnsupportedCapability
        if the transport cannot do this; callers must not fake it."""
