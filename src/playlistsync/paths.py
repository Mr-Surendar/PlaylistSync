"""Relative-path validation. Every path from any adapter passes through here."""
from __future__ import annotations

import re
from pathlib import Path

from .errors import UnsafePath

_WIN_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}
_BAD_CHARS = re.compile(r'[<>:"|?*\x00-\x1f]')


def validate_relative(rel: str) -> str:
    """Return a normalised POSIX relative path or raise UnsafePath.

    Rejects: empty, absolute, drive-letter, backslashes, '..' or '.' parts,
    control chars, Windows-illegal chars, reserved device names, and
    components ending in space or dot (Windows silently strips those, which
    would let two different source names collapse onto one backup name).
    """
    if not isinstance(rel, str) or not rel:
        raise UnsafePath("empty path")
    if rel.startswith("/") or "\\" in rel:
        raise UnsafePath(f"absolute or backslash path: {rel!r}")
    parts = rel.split("/")
    for p in parts:
        if p in ("", ".", ".."):
            raise UnsafePath(f"illegal component {p!r} in {rel!r}")
        if _BAD_CHARS.search(p):
            raise UnsafePath(f"illegal character in component {p!r}")
        if p != p.rstrip(" ."):
            raise UnsafePath(f"component ends with space/dot: {p!r}")
        if p.split(".")[0].upper() in _WIN_RESERVED:
            raise UnsafePath(f"reserved Windows name: {p!r}")
    return "/".join(parts)


def safe_join(root: Path, rel: str) -> Path:
    """Join a validated relative path onto root, proving it stays inside."""
    rel = validate_relative(rel)
    candidate = root.joinpath(*rel.split("/"))
    root_resolved = root.resolve()
    cand_resolved = candidate.resolve()
    if cand_resolved != root_resolved and root_resolved not in cand_resolved.parents:
        raise UnsafePath(f"path escapes root: {rel!r}")
    return candidate
