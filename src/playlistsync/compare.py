"""Pure, proposal-only inventory comparison and classification.

This module deliberately has no SQLite, filesystem, GUI, or transport imports.
Callers inject baseline data, adoption review state, and optional hash providers.
"""
from __future__ import annotations

import re
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Callable, Mapping

from .errors import IncompleteInventoryError
from .models import FileEntry, Inventory, InventoryStatus, VerificationStatus


class HashingMode(str, Enum):
    FAST = "FAST"
    TARGETED = "TARGETED"
    FULL = "FULL"


class Classification(str, Enum):
    NEW_FILE = "NEW_FILE"
    MODIFIED_FILE = "MODIFIED_FILE"
    UNCHANGED_FILE = "UNCHANGED_FILE"
    MISSING_FROM_SOURCE = "MISSING_FROM_SOURCE"
    MISSING_FROM_BACKUP = "MISSING_FROM_BACKUP"
    POSSIBLE_RENAME = "POSSIBLE_RENAME"
    POSSIBLE_MOVE = "POSSIBLE_MOVE"
    CONFLICT = "CONFLICT"
    UNVERIFIED = "UNVERIFIED"
    ERROR = "ERROR"
    BACKUP_ONLY_AT_ADOPTION = "BACKUP_ONLY_AT_ADOPTION"


class Action(str, Enum):
    COPY_NEW = "COPY_NEW"
    UPDATE_FILE = "UPDATE_FILE"
    RENAME_FILE = "RENAME_FILE"
    MOVE_FILE = "MOVE_FILE"
    QUARANTINE_DELETE = "QUARANTINE_DELETE"
    SKIP = "SKIP"
    REQUIRES_REVIEW = "REQUIRES_REVIEW"


@dataclass(frozen=True)
class PlannedOperation:
    id: str
    classification: str
    action: str
    source_path: str | None
    backup_path: str | None
    size: int | None
    verification: str
    reason: str
    approved: bool = False
    source_mtime: int | None = None
    backup_mtime: int | None = None
    source_size: int | None = None
    backup_size: int | None = None
    source_sha256: str | None = None
    backup_sha256: str | None = None


@dataclass
class ChangePlan:
    id: str
    version: int
    source_inventory_id: str
    backup_inventory_id: str
    session_id: str | None
    created_at: str
    status: str
    hashing_mode: str
    source_root: str
    backup_root: str
    source_status: str
    backup_status: str
    source_files: int
    source_directories: int
    source_total_bytes: int
    backup_files: int
    backup_directories: int
    backup_total_bytes: int
    operations: list[PlannedOperation] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    estimated_copy_bytes: int = 0
    deletion_count: int = 0
    circuit_breaker_tripped: bool = False
    adoption_mode: bool = False

    @property
    def classification_counts(self) -> dict[str, int]:
        counts = Counter(op.classification for op in self.operations)
        return {name.value: counts.get(name.value, 0) for name in Classification}

    @property
    def action_counts(self) -> dict[str, int]:
        counts = Counter(op.action for op in self.operations)
        return {name.value: counts.get(name.value, 0) for name in Action}


HashProvider = Callable[[str, FileEntry], str]
_PLAN_NAMESPACE = uuid.UUID("42c2b9f4-a7ab-4e1b-8a92-4e08a88fba10")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def _mtime_confident(a: int | None, b: int | None, tolerance_s: int) -> bool:
    if a is None or b is None:
        return False
    delta = abs(a - b)
    if delta <= tolerance_s:
        return True
    return False


def _whole_hour_uncertain(a: int | None, b: int | None) -> bool:
    if a is None or b is None:
        return True
    delta = abs(a - b)
    return delta > 0 and delta % 3600 == 0


def _group(path: str) -> str:
    return path.split("/", 1)[0]


def _same_parent(a: str, b: str) -> bool:
    return a.rpartition("/")[0] == b.rpartition("/")[0]


def _basename(path: str) -> str:
    return path.rsplit("/", 1)[-1]


def _operation_id(plan_id: str, ordinal: int, classification: str,
                  source: str | None, backup: str | None) -> str:
    value = f"{plan_id}:{ordinal}:{classification}:{source or ''}:{backup or ''}"
    return str(uuid.uuid5(_PLAN_NAMESPACE, value))


def compare_inventories(
    source: Inventory,
    backup: Inventory,
    source_inventory_id: str,
    backup_inventory_id: str,
    *,
    source_root: str = "My Playlist",
    backup_root: str = "My Playlist",
    session_id: str | None = None,
    baseline: Mapping[str, FileEntry] | None = None,
    baseline_write_metadata: Mapping[
        str, tuple[str, int | None, int | None]
    ] | None = None,
    adoption_releases: set[str] | None = None,
    hashing_mode: HashingMode = HashingMode.FAST,
    hash_provider: HashProvider | None = None,
    targeted_paths: Mapping[str, set[str]] | None = None,
    plan_version: int = 1,
    mtime_tolerance_s: int = 2,
    max_deletion_fraction: float = 0.05,
    max_deletions: int = 50,
    cancelled: Callable[[], bool] | None = None,
    progress: Callable[[str, str, int, int], None] | None = None,
) -> ChangePlan:
    """Build a stable, unapproved proposal; never execute an operation."""
    for label, inventory in (("source", source), ("backup", backup)):
        if inventory.status is not InventoryStatus.COMPLETE:
            raise IncompleteInventoryError(
                f"{label} inventory is {inventory.status.value}; only COMPLETE "
                "snapshots can be comparison inputs")
    if not 0 <= max_deletion_fraction <= 1 or max_deletions < 0:
        raise ValueError("deletion circuit-breaker limits must be non-negative")
    baseline = baseline or {}
    baseline_write_metadata = baseline_write_metadata or {}
    releases = adoption_releases or set()
    adoption_mode = not baseline
    id_material = "|".join((
        source_inventory_id, backup_inventory_id, hashing_mode.value,
        str(mtime_tolerance_s), str(max_deletion_fraction), str(max_deletions),
        ",".join(sorted(releases)),
        ";".join(f"{p}:{e.size}:{e.mtime}:{e.sha256 or ''}"
                 for p, e in sorted(baseline.items())),
        ";".join(
            f"{path}:{verification}:{destination_size}:{destination_mtime}"
            for path, (verification, destination_size, destination_mtime)
            in sorted(baseline_write_metadata.items())),
        str(plan_version),
        "adoption" if adoption_mode else "baseline"))
    plan_id = str(uuid.uuid5(_PLAN_NAMESPACE, id_material))
    warnings = [
        *(f"Source inventory warning: {warning}" for warning in source.warnings),
        *(f"Backup inventory warning: {warning}" for warning in backup.warnings),
    ]
    if hashing_mode is not HashingMode.FAST:
        warnings.append(
            f"{hashing_mode.value} hashing can take a long time and reads file "
            "contents; it was explicitly requested.")

    source_files = {entry.rel_path: entry for entry in source.files}
    backup_files = {entry.rel_path: entry for entry in backup.files}
    source_hashes = {p: e.sha256 for p, e in source_files.items() if e.sha256}
    backup_hashes = {p: e.sha256 for p, e in backup_files.items() if e.sha256}
    to_hash: dict[str, dict[str, FileEntry]] = {"source": {}, "backup": {}}
    for path in source_files.keys() & backup_files.keys():
        src, dst = source_files[path], backup_files[path]
        if (not _mtime_confident(src.mtime, dst.mtime, mtime_tolerance_s)
                and (src.size == dst.size
                     or hashing_mode is HashingMode.TARGETED)):
            to_hash["source"][path] = src
            to_hash["backup"][path] = dst
    source_candidate_sizes = {
        entry.size for path, entry in source_files.items() if path not in backup_files
    }
    backup_candidate_sizes = {
        entry.size for path, entry in backup_files.items() if path not in source_files
    }
    for path in source_files.keys() - backup_files.keys():
        if (hashing_mode is HashingMode.TARGETED
                or source_files[path].size in backup_candidate_sizes):
            to_hash["source"][path] = source_files[path]
    for path in backup_files.keys() - source_files.keys():
        if (hashing_mode is HashingMode.TARGETED
                or backup_files[path].size in source_candidate_sizes):
            to_hash["backup"][path] = backup_files[path]
    if hashing_mode is HashingMode.TARGETED and targeted_paths is not None:
        to_hash = {
            "source": {path: source_files[path] for path in targeted_paths.get("source", set())
                       if path in source_files},
            "backup": {path: backup_files[path] for path in targeted_paths.get("backup", set())
                       if path in backup_files},
        }
    elif hashing_mode is HashingMode.FULL:
        to_hash = {"source": source_files, "backup": backup_files}
    elif hashing_mode is HashingMode.FAST:
        to_hash = {"source": {}, "backup": {}}

    if to_hash["source"] or to_hash["backup"]:
        if hash_provider is None:
            warnings.append(
                "Hashing was requested but no hash provider is available; "
                "affected comparisons remain unverified.")
        else:
            total_hashes = sum(len(entries) for entries in to_hash.values())
            completed_hashes = 0
            for kind, entries in to_hash.items():
                hashes = source_hashes if kind == "source" else backup_hashes
                for path, entry in sorted(entries.items()):
                    if cancelled is not None and cancelled():
                        raise InterruptedError("comparison cancelled")
                    try:
                        digest = hash_provider(kind, entry)
                        if not _SHA256_RE.fullmatch(digest):
                            raise ValueError("hash provider returned invalid SHA-256")
                        hashes[path] = digest
                    except InterruptedError:
                        raise
                    except Exception as exc:
                        warnings.append(
                            f"{kind} hash unavailable for {path}: "
                            f"{type(exc).__name__}: {exc}")
                    completed_hashes += 1
                    if progress is not None:
                        progress(kind, path, completed_hashes, total_hashes)

    operations: list[PlannedOperation] = []
    comparison_progress = 0

    def check_cancelled() -> None:
        if cancelled is not None and cancelled():
            raise InterruptedError("comparison cancelled")

    def report_comparison_progress(path: str) -> None:
        nonlocal comparison_progress
        comparison_progress += 1
        if progress is not None:
            progress("comparison", path, comparison_progress,
                     len(source_files) + len(backup_files))

    def add(classification: Classification, action: Action,
            src: str | None = None, dst: str | None = None,
            size: int | None = None,
            verification: VerificationStatus = VerificationStatus.CONTENT_UNVERIFIED,
            reason: str = "") -> None:
                source_entry = source_files.get(src) if src else None
                backup_entry = backup_files.get(dst) if dst else None
                operations.append(PlannedOperation(
                    _operation_id(plan_id, len(operations), classification.value, src, dst),
                    classification.value, action.value, src, dst, size,
                    verification.value, reason,
                    source_mtime=source_entry.mtime if source_entry else None,
                    backup_mtime=backup_entry.mtime if backup_entry else None,
                    source_size=source_entry.size if source_entry else None,
                    backup_size=backup_entry.size if backup_entry else None,
                    source_sha256=(source_hashes.get(src) or
                                   (source_entry.sha256 if source_entry else None)),
                    backup_sha256=(backup_hashes.get(dst) or
                                   (backup_entry.sha256 if backup_entry else None))))

    # Case-sensitive inventory semantics, with explicit Windows collision review.
    folded_source: dict[str, list[str]] = defaultdict(list)
    folded_backup: dict[str, list[str]] = defaultdict(list)
    for path in source_files:
        folded_source[path.casefold()].append(path)
    for path in backup_files:
        folded_backup[path.casefold()].append(path)
    collision_source: set[str] = set()
    collision_backup: set[str] = set()
    for folded in folded_source.keys() | folded_backup.keys():
        sp, bp = folded_source.get(folded, []), folded_backup.get(folded, [])
        if len(set(sp + bp)) > 1:
            collision_source.update(sp)
            collision_backup.update(bp)
            add(Classification.ERROR, Action.REQUIRES_REVIEW,
                sp[0] if sp else None, bp[0] if bp else None,
                reason="Case-only path collision on Windows; paths compare "
                       "case-sensitively but cannot safely coexist on a "
                       "case-insensitive filesystem.")

    common = source_files.keys() & backup_files.keys()
    for path in sorted(common):
        check_cancelled()
        report_comparison_progress(path)
        if path in collision_source or path in collision_backup:
            continue
        src, dst = source_files[path], backup_files[path]
        base = baseline.get(path)
        src_hash, dst_hash = source_hashes.get(path), backup_hashes.get(path)
        if src.size != dst.size:
            if base and src.size != base.size and dst.size != base.size:
                add(Classification.CONFLICT, Action.REQUIRES_REVIEW,
                    path, path, src.size, reason="Source and backup both differ "
                    "from the last successful baseline.")
            else:
                add(Classification.MODIFIED_FILE, Action.UPDATE_FILE, path, path,
                    src.size,
                    VerificationStatus.CONTENT_VERIFIED
                    if src_hash and dst_hash
                    else VerificationStatus.CONTENT_UNVERIFIED,
                    reason="File sizes differ.")
        elif src_hash and dst_hash and src_hash != dst_hash:
            if base and src_hash != base.sha256 and dst_hash != base.sha256:
                add(Classification.CONFLICT, Action.REQUIRES_REVIEW, path, path,
                    src.size, reason="Source and backup hashes both differ from "
                    "the last successful baseline.")
            else:
                add(Classification.MODIFIED_FILE, Action.UPDATE_FILE, path, path,
                    src.size, VerificationStatus.CONTENT_VERIFIED,
                    reason="SHA-256 hashes differ.")
        elif src_hash and dst_hash and src_hash == dst_hash:
            add(Classification.UNCHANGED_FILE, Action.SKIP, path, path, src.size,
                VerificationStatus.CONTENT_VERIFIED,
                "Source and backup SHA-256 hashes match.")
        elif base and base.sha256:
            write_metadata = baseline_write_metadata.get(path)
            if (
                write_metadata is not None
                and write_metadata[0] == VerificationStatus.CONTENT_VERIFIED.value
                and base.size == src.size == dst.size
                and base.mtime is not None and src.mtime == base.mtime
                and write_metadata[1] == dst.size
                and write_metadata[2] is not None
                and dst.mtime == write_metadata[2]
            ):
                add(Classification.UNCHANGED_FILE, Action.SKIP, path, path, src.size,
                    VerificationStatus.METADATA_MATCHED,
                    "Cached SHA-256 is verified for this exact source/destination "
                    "pair, and source and destination metadata are unchanged since "
                    "verification.")
            else:
                add(Classification.UNVERIFIED, Action.REQUIRES_REVIEW, path, path,
                    src.size, VerificationStatus.CONTENT_UNVERIFIED,
                    "A previously verified baseline file has changed metadata or "
                    "lacks recorded destination metadata; current hashes are "
                    "required before treating it as unchanged.")
        elif _mtime_confident(src.mtime, dst.mtime, mtime_tolerance_s):
            add(Classification.UNCHANGED_FILE, Action.SKIP, path, path, src.size,
                VerificationStatus.METADATA_MATCHED,
                "Size and mtimes agree within the documented 2-second tolerance; "
                "content is not verified.")
        else:
            note = ("Mtimes differ by a whole number of hours and may reflect "
                    "timezone/DST offsets." if _whole_hour_uncertain(
                        src.mtime, dst.mtime) else
                    "Mtimes are missing or differ beyond tolerance.")
            add(Classification.UNVERIFIED, Action.REQUIRES_REVIEW, path, path,
                src.size, VerificationStatus.CONTENT_UNVERIFIED, note)

    unmatched_source: dict[str, FileEntry] = {}
    for path, entry in source_files.items():
        check_cancelled()
        if path not in backup_files and path not in collision_source:
            unmatched_source[path] = entry
    unmatched_backup: dict[str, FileEntry] = {}
    for path, entry in backup_files.items():
        check_cancelled()
        if path not in source_files and path not in collision_backup:
            unmatched_backup[path] = entry
    consumed_source: set[str] = set()
    consumed_backup: set[str] = set()

    # Content signatures are eligible only when both sides have real hashes.
    source_signatures: dict[tuple[int, str], list[str]] = defaultdict(list)
    backup_signatures: dict[tuple[int, str], list[str]] = defaultdict(list)
    for path, entry in unmatched_source.items():
        check_cancelled()
        digest = source_hashes.get(path)
        if entry.size is not None and digest:
            source_signatures[(entry.size, digest)].append(path)
    for path, entry in unmatched_backup.items():
        check_cancelled()
        digest = backup_hashes.get(path)
        if entry.size is not None and digest:
            backup_signatures[(entry.size, digest)].append(path)
    for signature in source_signatures.keys() & backup_signatures.keys():
        sp = sorted(source_signatures[signature])
        bp = sorted(backup_signatures[signature])
        if len(sp) == len(bp) == 1:
            source_path, backup_path = sp[0], bp[0]
            rename = _same_parent(source_path, backup_path)
            add(Classification.POSSIBLE_RENAME if rename else Classification.POSSIBLE_MOVE,
                Action.RENAME_FILE if rename else Action.MOVE_FILE,
                source_path, backup_path, unmatched_source[source_path].size,
                VerificationStatus.CONTENT_VERIFIED,
                "Unique size+SHA-256 match; proposal only.")
        else:
            reason = (f"Ambiguous duplicate content group: {len(sp)} source "
                      f"candidate(s), {len(bp)} backup candidate(s); no pairing "
                      "is inferred.")
            for source_path in sp:
                add(Classification.POSSIBLE_MOVE, Action.REQUIRES_REVIEW,
                    source_path, None, unmatched_source[source_path].size,
                    VerificationStatus.CONTENT_VERIFIED, reason)
            for backup_path in bp:
                add(Classification.POSSIBLE_MOVE, Action.REQUIRES_REVIEW,
                    None, backup_path, unmatched_backup[backup_path].size,
                    VerificationStatus.CONTENT_VERIFIED, reason)
        consumed_source.update(sp)
        if not adoption_mode or len(sp) == len(bp) == 1:
            consumed_backup.update(bp)

    # Size-only candidates never become unique moves; review all members together.
    source_by_size: dict[int, list[str]] = defaultdict(list)
    backup_by_size: dict[int, list[str]] = defaultdict(list)
    for path, entry in unmatched_source.items():
        if path not in consumed_source and entry.size is not None:
            source_by_size[entry.size].append(path)
    for path, entry in unmatched_backup.items():
        if path not in consumed_backup and entry.size is not None:
            backup_by_size[entry.size].append(path)
    for size in source_by_size.keys() & backup_by_size.keys():
        sp, bp = sorted(source_by_size[size]), sorted(backup_by_size[size])
        reason = (f"Ambiguous size-only group ({size} bytes): {len(sp)} source "
                  f"candidate(s), {len(bp)} backup candidate(s); size alone is "
                  "not proof of identity.")
        classification = (Classification.POSSIBLE_RENAME
                          if len(sp) == len(bp) == 1
                          and _same_parent(sp[0], bp[0])
                          else Classification.POSSIBLE_MOVE)
        for source_path in sp:
            add(classification, Action.REQUIRES_REVIEW,
                source_path, None, size, VerificationStatus.CONTENT_UNVERIFIED,
                reason)
        for backup_path in bp:
            add(classification, Action.REQUIRES_REVIEW,
                None, backup_path, size, VerificationStatus.CONTENT_UNVERIFIED,
                reason)
        consumed_source.update(sp)
        if not adoption_mode:
            consumed_backup.update(bp)

    for path, entry in sorted(unmatched_source.items()):
        check_cancelled()
        report_comparison_progress(path)
        if path in consumed_source:
            continue
        classification = (Classification.MISSING_FROM_BACKUP
                          if path in baseline else Classification.NEW_FILE)
        add(classification, Action.COPY_NEW, path, None, entry.size,
            reason="Present in source but absent from backup.")

    deletion_proposals = 0
    for path, entry in sorted(unmatched_backup.items()):
        check_cancelled()
        report_comparison_progress(path)
        if path in consumed_backup:
            continue
        group = _group(path)
        if adoption_mode:
            released = group in releases
            can_delete = source.can_support_deletions and released
            action = Action.QUARANTINE_DELETE if can_delete else Action.SKIP
            deletion_proposals += int(action is Action.QUARANTINE_DELETE)
            why = ("Backup-only adoption group explicitly released; proposal only."
                   if released else
                   "Unreviewed backup-only adoption item is held; cannot propose deletion.")
            add(Classification.BACKUP_ONLY_AT_ADOPTION, action, None, path,
                entry.size, reason=why)
        elif not source.can_support_deletions:
            add(Classification.MISSING_FROM_SOURCE, Action.SKIP, None, path,
                entry.size, reason="Source inventory cannot support deletions.")
        else:
            base = baseline.get(path)
            if base and ((entry.size is not None and base.size is not None
                          and entry.size != base.size)
                         or (base.sha256 and backup_hashes.get(path)
                             and base.sha256 != backup_hashes[path])):
                add(Classification.CONFLICT, Action.REQUIRES_REVIEW, None, path,
                    entry.size, reason="Backup-only file differs from its baseline.")
            else:
                add(Classification.MISSING_FROM_SOURCE, Action.QUARANTINE_DELETE,
                    None, path, entry.size,
                    reason="Present in backup but absent from complete source; "
                    "unapproved proposal only.")
                deletion_proposals += 1

    # Empty complete source deliberately cannot authorize any deletion proposal.
    if not source.can_support_deletions and deletion_proposals:
        raise AssertionError("deletion gate invariant violated")
    breaker = bool(deletion_proposals and (
        deletion_proposals > max_deletions
        or (len(backup.files) > 0
            and deletion_proposals / len(backup.files) > max_deletion_fraction)))
    if breaker:
        warnings.insert(
            0, "MASS-DELETION CIRCUIT BREAKER: the whole plan requires review; "
            f"{deletion_proposals} deletion proposals exceed configured limits "
            f"({max_deletion_fraction:.1%} or {max_deletions} files). "
            "No operation is approved or executed.")

    estimated = sum(
        op.size or 0 for op in operations
        if op.action in {Action.COPY_NEW.value, Action.UPDATE_FILE.value})
    return ChangePlan(
        id=plan_id, version=plan_version, source_inventory_id=source_inventory_id,
        backup_inventory_id=backup_inventory_id,
        session_id=session_id,
        created_at=datetime.now(timezone.utc).isoformat(),
        status="REQUIRES_REVIEW" if breaker else "PROPOSAL",
        hashing_mode=hashing_mode.value, source_root=source_root,
        backup_root=backup_root, source_status=source.status.value,
        backup_status=backup.status.value, source_files=len(source.files),
        source_directories=len(source.entries) - len(source.files),
        source_total_bytes=source.total_bytes, backup_files=len(backup.files),
        backup_directories=len(backup.entries) - len(backup.files),
        backup_total_bytes=backup.total_bytes, operations=operations,
        warnings=warnings, estimated_copy_bytes=estimated,
        deletion_count=deletion_proposals, circuit_breaker_tripped=breaker,
        adoption_mode=adoption_mode)


@dataclass(frozen=True)
class DifferenceAnalysis:
    source_total_bytes: int
    backup_total_bytes: int
    source_files: int
    backup_files: int
    source_only_count: int
    backup_only_count: int
    backup_only_matching_source_name_size_elsewhere: int
    backup_only_matching_backup_name_size: int
    backup_only_by_top_folder: dict[str, dict[str, int]]
    backup_only_by_extension: dict[str, dict[str, int]]
    backup_only_by_size_bytes: dict[str, dict[str, int]]


def analyze_inventory_difference(source: Inventory,
                                backup: Inventory) -> DifferenceAnalysis:
    """Produce aggregate metadata-only backup/source difference counts."""
    src, dst = ({e.rel_path: e for e in source.files},
                {e.rel_path: e for e in backup.files})
    source_only = set(src) - set(dst)
    backup_only = set(dst) - set(src)
    source_name_size = {(_basename(p), src[p].size)
                        for p in src}
    backup_name_size_counts = Counter(
        (_basename(p), dst[p].size) for p in dst)
    by_folder: dict[str, dict[str, int]] = {}
    by_ext: dict[str, dict[str, int]] = {}
    by_size: dict[str, dict[str, int]] = {}
    matching_src = matching_backup = 0
    for path in sorted(backup_only):
        entry = dst[path]
        folder = _group(path)
        values = by_folder.setdefault(folder, {"files": 0, "bytes": 0})
        values["files"] += 1
        values["bytes"] += entry.size or 0
        basename = _basename(path)
        suffix = basename.rsplit(".", 1)[1].lower() if "." in basename else "[no extension]"
        extension = f".{suffix}" if suffix != "[no extension]" else suffix
        ext_values = by_ext.setdefault(extension, {"files": 0, "bytes": 0})
        ext_values["files"] += 1
        ext_values["bytes"] += entry.size or 0
        size_key = str(entry.size) if entry.size is not None else "[unknown]"
        size_values = by_size.setdefault(size_key, {"files": 0, "bytes": 0})
        size_values["files"] += 1
        size_values["bytes"] += entry.size or 0
        matching_src += int((basename, entry.size) in source_name_size)
        matching_backup += int(backup_name_size_counts[(basename, entry.size)] > 1)
    return DifferenceAnalysis(
        source_total_bytes=source.total_bytes, backup_total_bytes=backup.total_bytes,
        source_files=len(source.files), backup_files=len(backup.files),
        source_only_count=len(source_only), backup_only_count=len(backup_only),
        backup_only_matching_source_name_size_elsewhere=matching_src,
        backup_only_matching_backup_name_size=matching_backup,
        backup_only_by_top_folder=dict(sorted(by_folder.items())),
        backup_only_by_extension=dict(sorted(by_ext.items())),
        backup_only_by_size_bytes=dict(sorted(by_size.items())))


@dataclass(frozen=True)
class ProtectedFolderSummary:
    names: list[str]
    items: list[dict[str, object]]
    non_protected_totals: dict[str, dict[str, int]]


def protected_folder_summary(names: list[str], source: Inventory,
                             backup: Inventory) -> ProtectedFolderSummary:
    """Count explicitly protected top-level folders without mutating snapshots."""
    if any(not name or "/" in name or "\\" in name for name in names):
        raise ValueError("protected folder names must be exact top-level folder names")
    unique_names = sorted(set(names))
    inventories = {"phone": source, "backup": backup}
    details: list[dict[str, object]] = []
    excluded: dict[str, dict[str, int]] = {
        side: {"files": 0, "directories": 0, "bytes": 0}
        for side in inventories
    }

    for name in unique_names:
        item: dict[str, object] = {"name": name}
        for side, inventory in inventories.items():
            folder_entries = [
                entry for entry in inventory.entries
                if entry.rel_path == name or entry.rel_path.startswith(name + "/")
            ]
            files = [entry for entry in folder_entries if not entry.is_dir]
            directories = [entry for entry in folder_entries if entry.is_dir]
            size = sum(entry.size or 0 for entry in files)
            present = bool(folder_entries)
            item[f"present_on_{side}"] = present
            item[f"{side}_excluded_files"] = len(files)
            item[f"{side}_excluded_directories"] = len(directories)
            item[f"{side}_excluded_bytes"] = size
            excluded[side]["files"] += len(files)
            excluded[side]["directories"] += len(directories)
            excluded[side]["bytes"] += size
        details.append(item)

    totals: dict[str, dict[str, int]] = {}
    for side, inventory in inventories.items():
        totals[side] = {
            "files": len(inventory.files) - excluded[side]["files"],
            "directories": (len(inventory.entries) - len(inventory.files)
                            - excluded[side]["directories"]),
            "total_bytes": inventory.total_bytes - excluded[side]["bytes"],
        }
    return ProtectedFolderSummary(unique_names, details, totals)


def exclude_protected_folders(inventory: Inventory,
                              names: list[str]) -> Inventory:
    protected = set(names)
    if not protected:
        return inventory
    return Inventory(
        entries=[entry for entry in inventory.entries
                 if entry.rel_path.split("/", 1)[0] not in protected],
        status=inventory.status,
        errors=list(inventory.errors),
        warnings=list(inventory.warnings),
        duration_s=inventory.duration_s)
