"""Read-only Windows/POSIX filesystem destination.

The read-only guarantee is structural:
  * this class only ever calls os.scandir / os.stat / os.access(R_OK);
  * every mutator raises ReadOnlyViolation unconditionally;
  * validation NEVER probes writability by creating a file.
A future write-capable adapter must be a different class, constructed only
from an explicit allowlist (Milestone 4+), so a config or drive-letter
mistake cannot turn this one into a writer.
"""
from __future__ import annotations

import os
import time
from pathlib import Path

from ..errors import ReadOnlyViolation
from ..models import FileEntry, Inventory, InventoryStatus
from ..paths import validate_relative
from ..source.base import CancelToken, ProgressCallback
from .base import DestinationAdapter, DestinationStatus

# Names PlaylistSync itself may create inside a backup in later milestones.
# They must never be mistaken for music.
INTERNAL_NAMES = frozenset({".playlistsync-quarantine", ".playlistsync-tmp"})


def volume_identity(path: Path) -> str | None:
    """Windows volume serial+label for drive-letter-change detection.
    Returns None on other platforms or on failure (never invented)."""
    if os.name != "nt":
        return None
    try:
        import ctypes
        anchor = path.resolve().anchor or str(path)
        label = ctypes.create_unicode_buffer(261)
        serial = ctypes.c_uint32()
        ok = ctypes.windll.kernel32.GetVolumeInformationW(  # type: ignore[attr-defined]
            ctypes.c_wchar_p(anchor), label, 261, ctypes.byref(serial),
            None, None, None, 0)
        return f"{serial.value:08X}:{label.value}" if ok else None
    except Exception:
        return None


class ReadOnlyDestination(DestinationAdapter):
    def __init__(self, root: str | Path,
                 forbidden_roots: list[Path] | None = None,
                 expected_volume_identity: str | None = None) -> None:
        self.root = Path(root)
        self.forbidden = [p.resolve() for p in (forbidden_roots or [])]
        self.expected_identity = expected_volume_identity

    # ---- validation (no writes, ever) -------------------------------------
    def validate(self) -> DestinationStatus:
        problems: list[str] = []
        ident = None
        if not self.root.exists():
            problems.append(f"destination does not exist: {self.root}")
        elif not self.root.is_dir():
            problems.append("destination is not a directory")
        elif not os.access(self.root, os.R_OK | os.X_OK):
            problems.append("destination is not readable")
        else:
            ident = volume_identity(self.root)
            if (self.expected_identity and ident
                    and ident != self.expected_identity):
                problems.append(
                    f"volume identity changed (expected {self.expected_identity}, "
                    f"found {ident}): wrong drive?")
            resolved = self.root.resolve()
            for f in self.forbidden:
                if resolved == f or f in resolved.parents or resolved in f.parents:
                    problems.append(f"destination overlaps application data: {f}")
        return DestinationStatus(not problems, str(self.root), problems, ident)

    # ---- enumeration ------------------------------------------------------
    def enumerate(self, cancel: CancelToken | None = None,
                  progress: ProgressCallback | None = None) -> Inventory:
        inv = Inventory()
        t0 = time.monotonic()
        status = self.validate()
        if not status.ok:
            inv.errors.extend(status.problems)
            inv.status = InventoryStatus.ERROR
            return inv
        stack: list[tuple[Path, str]] = [(self.root, "")]
        seen = 0
        while stack:
            if cancel is not None and cancel.is_set():
                inv.status = InventoryStatus.CANCELLED
                return inv
            directory, prefix = stack.pop()
            try:
                it = list(os.scandir(directory))
            except OSError as exc:
                inv.errors.append(f"cannot read directory {prefix or '.'}: {exc}")
                continue
            for e in it:
                if e.name in INTERNAL_NAMES:
                    continue
                rel = f"{prefix}{e.name}"
                try:
                    if e.is_symlink():
                        inv.warnings.append(f"symlink skipped: {rel}")
                        continue
                    validate_relative(rel)
                    if e.is_dir(follow_symlinks=False):
                        inv.entries.append(FileEntry(rel, True))
                        stack.append((Path(e.path), rel + "/"))
                    elif e.is_file(follow_symlinks=False):
                        st = e.stat(follow_symlinks=False)
                        inv.entries.append(FileEntry(
                            rel, False, st.st_size, int(st.st_mtime)))
                        seen += 1
                        if progress and seen % 200 == 0:
                            progress(seen)
                except Exception as exc:  # unsafe name, stat failure, ...
                    inv.errors.append(f"{rel}: {exc}")
        if progress:
            progress(seen)
        inv.duration_s = time.monotonic() - t0
        inv.status = (InventoryStatus.INCOMPLETE if inv.errors
                      else InventoryStatus.COMPLETE)
        return inv

    # ---- mutators: deliberately impossible ---------------------------------
    def _deny(self, *_a: object, **_k: object) -> None:
        raise ReadOnlyViolation(
            "ReadOnlyDestination cannot modify the backup (Milestones 1-3)")

    write_file = copy_in = mkdir = rename = delete = quarantine = _deny
