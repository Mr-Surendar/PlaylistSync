"""Milestone 2 read-only inventory, comparison, and preview CLI."""
from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import os
import re
import sys
import time
from dataclasses import asdict
from pathlib import Path, PurePosixPath

from . import __version__
from .compare import (HashingMode, analyze_inventory_difference,
                      compare_inventories, exclude_protected_folders,
                      protected_folder_summary)
from .diagnostics import _validate_json_out
from .errors import PlaylistSyncError, UnsupportedCapability, UnsafePath
from .models import Inventory, InventoryStatus
from .paths import safe_join
from .reports import plan_report, summary_text, write_csv, write_json
from .source.adb import AdbSourceAdapter
from .store import InventoryStore, StoreError, default_database_path
from .dest.readonly_fs import ReadOnlyDestination
from .models import FileEntry

DEFAULT_SOURCE_ROOT = "/storage/F002-EAF4/My Playlist"
DEFAULT_BACKUP_ROOT = r"G:\My Playlist"
DEFAULT_ADB_SERIAL = "48da8768"
_HASH_RE = re.compile(r"^[0-9a-f]{64}$")


def _print_json(value: object) -> None:
    print(json.dumps(value, ensure_ascii=True, indent=2))


def _roots(source_root: str, backup_root: str) -> list[Path]:
    roots = [Path(source_root), Path(backup_root)]
    resolved = [root.resolve() for root in roots]
    if (resolved[0] == resolved[1] or resolved[0] in resolved[1].parents
            or resolved[1] in resolved[0].parents):
        raise UnsafePath("source and backup roots must be separate, non-overlapping locations")
    return roots


def _validate_database_path(db_path: Path, roots: list[Path]) -> None:
    _validate_json_out(str(db_path), roots)


def _validate_report_path(path: Path, roots: list[Path]) -> None:
    _validate_json_out(str(path), roots)
    resolved = path.resolve()
    store_dir = default_database_path().parent.resolve()
    if (resolved == store_dir or resolved in store_dir.parents
            or store_dir in resolved.parents):
        raise UnsafePath(
            f"report output overlaps the PlaylistSync database location: {store_dir}")


def _store(roots: list[Path]) -> InventoryStore:
    db_path = default_database_path()
    _validate_database_path(db_path, roots)
    return InventoryStore(db_path)


def _relative_root(root: str) -> str:
    return PurePosixPath(root.replace("\\", "/")).name or "selected root"


def _protected_section(store: InventoryStore, names: list[str],
                       source: Inventory, backup: Inventory,
                       hypotheses: list[str] | None = None) -> dict:
    raw = store.get_configuration("protected_folders")
    summary = protected_folder_summary(names, source, backup)
    return {
        **asdict(summary),
        "configured_value_raw": raw,
        "configured_names_repr": [ascii(name) for name in store.protected_folders()],
        "codepoints": {
            name: [f"U+{ord(char):04X}" for char in name] for name in names
        },
        "hypothesis_names": hypotheses or [],
    }


def _near_miss_names(names: list[str], source: Inventory,
                     backup: Inventory) -> dict[str, list[str]]:
    observed = {
        entry.rel_path for inventory in (source, backup)
        for entry in inventory.entries if entry.is_dir and "/" not in entry.rel_path
    }
    results: dict[str, list[str]] = {}
    for candidate in names:
        close = [
            name for name in sorted(observed) if name != candidate
            and difflib.SequenceMatcher(None, candidate.casefold(),
                                        name.casefold()).ratio() >= 0.65
        ]
        results[candidate] = close
    return results


def _target_paths(source: Inventory, backup: Inventory) -> dict[str, set[str]]:
    source_files = {entry.rel_path: entry for entry in source.files}
    backup_files = {entry.rel_path: entry for entry in backup.files}
    source_targets = set(source_files) - set(backup_files)
    backup_targets = set(backup_files) - set(source_files)
    for path in source_files.keys() & backup_files.keys():
        if source_files[path].size != backup_files[path].size:
            source_targets.add(path)
            backup_targets.add(path)
    return {"source": source_targets, "backup": backup_targets}


def _scan_source(a: argparse.Namespace) -> int:
    roots = _roots(a.root, a.backup_root)
    store = _store(roots)
    try:
        adapter = AdbSourceAdapter(a.serial, a.root, adb_path=a.adb)
        devices = adapter.discover()
        selected = next((d for d in devices if d.identifier == a.serial), None)
        if selected is None or not selected.usable:
            raise StoreError(
                f"ADB device {a.serial!r} is not usable; observed state is "
                f"{selected.state if selected else 'not detected'}")
        model_match = re.search(r"(?:^|\s)model:([^\s]+)", selected.description)
        model = model_match.group(1) if model_match else ""
        caps = adapter.probe()
        if not caps.can_enumerate:
            raise StoreError("ADB device does not demonstrate find/stat support")
        inv = adapter.enumerate(progress=lambda n: print(
            f"\rObserved {n} entries", file=sys.stderr, end=""))
        print(file=sys.stderr)
        session_id = store.new_session()
        inventory_id = store.save_inventory(
            "source", inv, a.root, session_id, serial=a.serial, model=model)
        store.finish_session(session_id, inv.status.value)
        _print_json({
            "app_version": __version__, "session_id": session_id,
            "inventory_id": inventory_id, "kind": "source",
            "root": _relative_root(a.root), "status": inv.status.value,
            "files": len(inv.files), "directories": len(inv.entries) - len(inv.files),
            "total_bytes": inv.total_bytes, "errors": inv.errors,
            "warnings": inv.warnings,
        })
        return 0 if inv.status is InventoryStatus.COMPLETE else 2
    finally:
        store.close()


def _scan_backup(a: argparse.Namespace) -> int:
    roots = _roots(a.source_root, a.root)
    store = _store(roots)
    try:
        destination = ReadOnlyDestination(
            a.root, forbidden_roots=[
                Path(a.source_root), default_database_path().parent])
        status = destination.validate()
        inv = destination.enumerate()
        session_id = store.new_session()
        inventory_id = store.save_inventory(
            "backup", inv, a.root, session_id,
            volume_identity=status.volume_identity)
        store.finish_session(session_id, inv.status.value)
        _print_json({
            "app_version": __version__, "session_id": session_id,
            "inventory_id": inventory_id, "kind": "backup",
            "root": _relative_root(a.root), "status": inv.status.value,
            "files": len(inv.files), "directories": len(inv.entries) - len(inv.files),
            "total_bytes": inv.total_bytes, "errors": inv.errors,
            "warnings": inv.warnings, "destination_problems": status.problems,
            "volume_identity": status.volume_identity,
        })
        return 0 if inv.status is InventoryStatus.COMPLETE else 2
    finally:
        store.close()


def _cached_hash(store: InventoryStore, kind: str, root: str,
                 entry: FileEntry, adapter: AdbSourceAdapter | None) -> str:
    if kind == "source":
        if adapter is None:
            raise UnsupportedCapability("no ADB adapter is available")
        current = adapter.stat(entry.rel_path)
        if (current.size != entry.size
                or (entry.mtime is not None and current.mtime != entry.mtime)):
            raise OSError(f"source metadata changed since scan: {entry.rel_path}")
        cached = store.get_hash(kind, root, entry)
        if cached:
            return cached
        digest = adapter.source_hash(entry.rel_path)
    else:
        root_path = Path(root)
        cursor = root_path
        for component in entry.rel_path.split("/"):
            cursor = cursor / component
            if cursor.is_symlink():
                raise UnsafePath(f"symlink encountered during backup hash: {entry.rel_path}")
        candidate = safe_join(root_path, entry.rel_path)
        before = candidate.stat()
        if (not candidate.is_file() or before.st_size != entry.size
                or (entry.mtime is not None
                    and int(before.st_mtime) != entry.mtime)):
            raise OSError(f"backup metadata changed since scan: {entry.rel_path}")
        cached = store.get_hash(kind, root, entry)
        if cached:
            return cached
        digest_state = hashlib.sha256()
        with candidate.open("rb") as stream:
            opened = os.fstat(stream.fileno())
            if (opened.st_size != entry.size or (entry.mtime is not None
                                                and int(opened.st_mtime) != entry.mtime)):
                raise OSError(f"backup file changed before hashing: {entry.rel_path}")
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest_state.update(block)
            after = os.fstat(stream.fileno())
        if (after.st_size != entry.size or (entry.mtime is not None
                                           and int(after.st_mtime) != entry.mtime)):
            raise OSError(f"backup file changed while hashing: {entry.rel_path}")
        digest = digest_state.hexdigest()
    if not _HASH_RE.fullmatch(digest):
        raise ValueError(f"{kind} hash provider returned a non-SHA-256 value")
    store.put_hash(kind, root, entry, digest)
    return digest


def _load_pair(store: InventoryStore, a: argparse.Namespace):
    source_id = a.source_inventory or store.latest_inventory_id("source", a.source_root)
    backup_id = a.backup_inventory or store.latest_inventory_id("backup", a.backup_root)
    if not source_id or not backup_id:
        raise StoreError("scan-source and scan-backup must complete before compare")
    source_meta = store.inventory_metadata(source_id)
    backup_meta = store.inventory_metadata(backup_id)
    if source_meta["kind"] != "source" or backup_meta["kind"] != "backup":
        raise StoreError("selected inventory IDs are not a source/backup pair")
    return (source_id, backup_id, source_meta, backup_meta,
            store.load_inventory(source_id), store.load_inventory(backup_id))


def _compare(a: argparse.Namespace) -> int:
    protected = _roots(a.source_root, a.backup_root)
    outputs = [Path(p) for p in (a.json_out, a.csv_out) if p]
    for output in outputs:
        _validate_report_path(output, protected)
    store = _store(protected)
    try:
        source_id, backup_id, source_meta, backup_meta, source, backup = _load_pair(store, a)
        actual_roots = _roots(source_meta["root"], backup_meta["root"])
        _validate_database_path(default_database_path(), actual_roots)
        for output in outputs:
            _validate_report_path(output, actual_roots)
        configured_names = store.protected_folders()
        names = sorted(set(configured_names) | set(a.protected_folder or []))
        protected_details = _protected_section(
            store, names, source, backup, a.protected_folder or [])
        source = exclude_protected_folders(source, names)
        backup = exclude_protected_folders(backup, names)
        target_paths = _target_paths(source, backup)
        if a.hash_mode != HashingMode.FAST.value:
            print(
                f"WARNING: {a.hash_mode} hashing reads file contents and may take "
                "a long time. It was explicitly requested; FAST is the default.",
                file=sys.stderr)
        adapter = None
        if a.hash_mode != HashingMode.FAST.value:
            device_row = store.connection.execute(
                "SELECT serial FROM source_inventory WHERE inventory_id = ?",
                (source_id,)).fetchone()
            if device_row:
                adapter = AdbSourceAdapter(str(device_row["serial"]),
                                           source_meta["root"], adb_path=a.adb)
                adapter.probe()

        source_root, backup_root = source_meta["root"], backup_meta["root"]
        hash_metrics = {
            "source_files_hashed": 0, "source_bytes_hashed_on_device": 0,
            "backup_files_hashed": 0, "backup_bytes_hashed_locally": 0,
            "source_hash_time_s": 0.0, "backup_hash_time_s": 0.0,
        }

        def provider(kind: str, entry):
            root = source_root if kind == "source" else backup_root
            started = time.perf_counter()
            was_cached = store.get_hash(kind, root, entry) is not None
            digest = _cached_hash(store, kind, root, entry, adapter)
            elapsed = time.perf_counter() - started
            hash_metrics[f"{kind}_hash_time_s"] += elapsed
            if not was_cached:
                if kind == "source":
                    hash_metrics["source_files_hashed"] += 1
                    hash_metrics["source_bytes_hashed_on_device"] += entry.size or 0
                else:
                    hash_metrics["backup_files_hashed"] += 1
                    hash_metrics["backup_bytes_hashed_locally"] += entry.size or 0
            return digest

        releases = store.adoption_releases(backup_root)
        session_id = store.new_session()
        plan_version = store.next_plan_version(source_id, backup_id)
        baseline = store.baseline_for_pair(source_id, backup_id)
        plan = compare_inventories(
            source, backup, source_id, backup_id,
            source_root=_relative_root(source_root),
            backup_root=_relative_root(backup_root), session_id=session_id,
            baseline=baseline,
            baseline_write_metadata=store.baseline_write_metadata_for_pair(
                source_id, backup_id),
            adoption_releases=releases,
            hashing_mode=HashingMode(a.hash_mode),
            hash_provider=provider if a.hash_mode != HashingMode.FAST.value else None,
            targeted_paths=target_paths if a.hash_mode == HashingMode.TARGETED.value else None,
            plan_version=plan_version,
            mtime_tolerance_s=a.mtime_tolerance,
            max_deletion_fraction=a.max_deletion_fraction,
            max_deletions=a.max_deletions)
        store.save_plan(plan)
        store.finish_session(session_id, plan.status)
        analysis = analyze_inventory_difference(source, backup)
        report = plan_report(plan, analysis, source, backup, protected_details)
        report["hashing_metrics"] = {
            **hash_metrics,
            "source_hash_time_s": round(hash_metrics["source_hash_time_s"], 3),
            "backup_hash_time_s": round(hash_metrics["backup_hash_time_s"], 3),
            "hash_provider_time_s": round(
                hash_metrics["source_hash_time_s"]
                + hash_metrics["backup_hash_time_s"], 3),
            "adb_content_bytes_transferred_to_host": 0,
        }
        report["source_inventory_id"] = source_id
        report["backup_inventory_id"] = backup_id
        report["analysis_note"] = (
            "Difference analysis uses path, basename, size, extension, and folder "
            "metadata only; it does not hash audio.")
        if a.json_out:
            json_path = Path(a.json_out)
        else:
            json_path = Path(os.environ.get("TEMP", ".")) / "PlaylistSync" / "reports" / \
                f"plan-{plan.id}.json"
            _validate_report_path(json_path, protected)
        csv_path = Path(a.csv_out) if a.csv_out else json_path.with_suffix(".csv")
        _validate_report_path(json_path, actual_roots)
        _validate_report_path(csv_path, actual_roots)
        write_json(json_path, report)
        write_csv(csv_path, plan, protected_details)
        print(summary_text(plan))
        print(f"JSON report: {json_path}")
        print(f"CSV report: {csv_path}")
        return 0
    finally:
        store.close()


def _show_plan(a: argparse.Namespace) -> int:
    store = _store(_roots(DEFAULT_SOURCE_ROOT, DEFAULT_BACKUP_ROOT))
    try:
        plan_id = a.plan_id or store.latest_plan_id()
        if not plan_id:
            raise StoreError("no saved plans")
        _print_json(store.get_plan(plan_id))
        return 0
    finally:
        store.close()


def _review_adoption(a: argparse.Namespace) -> int:
    roots = _roots(a.source_root, a.backup_root)
    store = _store(roots)
    try:
        inventory_id = store.latest_inventory_id("backup", a.backup_root)
        if not inventory_id:
            raise StoreError("scan-backup must run before review-adoption")
        inventory = store.load_inventory(inventory_id)
        groups = {entry.rel_path.split("/", 1)[0] for entry in inventory.files}
        if a.group not in groups:
            raise StoreError(
                f"adoption group {a.group!r} is not present in the latest backup inventory")
        decision = "released" if a.decision == "release" else "held"
        store.review_adoption(a.backup_root, a.group, decision)
        print(f"Recorded adoption decision: {a.group} -> {decision}")
        print("This records review state only; it does not alter any music files.")
        return 0
    finally:
        store.close()


def _analyze(a: argparse.Namespace) -> int:
    protected = _roots(a.source_root, a.backup_root)
    if a.json_out:
        _validate_report_path(Path(a.json_out), protected)
    store = _store(protected)
    try:
        source_id = store.latest_inventory_id("source", a.source_root)
        backup_id = store.latest_inventory_id("backup", a.backup_root)
        if not source_id or not backup_id:
            raise StoreError("scan-source and scan-backup must run before analyze")
        source = store.load_inventory(source_id)
        backup = store.load_inventory(backup_id)
        configured_names = store.protected_folders()
        hypotheses = list(a.folder_name or []) if a.count_protected else []
        names = sorted(set(configured_names) | set(hypotheses))
        protected_details = _protected_section(
            store, names, source, backup, hypotheses)
        source_non_protected = exclude_protected_folders(source, names)
        backup_non_protected = exclude_protected_folders(backup, names)
        report = {
            "app_version": __version__,
            "source_inventory_id": source_id,
            "backup_inventory_id": backup_id,
            "source_root": _relative_root(a.source_root),
            "backup_root": _relative_root(a.backup_root),
            "analysis": asdict(analyze_inventory_difference(
                source_non_protected, backup_non_protected)),
            "protected_folders": protected_details,
            "near_miss_names": _near_miss_names(hypotheses, source, backup),
            "method": "Metadata only; no file content was hashed.",
        }
        if a.json_out:
            write_json(Path(a.json_out), report)
        _print_json(report)
        return 0
    finally:
        store.close()


def _real_copy(a: argparse.Namespace) -> int:
    from .real_copy import cli_real_copy
    return cli_real_copy(a.plan, dry_run=a.dry_run)


def _real_change(a: argparse.Namespace) -> int:
    from .real_change import cli_real_change
    return cli_real_change(a.plan, dry_run=a.dry_run)


def _verify_baseline(a: argparse.Namespace) -> int:
    from .baseline_verification import verify_unverified_plan
    roots = _roots(DEFAULT_SOURCE_ROOT, DEFAULT_BACKUP_ROOT)
    _validate_database_path(default_database_path(), roots)
    with InventoryStore(default_database_path()) as store:
        plan = store.get_plan(a.plan)
        backup_row = store.connection.execute(
            "SELECT volume_identity FROM backup_inventory WHERE inventory_id = ?",
            (plan["backup_inventory_id"],)).fetchone()
        if not backup_row or not backup_row["volume_identity"]:
            raise StoreError("saved plan has no destination volume identity")
        source = AdbSourceAdapter(
            DEFAULT_ADB_SERIAL, DEFAULT_SOURCE_ROOT, adb_path=a.adb)
        report = verify_unverified_plan(
            store, a.plan, source, DEFAULT_BACKUP_ROOT,
            expected_serial=DEFAULT_ADB_SERIAL,
            expected_volume_identity=str(backup_row["volume_identity"]))
        _print_json(report)
        return 0 if report["files_mismatched"] == 0 else 2


def _sync(a: argparse.Namespace) -> int:
    from .real_sync import cli_sync
    return cli_sync(dry_run=a.dry_run)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="playlistsync")
    sub = parser.add_subparsers(dest="command", required=True)

    source = sub.add_parser("scan-source", help="observe a phone folder using read-only ADB")
    source.add_argument("--serial", default=DEFAULT_ADB_SERIAL)
    source.add_argument("--root", default=DEFAULT_SOURCE_ROOT)
    source.add_argument("--backup-root", default=DEFAULT_BACKUP_ROOT)
    source.add_argument("--adb", default="adb")
    source.set_defaults(fn=_scan_source)

    backup = sub.add_parser("scan-backup", help="observe one backup folder read-only")
    backup.add_argument("--root", default=DEFAULT_BACKUP_ROOT)
    backup.add_argument("--source-root", default=DEFAULT_SOURCE_ROOT)
    backup.set_defaults(fn=_scan_backup)

    compare = sub.add_parser("compare", help="build an unapproved proposal and reports")
    compare.add_argument("--source-root", default=DEFAULT_SOURCE_ROOT)
    compare.add_argument("--backup-root", default=DEFAULT_BACKUP_ROOT)
    compare.add_argument("--source-inventory")
    compare.add_argument("--backup-inventory")
    compare.add_argument("--hash-mode", choices=[m.value for m in HashingMode],
                         default=HashingMode.FAST.value)
    compare.add_argument("--mtime-tolerance", type=int, default=2)
    compare.add_argument("--max-deletion-fraction", type=float, default=0.05)
    compare.add_argument("--max-deletions", type=int, default=50)
    compare.add_argument("--json-out")
    compare.add_argument("--csv-out")
    compare.add_argument("--protected-folder", action="append",
                         help="explicit protected top-level folder for this comparison")
    compare.add_argument("--adb", default="adb")
    compare.set_defaults(fn=_compare)

    show = sub.add_parser("show-plan", help="display a saved proposal")
    show.add_argument("plan_id", nargs="?")
    show.set_defaults(fn=_show_plan)

    review = sub.add_parser("review-adoption",
                            help="release or hold backup-only adoption groups")
    review.add_argument("--backup-root", default=DEFAULT_BACKUP_ROOT)
    review.add_argument("--source-root", default=DEFAULT_SOURCE_ROOT)
    review.add_argument("--group", required=True)
    review.add_argument("--decision", choices=["release", "hold"], required=True)
    review.set_defaults(fn=_review_adoption)

    analyze = sub.add_parser("analyze", help="aggregate metadata-only tree differences")
    analyze.add_argument("--source-root", default=DEFAULT_SOURCE_ROOT)
    analyze.add_argument("--backup-root", default=DEFAULT_BACKUP_ROOT)
    analyze.add_argument("--count-protected", action="store_true")
    analyze.add_argument("--folder-name", action="append",
                         help="explicit folder-name hypothesis to count (repeatable)")
    analyze.add_argument("--json-out")
    analyze.set_defaults(fn=_analyze)

    real_copy = sub.add_parser(
        "real-copy",
        help="COPY_NEW-only runner (sync is preferred)")
    real_copy.add_argument("--plan", required=True)
    real_copy.add_argument("--dry-run", action="store_true")
    real_copy.set_defaults(fn=_real_copy)

    real_change = sub.add_parser(
        "real-change",
        help="separate update/quarantine runner (sync is preferred)")
    real_change.add_argument("--plan", required=True)
    real_change.add_argument("--dry-run", action="store_true")
    real_change.set_defaults(fn=_real_change)

    baseline_verify = sub.add_parser(
        "verify-baseline",
        help="target-hash common UNVERIFIED files and refresh matching baseline rows")
    baseline_verify.add_argument("--plan", required=True)
    baseline_verify.add_argument("--adb", default="adb")
    baseline_verify.set_defaults(fn=_verify_baseline)

    sync = sub.add_parser(
        "sync", help="build a fresh plan and run selected sync actions")
    sync.add_argument("--dry-run", action="store_true")
    sync.set_defaults(fn=_sync)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        return args.fn(args)
    except (PlaylistSyncError, OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
