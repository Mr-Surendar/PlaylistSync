"""Allowlist-only filesystem destination for synthetic/demo execution.

This writer is intentionally separate from ReadOnlyDestination. It refuses
the configured real backup, its volume, broad drive roots, and app data/report
locations before exposing any mutation helpers.
"""
from __future__ import annotations

import os
import sqlite3
import tempfile
from pathlib import Path
from typing import Callable, Iterable
from urllib.parse import quote

from ..errors import DestinationError, UnsafePath
from ..paths import safe_join, validate_relative
from .readonly_fs import INTERNAL_NAMES, volume_identity

REAL_BACKUP_ROOT = Path(r"G:\My Playlist")
REAL_BACKUP_VOLUME_ROOT = Path("G:\\")


def _resolved(path: Path) -> Path:
    return path.expanduser().resolve(strict=False)


def _overlaps(a: Path, b: Path) -> bool:
    return a == b or a in b.parents or b in a.parents


def _managed_denied_roots() -> list[Path]:
    roots = [REAL_BACKUP_ROOT, REAL_BACKUP_VOLUME_ROOT]
    appdata = os.environ.get("APPDATA")
    if appdata:
        roots.append(Path(appdata) / "PlaylistSync")
    else:
        roots.append(Path.home() / "AppData" / "Roaming" / "PlaylistSync")
    roots.append(Path(tempfile.gettempdir()) / "PlaylistSync" / "reports")
    return [_resolved(root) for root in roots]


def protected_backup_volume_identity() -> str | None:
    """Return G:'s current volume identity without enumerating its contents."""
    if os.name != "nt":
        return None
    return volume_identity(REAL_BACKUP_VOLUME_ROOT)


def protected_backup_volume_identities() -> set[str]:
    """Include G:'s current identity and any previously measured backup identity."""
    identities: set[str] = set()
    current = protected_backup_volume_identity()
    if current:
        identities.add(current)
    if os.name != "nt":
        return identities

    appdata = Path(os.environ.get(
        "APPDATA", str(Path.home() / "AppData" / "Roaming")))
    database = appdata / "PlaylistSync" / "playlistsync.sqlite3"
    if not database.exists():
        return identities
    uri_path = quote(database.resolve().as_posix(), safe="/:")
    try:
        with sqlite3.connect(f"file:{uri_path}?mode=ro", uri=True) as connection:
            row = connection.execute(
                """SELECT bi.volume_identity
                FROM backup_inventory bi
                JOIN inventory_snapshots snapshot ON snapshot.id = bi.inventory_id
                WHERE snapshot.root = ?
                ORDER BY snapshot.created_at DESC LIMIT 1""",
                (str(REAL_BACKUP_ROOT),)).fetchone()
    except sqlite3.Error as exc:
        raise DestinationError(
            f"cannot read the saved real-backup volume identity; "
            f"refusing writable destination: {exc}") from exc
    if row is not None:
        if not row[0]:
            raise DestinationError(
                "saved real-backup volume identity is missing; "
                "refusing writable destination")
        identities.add(str(row[0]))
    return identities


class WritableDestination:
    """A narrowly-scoped writer constructed with an explicit root allowlist."""

    def __init__(
        self,
        root: str | Path,
        *,
        allowed_roots: Iterable[str | Path],
        expected_volume_identity: str | None = None,
        denied_volume_identities: Iterable[str] = (),
        denied_roots: Iterable[str | Path] = (),
        real_backup_authorization: object | None = None,
        authorization_signature_verifier: Callable[[object], bool] | None = None,
        authorization_write_gate: Callable[
            [object, Path, str], bool] | None = None,
    ) -> None:
        requested_root = Path(root).expanduser()
        requested_allowlist = tuple(Path(item).expanduser() for item in allowed_roots)
        if not requested_root.is_absolute():
            raise UnsafePath("writable destination must be an absolute path")
        if any(not item.is_absolute() for item in requested_allowlist):
            raise UnsafePath("every writable allowlist root must be absolute")
        roots = tuple(_resolved(item) for item in requested_allowlist)
        if not roots:
            raise UnsafePath("WritableDestination requires an explicit non-empty allowlist")
        self.root = _resolved(requested_root)
        self.allowed_roots = roots
        self.expected_volume_identity = expected_volume_identity
        self.real_backup_authorization = real_backup_authorization
        self.authorization_signature_verifier = authorization_signature_verifier
        self.authorization_write_gate = authorization_write_gate
        self.denied_roots = _managed_denied_roots()
        self.add_denied_roots(denied_roots)
        self.denied_volume_identities = {
            identity for identity in denied_volume_identities if identity
        }
        current_backup_identity = protected_backup_volume_identity()
        if (os.name == "nt" and REAL_BACKUP_VOLUME_ROOT.exists()
                and not current_backup_identity):
            raise DestinationError(
                "cannot identify the real backup volume; refusing writable destination")
        self.denied_volume_identities.update(
            protected_backup_volume_identities())
        for allowed in roots:
            if allowed.anchor and allowed == Path(allowed.anchor):
                raise UnsafePath("drive roots cannot be writable allowlist roots")
            for denied in self.denied_roots:
                if _overlaps(allowed, denied):
                    if self._is_real_backup_denied_root(allowed, denied):
                        continue
                    raise UnsafePath(
                        f"allowlist root overlaps a denied application/media root: {denied}")
            if (os.name == "nt" and allowed.drive.casefold() == "g:"
                    and not self._has_real_backup_binding(allowed)):
                raise UnsafePath("the real backup drive G: cannot be allowlisted")
            identity = volume_identity(allowed) if allowed.exists() else None
            if (identity is not None and identity in self.denied_volume_identities
                    and not self._has_real_backup_binding(allowed, identity)):
                raise UnsafePath("allowlist root is on the protected real-backup volume")

    def add_denied_roots(self, roots: Iterable[str | Path]) -> None:
        self.denied_roots.extend(_resolved(Path(root)) for root in roots)

    def validate(self) -> str:
        if not self.root.is_absolute():
            raise UnsafePath("writable destination must be an absolute path")
        if self.root.anchor and self.root == Path(self.root.anchor):
            raise UnsafePath("drive roots are never writable destinations")
        if not any(self.root == allowed or allowed in self.root.parents
                   for allowed in self.allowed_roots):
            raise UnsafePath(f"destination is outside the explicit allowlist: {self.root}")
        for denied in self.denied_roots:
            if _overlaps(self.root, denied):
                if self._is_real_backup_denied_root(self.root, denied):
                    continue
                raise UnsafePath(f"destination overlaps a denied application/media root: {denied}")
        if (os.name == "nt" and self.root.drive.casefold() == "g:"
                and not self._has_real_backup_binding(self.root)):
            raise UnsafePath("the real backup drive G: is denied")
        if self.root.is_symlink() or not self.root.exists() or not self.root.is_dir():
            raise DestinationError(f"writable destination is missing or not a directory: {self.root}")

        identity = volume_identity(self.root)
        if (identity is not None and identity in self.denied_volume_identities
                and not self._has_real_backup_binding(self.root, identity, active=True)):
            raise UnsafePath("destination is on the protected real-backup volume")
        if (self.expected_volume_identity is not None
                and identity != self.expected_volume_identity):
            raise DestinationError(
                "destination volume identity changed or is unavailable "
                f"(expected {self.expected_volume_identity!r}, found {identity!r})")
        return identity or ""

    def _has_real_backup_binding(
        self, root: Path, identity: str | None = None, *, active: bool = False,
    ) -> bool:
        authorization = self.real_backup_authorization
        if (authorization is None or self.authorization_signature_verifier is None
                or not self.authorization_signature_verifier(authorization)):
            return False
        if (_resolved(Path(getattr(authorization, "backup_root", ""))) != root
                or self.expected_volume_identity
                != getattr(authorization, "volume_identity", None)
                or not any(allowed == root for allowed in self.allowed_roots)):
            return False
        if identity is not None and identity != getattr(
                authorization, "volume_identity", None):
            return False
        if active:
            return bool(
                self.authorization_write_gate is not None
                and self.authorization_write_gate(
                    authorization, root,
                    str(getattr(authorization, "volume_identity", ""))))
        return True

    def _is_real_backup_denied_root(self, root: Path, denied: Path) -> bool:
        if not self._has_real_backup_binding(root):
            return False
        real_root = _resolved(REAL_BACKUP_ROOT)
        volume_root = _resolved(REAL_BACKUP_VOLUME_ROOT)
        return denied in {real_root, volume_root}

    def music_path(self, rel_path: str) -> Path:
        self.validate()
        rel_path = validate_relative(rel_path)
        internal_names = {name.casefold() for name in INTERNAL_NAMES}
        if any(part.casefold() in internal_names for part in rel_path.split("/")):
            raise UnsafePath("PlaylistSync internal folders cannot be music paths")
        path = safe_join(self.root, rel_path)
        self._reject_symlink_components(path)
        return path

    def internal_path(self, folder_name: str, *parts: str) -> Path:
        self.validate()
        allowed = {name.casefold() for name in INTERNAL_NAMES}
        if folder_name.casefold() not in allowed:
            raise UnsafePath(f"unrecognized PlaylistSync internal folder: {folder_name}")
        rel = "/".join((folder_name, *parts))
        path = safe_join(self.root, rel)
        self._reject_symlink_components(path)
        return path

    def ensure_parent(self, path: Path) -> None:
        self.validate()
        if path != self.root and self.root not in path.parents:
            raise UnsafePath(f"path is outside writable destination: {path}")
        parent = path.parent
        parent.mkdir(parents=True, exist_ok=True)
        self._reject_symlink_components(path)

    def _reject_symlink_components(self, path: Path) -> None:
        if path != self.root and self.root not in path.parents:
            raise UnsafePath(f"path is outside writable destination: {path}")
        current = self.root
        for component in path.relative_to(self.root).parts:
            current = current / component
            if current.is_symlink():
                raise UnsafePath(f"symlink component is not writable: {current}")
