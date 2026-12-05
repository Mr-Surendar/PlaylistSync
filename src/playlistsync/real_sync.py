"""One-process, fixed-root runner for selected sync operations."""
from __future__ import annotations

import csv
import hashlib
import json
import signal
import shutil
import sys
import threading
import uuid
from collections import Counter
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable, TextIO

from . import __version__
from .compare import Action, Classification, HashingMode, compare_inventories
from .dest.readonly_fs import INTERNAL_NAMES, ReadOnlyDestination, volume_identity
from .dest.writable_fs import REAL_BACKUP_ROOT, WritableDestination
from .errors import DeviceDisconnected, DestinationError, UnsafePath
from .execution import ExecutionEngine, ExecutionProgress, ExecutionResult
from .models import Inventory, InventoryStatus
from .paths import safe_join, validate_relative
from .real_backup import (
    AUTHORIZATION_PHRASE,
    MAX_SYNC_BYTES,
    MAX_SYNC_COUNT,
    RealBackupAuthorizationManager,
    RealSyncAuthorizationManager,
    plan_fingerprint,
)
from .real_copy import DEFAULT_REPORT_FOLDER, MINIMUM_FREE_SPACE_MARGIN, _inventory_matches
from .source.adb import AdbSourceAdapter
from .store import InventoryStore, StoreError, default_database_path


class RealSyncPreflightError(StoreError):
    """Fresh-plan preflight rejected sync before approval or authorization."""


@dataclass(frozen=True)
class RealSyncSummary:
    plan_id: str
    plan_version: int
    fingerprint: str
    source_serial: str
    backup_root: str
    volume_identity: str
    free_bytes: int
    items: tuple[dict, ...]
    excluded_bytes: int
    excluded_actions: dict[str, int]
    excluded_classifications: dict[str, int]
    excluded_review: tuple[dict, ...]
    unchanged_count: int
    unchanged_bytes: int
    quarantine_snapshot: tuple[tuple[str, bool, int | None, int], ...]


@dataclass
class RealSyncOutcome:
    verdict: str
    plan_id: str
    plan_version: int
    preflight: dict
    execution: dict | None
    verification: dict
    reasons: list[str]
    json_report: str | None = None
    csv_report: str | None = None


def _hash_path(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _operation_size(operation: dict) -> int:
    action = str(operation["action"])
    size = (operation["source_size"] if action == Action.UPDATE_FILE.value
            else operation["backup_size"]
            if action == Action.QUARANTINE_DELETE.value
            else operation["size"])
    if size is None:
        size = operation["size"]
    if size is None or int(size) < 0:
        raise RealSyncPreflightError(
            f"sync operation {operation['id']} has an invalid byte size")
    return int(size)


class RealSyncRunner:
    """Build a fresh FAST plan and run only selected COPY/UPDATE/QUARANTINE items."""

    def __init__(
        self,
        store: InventoryStore,
        *,
        source_root: str,
        serial: str,
        backup_root: str | Path = REAL_BACKUP_ROOT,
        adb_path: str = "adb",
        source_factory: Callable[[str, str, str], AdbSourceAdapter] | None = None,
        readonly_factory: Callable[..., ReadOnlyDestination] = ReadOnlyDestination,
        volume_identity_provider: Callable[[Path], str | None] = volume_identity,
        disk_usage: Callable[[Path], object] = shutil.disk_usage,
        input_fn: Callable[[str], str] = input,
        output: TextIO = sys.stdout,
        report_folder: str | Path = DEFAULT_REPORT_FOLDER,
        writer_factory: Callable[..., WritableDestination] = WritableDestination,
        engine_factory: Callable[..., ExecutionEngine] = ExecutionEngine,
        authorization_manager_factory: Callable[..., RealBackupAuthorizationManager]
        = RealSyncAuthorizationManager,
        cancel_event_factory: Callable[[], threading.Event] = threading.Event,
    ) -> None:
        self.store = store
        self.source_root = source_root
        self.serial = serial
        self.backup_root = Path(backup_root).expanduser().resolve(strict=False)
        self.adb_path = adb_path
        self.source_factory = source_factory or (
            lambda selected_serial, root, adb: AdbSourceAdapter(
                selected_serial, root, adb))
        self.readonly_factory = readonly_factory
        self.volume_identity_provider = volume_identity_provider
        self.disk_usage = disk_usage
        self.input_fn = input_fn
        self.output = output
        self.report_folder = Path(report_folder)
        self.writer_factory = writer_factory
        self.engine_factory = engine_factory
        self.authorization_manager_factory = authorization_manager_factory
        self.cancel_event_factory = cancel_event_factory

    def _scan_pair(self):
        source = self.source_factory(self.serial, self.source_root, self.adb_path)
        devices = source.discover()
        device = next((item for item in devices if item.identifier == self.serial), None)
        if device is None or not device.usable or not source.is_connected():
            raise DeviceDisconnected(
                f"phone {self.serial!r} is not connected and authorized "
                f"(state: {device.state if device else 'not detected'})")
        capabilities = source.probe()
        if not capabilities.can_enumerate:
            raise RealSyncPreflightError(
                "phone cannot provide a complete read-only inventory")
        source_inventory = source.enumerate()
        if (source_inventory.status is not InventoryStatus.COMPLETE
                or source_inventory.errors):
            raise RealSyncPreflightError(
                f"fresh phone inventory is {source_inventory.status.value}: "
                + "; ".join(source_inventory.errors[:5]))

        measured_identity = self.volume_identity_provider(self.backup_root)
        if not measured_identity:
            raise DestinationError("G: volume identity is unavailable")
        readonly = self.readonly_factory(
            self.backup_root,
            forbidden_roots=[Path(self.source_root), self.store.path.parent],
            expected_volume_identity=measured_identity)
        destination_status = readonly.validate()
        if (not destination_status.ok
                or destination_status.volume_identity != measured_identity):
            raise DestinationError(
                "G: root/volume preflight failed: "
                + "; ".join(destination_status.problems))
        backup_inventory = readonly.enumerate()
        if (backup_inventory.status is not InventoryStatus.COMPLETE
                or backup_inventory.errors):
            raise RealSyncPreflightError(
                f"fresh G: inventory is {backup_inventory.status.value}: "
                + "; ".join(backup_inventory.errors[:5]))
        if not source.is_connected():
            raise DeviceDisconnected("phone disconnected during fresh inventory")
        return source, capabilities, source_inventory, backup_inventory, measured_identity

    def _build_fresh_plan(self, *, persist: bool):
        source, capabilities, source_inventory, backup_inventory, identity = (
            self._scan_pair())
        session_id = self.store.new_session() if persist else None
        model = ""
        device = next(
            (item for item in source.discover() if item.identifier == self.serial),
            None)
        if device is not None:
            import re
            model_match = re.search(r"(?:^|\s)model:([^\s]+)", device.description)
            model = model_match.group(1) if model_match else ""
        if persist:
            assert session_id is not None
            source_id = self.store.save_inventory(
                "source", source_inventory, self.source_root, session_id,
                serial=self.serial, model=model)
            backup_id = self.store.save_inventory(
                "backup", backup_inventory, str(self.backup_root), session_id,
                volume_identity=identity)
        else:
            source_id = f"dry-run-source-{uuid.uuid4()}"
            backup_id = f"dry-run-backup-{uuid.uuid4()}"
        baseline = self.store.baseline(
            self.serial, self.source_root, str(self.backup_root), identity)
        baseline_metadata = self.store.baseline_write_metadata(
            self.serial, self.source_root, str(self.backup_root), identity)
        plan = compare_inventories(
            source_inventory, backup_inventory, source_id, backup_id,
            source_root=Path(self.source_root).name,
            backup_root=self.backup_root.name,
            session_id=session_id,
            baseline=baseline,
            baseline_write_metadata=baseline_metadata,
            adoption_releases=self.store.adoption_releases(str(self.backup_root)),
            hashing_mode=HashingMode.FAST,
            plan_version=(self.store.next_plan_version(source_id, backup_id)
                          if persist else 1),
            max_deletion_fraction=0.05,
            max_deletions=50)
        if persist:
            self.store.save_plan(plan)
            assert session_id is not None
            self.store.finish_session(session_id, plan.status)
        if not capabilities.source_side_hash and any(
                item.action in {Action.COPY_NEW.value, Action.UPDATE_FILE.value}
                for item in plan.operations):
            raise RealSyncPreflightError(
                "device-side sha256sum is unavailable; verified writes are blocked")
        return source, capabilities, source_inventory, backup_inventory, identity, plan

    def _music_path(self, rel_path: str) -> Path:
        rel_path = validate_relative(rel_path)
        if any(part.casefold() in {name.casefold() for name in INTERNAL_NAMES}
               for part in rel_path.split("/")):
            raise UnsafePath("PlaylistSync internal folders cannot be music paths")
        target = safe_join(self.backup_root, rel_path)
        current = self.backup_root
        for component in rel_path.split("/"):
            current = current / component
            if current.is_symlink():
                raise UnsafePath(f"symlink component is not a music path: {current}")
        return target

    def _quarantine_snapshot(self):
        root = self.backup_root / ".playlistsync-quarantine"
        if not root.exists():
            return ()
        if root.is_symlink() or not root.is_dir():
            raise UnsafePath("existing quarantine path is not a safe directory")
        snapshot = []
        for path in root.rglob("*"):
            if path.is_symlink():
                raise UnsafePath(f"symlink in existing quarantine: {path}")
            info = path.stat()
            snapshot.append((
                path.relative_to(self.backup_root).as_posix(), path.is_dir(),
                info.st_size if path.is_file() else None, int(info.st_mtime)))
        return tuple(sorted(snapshot))

    def _preflight(self, *, persist: bool):
        source, capabilities, source_inventory, backup_inventory, identity, plan = (
            self._build_fresh_plan(persist=persist))
        if plan.status == "REQUIRES_REVIEW" or plan.circuit_breaker_tripped:
            raise RealSyncPreflightError("fresh plan requires review; sync is blocked")
        if Path(self.backup_root).resolve(strict=False) != self.backup_root:
            raise RealSyncPreflightError("configured destination root is not canonical")
        if persist:
            if self.store.latest_complete_inventory_id(
                    "source", self.source_root) != plan.source_inventory_id:
                raise RealSyncPreflightError(
                    "fresh phone inventory is no longer latest")
            if self.store.latest_complete_inventory_id(
                    "backup", str(self.backup_root)) != plan.backup_inventory_id:
                raise RealSyncPreflightError(
                    "fresh G: inventory is no longer latest")
        if not source.is_connected():
            raise DeviceDisconnected("phone disconnected after the fresh scan")

        candidates = [
            operation for operation in plan.operations
            if operation.action in {
                Action.COPY_NEW.value, Action.UPDATE_FILE.value,
                Action.QUARANTINE_DELETE.value}
        ]
        if len(candidates) > MAX_SYNC_COUNT:
            raise RealSyncPreflightError(
                f"fresh plan has {len(candidates)} sync candidates; limit is "
                f"{MAX_SYNC_COUNT}")
        candidate_bytes = 0
        source_entries = {entry.rel_path: entry for entry in source_inventory.files}
        backup_entries = {entry.rel_path: entry for entry in backup_inventory.files}
        numbered: list[dict] = []
        action_order = {
            Action.COPY_NEW.value: 0,
            Action.UPDATE_FILE.value: 1,
            Action.QUARANTINE_DELETE.value: 2,
        }
        for number, operation in enumerate(
                sorted(candidates, key=lambda item: (
                    action_order[item.action],
                    item.source_path or item.backup_path or "")), start=1):
            action = operation.action
            size = _operation_size({
                "id": operation.id, "action": action,
                "source_size": operation.source_size,
                "backup_size": operation.backup_size, "size": operation.size,
            })
            candidate_bytes += size
            if operation.approved:
                raise RealSyncPreflightError(
                    "fresh-plan operations must be unapproved")
            if self.store.latest_journal_state(operation.id) is not None:
                raise RealSyncPreflightError(
                    f"operation {operation.id} already has a journal")
            if operation.classification == Classification.BACKUP_ONLY_AT_ADOPTION.value:
                raise RealSyncPreflightError(
                    "adoption-held items cannot be executable sync candidates")

            if action == Action.COPY_NEW.value:
                if not operation.source_path or operation.backup_path:
                    raise RealSyncPreflightError(
                        f"COPY_NEW {operation.id} has unsafe paths")
                rel_path = validate_relative(operation.source_path)
                source_entry = source_entries.get(rel_path)
                if source_entry is None or source_entry.size != size:
                    raise RealSyncPreflightError(
                        f"COPY_NEW source metadata differs from plan: {rel_path}")
                if self._music_path(rel_path).exists():
                    raise RealSyncPreflightError(
                        f"COPY_NEW target already exists; refusing overwrite: {rel_path}")
                item = {
                    "number": number, "operation_id": operation.id,
                    "action": action, "path": rel_path, "size": size,
                    "source_mtime": source_entry.mtime,
                }
            elif action == Action.UPDATE_FILE.value:
                if (not operation.source_path or not operation.backup_path
                        or operation.source_path != operation.backup_path):
                    raise RealSyncPreflightError(
                        f"UPDATE_FILE {operation.id} has unsafe paths")
                rel_path = validate_relative(operation.source_path)
                source_entry = source_entries.get(rel_path)
                backup_entry = backup_entries.get(rel_path)
                target = self._music_path(rel_path)
                if (source_entry is None or backup_entry is None
                        or not target.is_file()
                        or source_entry.size != size
                        or backup_entry.size != operation.backup_size
                        or source_entry.mtime != operation.source_mtime
                        or backup_entry.mtime != operation.backup_mtime):
                    raise RealSyncPreflightError(
                        f"UPDATE_FILE metadata differs from fresh plan: {rel_path}")
                item = {
                    "number": number, "operation_id": operation.id,
                    "action": action, "path": rel_path, "size": size,
                    "old_size": backup_entry.size, "old_mtime": backup_entry.mtime,
                    "source_mtime": source_entry.mtime,
                }
            else:
                if operation.source_path or not operation.backup_path:
                    raise RealSyncPreflightError(
                        f"QUARANTINE_DELETE {operation.id} has unsafe paths")
                rel_path = validate_relative(operation.backup_path)
                backup_entry = backup_entries.get(rel_path)
                target = self._music_path(rel_path)
                if (backup_entry is None or not target.is_file()
                        or backup_entry.size != size
                        or backup_entry.mtime != operation.backup_mtime):
                    raise RealSyncPreflightError(
                        f"QUARANTINE_DELETE metadata differs from fresh plan: {rel_path}")
                item = {
                    "number": number, "operation_id": operation.id,
                    "action": action, "path": rel_path, "size": size,
                    "old_mtime": backup_entry.mtime,
                }
            numbered.append(item)

        if candidate_bytes > MAX_SYNC_BYTES:
            raise RealSyncPreflightError(
                f"fresh-plan sync candidates total {candidate_bytes:,} bytes; "
                f"limit is {MAX_SYNC_BYTES:,}")
        temp_folder = self.backup_root / ".playlistsync-tmp"
        if temp_folder.exists():
            raise RealSyncPreflightError(
                "leftover .playlistsync-tmp exists on G:; inspect recovery first")
        write_bytes = sum(
            item["size"] for item in numbered
            if item["action"] in {Action.COPY_NEW.value, Action.UPDATE_FILE.value})
        free_bytes = int(self.disk_usage(self.backup_root).free)
        required_free = (write_bytes + MINIMUM_FREE_SPACE_MARGIN
                         if write_bytes else 0)
        if free_bytes < required_free:
            raise DestinationError(
                f"insufficient G: free space: need {required_free:,} bytes "
                f"({write_bytes:,} write bytes plus 2 GiB), have {free_bytes:,}")
        if write_bytes and not capabilities.source_side_hash:
            raise RealSyncPreflightError(
                "device-side sha256sum is unavailable; verified writes are blocked")

        excluded = [operation for operation in plan.operations
                    if operation.action not in {
                        Action.COPY_NEW.value, Action.UPDATE_FILE.value,
                        Action.QUARANTINE_DELETE.value}]
        excluded_actions = dict(Counter(item.action for item in excluded))
        excluded_classifications = dict(
            Counter(item.classification for item in excluded))
        review_rows = []
        for operation in excluded:
            if (operation.action == Action.REQUIRES_REVIEW.value
                    or operation.classification
                    == Classification.BACKUP_ONLY_AT_ADOPTION.value):
                review_rows.append({
                    "operation_id": operation.id,
                    "action": operation.action,
                    "classification": operation.classification,
                    "path": operation.source_path or operation.backup_path or "",
                    "size": operation.size,
                    "reason": operation.reason,
                })
        unchanged = [
            operation for operation in excluded
            if operation.classification == Classification.UNCHANGED_FILE.value
        ]
        plan_data = (self.store.get_plan(plan.id) if persist else asdict(plan))
        summary = RealSyncSummary(
            plan.id, plan.version, plan_fingerprint(plan_data),
            self.serial, str(self.backup_root), identity, free_bytes,
            tuple(numbered),
            sum(int(operation.size or 0) for operation in excluded),
            excluded_actions, excluded_classifications,
            tuple(review_rows), len(unchanged),
            sum(int(item.size or 0) for item in unchanged),
            self._quarantine_snapshot())
        return summary, source, source_inventory, backup_inventory, identity

    def _show_summary(self, summary: RealSyncSummary) -> None:
        print("SYNC PREFLIGHT — fresh FAST plan; no music files changed",
              file=self.output)
        print(f"Plan: {summary.plan_id} v{summary.plan_version}", file=self.output)
        print(f"Phone serial: {summary.source_serial}", file=self.output)
        print(f"G: root: {summary.backup_root}", file=self.output)
        print(f"G: measured volume identity: {summary.volume_identity}",
              file=self.output)
        print(f"G: free space: {summary.free_bytes:,} bytes", file=self.output)
        for action, label in (
                (Action.COPY_NEW.value, "NEW / COPY_NEW"),
                (Action.UPDATE_FILE.value, "UPDATED / UPDATE_FILE"),
                (Action.QUARANTINE_DELETE.value,
                 "REMOVED-FROM-PHONE / QUARANTINE_DELETE")):
            items = [item for item in summary.items if item["action"] == action]
            total = sum(int(item["size"]) for item in items)
            print(f"{label}: {len(items)} item(s), {total:,} bytes",
                  file=self.output)
            for item in items:
                print(f"  {item['number']}. {item['path']} — "
                      f"{item['size']:,} bytes — {item['operation_id']}",
                      file=self.output)
        print(f"Unchanged: {summary.unchanged_count} item(s), "
              f"{summary.unchanged_bytes:,} bytes", file=self.output)
        excluded_count = sum(summary.excluded_actions.values())
        print(f"Excluded total: {excluded_count} item(s), "
              f"{summary.excluded_bytes:,} bytes", file=self.output)
        print("Excluded action counts: "
              f"{json.dumps(summary.excluded_actions, sort_keys=True)}",
              file=self.output)
        print("Excluded classification counts: "
              f"{json.dumps(summary.excluded_classifications, sort_keys=True)}",
              file=self.output)
        print("Review/held items (never executable):", file=self.output)
        for item in summary.excluded_review:
            print(f"  {item['path']} — {item['size'] or 0:,} bytes — "
                  f"{item['action']} / "
                  f"{item['classification']} — {item['operation_id']} — "
                  f"{item['reason']}", file=self.output)
        if not summary.excluded_review:
            print("  none", file=self.output)

    @staticmethod
    def _parse_numbers(raw: str, valid: set[int], label: str) -> set[int]:
        if not raw.strip():
            return set()
        parts = [part.strip() for part in raw.split(",")]
        if (any(not part.isdecimal() for part in parts)
                or len(parts) != len(set(parts))):
            raise RealSyncPreflightError(
                f"{label} must contain unique listed item numbers")
        numbers = {int(part) for part in parts}
        if not numbers <= valid:
            invalid = sorted(numbers - valid)
            raise RealSyncPreflightError(
                f"{label} contains unavailable item numbers: {invalid}")
        return numbers

    def _select(self, summary: RealSyncSummary) -> list[dict]:
        default_items = [
            item for item in summary.items
            if item["action"] in {
                Action.COPY_NEW.value, Action.UPDATE_FILE.value}
        ]
        default_numbers = {int(item["number"]) for item in default_items}
        raw_deselect = self.input_fn(
            "Numbers to deselect from NEW/UPDATED (comma-separated; Enter keeps all): ")
        deselected = self._parse_numbers(
            raw_deselect, default_numbers, "deselection")
        quarantine_items = [
            item for item in summary.items
            if item["action"] == Action.QUARANTINE_DELETE.value
        ]
        quarantine_numbers = {int(item["number"]) for item in quarantine_items}
        raw_quarantine = self.input_fn(
            "Quarantine numbers to include (comma-separated; Enter selects none, "
            f"or type QUARANTINE ALL {len(quarantine_items)}): ")
        if raw_quarantine == f"QUARANTINE ALL {len(quarantine_items)}" \
                and quarantine_items:
            selected_quarantine = quarantine_numbers
        else:
            if raw_quarantine.startswith("QUARANTINE ALL"):
                raise RealSyncPreflightError(
                    "count-specific quarantine selection phrase did not match")
            selected_quarantine = self._parse_numbers(
                raw_quarantine, quarantine_numbers, "quarantine selection")
        selected_numbers = (
            default_numbers - deselected) | selected_quarantine
        selected = [
            item for item in summary.items
            if int(item["number"]) in selected_numbers
        ]
        if len(selected) > MAX_SYNC_COUNT:
            raise RealSyncPreflightError(
                f"selection exceeds the {MAX_SYNC_COUNT}-item limit")
        selected_bytes = sum(int(item["size"]) for item in selected)
        if selected_bytes > MAX_SYNC_BYTES:
            raise RealSyncPreflightError(
                f"selection exceeds the {MAX_SYNC_BYTES:,}-byte limit")
        return selected

    def _assert_live_pair(
        self, summary: RealSyncSummary, source: AdbSourceAdapter,
        before_source: Inventory, before_backup: Inventory,
    ) -> None:
        plan = self.store.get_plan(summary.plan_id)
        source_meta = self.store.inventory_metadata(plan["source_inventory_id"])
        backup_meta = self.store.inventory_metadata(plan["backup_inventory_id"])
        if (int(plan["version"]) != summary.plan_version
                or plan_fingerprint(plan) != summary.fingerprint):
            raise RealSyncPreflightError(
                "plan changed after the summary; no authorization was created")
        if (self.store.latest_complete_inventory_id("source", source_meta["root"])
                != plan["source_inventory_id"]
                or self.store.latest_complete_inventory_id(
                    "backup", backup_meta["root"]) != plan["backup_inventory_id"]):
            raise RealSyncPreflightError(
                "fresh plan became stale after the summary")
        if not source.is_connected():
            raise DeviceDisconnected("phone disconnected before authorization")
        current_source = source.enumerate()
        readonly = self.readonly_factory(
            self.backup_root,
            forbidden_roots=[Path(self.source_root), self.store.path.parent],
            expected_volume_identity=summary.volume_identity)
        status = readonly.validate()
        current_identity = self.volume_identity_provider(self.backup_root)
        if (not status.ok or status.volume_identity != summary.volume_identity
                or current_identity != summary.volume_identity):
            raise DestinationError("G: volume identity changed before authorization")
        current_backup = readonly.enumerate()
        if (not source.is_connected()
                or not _inventory_matches(before_source, current_source)
                or not _inventory_matches(before_backup, current_backup)):
            raise RealSyncPreflightError(
                "fresh plan is stale: phone or G: inventory changed after summary")

    def run(self, *, dry_run: bool = False) -> RealSyncOutcome | None:
        summary, source, before_source, before_backup, identity = self._preflight(
            persist=not dry_run)
        self._show_summary(summary)
        if dry_run:
            print("DRY RUN — stopped after read-only scans and summary; "
                  "no database, report, approval, authorization, or media "
                  "writes were made.", file=self.output)
            return None

        selected = self._select(summary)
        if not selected:
            print("No operations selected; nothing was approved or written.",
                  file=self.output)
            return None
        selected_ids = [str(item["operation_id"]) for item in selected]
        selected_bytes = sum(int(item["size"]) for item in selected)
        write_bytes = sum(
            int(item["size"]) for item in selected
            if item["action"] in {
                Action.COPY_NEW.value, Action.UPDATE_FILE.value})
        required_free = (write_bytes + MINIMUM_FREE_SPACE_MARGIN
                         if write_bytes else 0)
        if summary.free_bytes < required_free:
            raise DestinationError(
                f"insufficient G: free space: need {required_free:,} bytes, "
                f"have {summary.free_bytes:,}")
        quarantine_count = sum(
            item["action"] == Action.QUARANTINE_DELETE.value for item in selected)
        print(f"Exact selected scope: {len(selected)} operation(s), "
              f"{selected_bytes:,} bytes", file=self.output)
        print(f"Selected operation IDs: {', '.join(selected_ids)}",
              file=self.output)

        typed_plan = self.input_fn(
            f"Type the exact plan ID to authorize ({summary.plan_id}): ")
        typed_phrase = self.input_fn(
            f"Type exactly {AUTHORIZATION_PHRASE!r}: ")
        if typed_plan != summary.plan_id:
            raise RealSyncPreflightError(
                "typed plan ID did not exactly match; nothing was approved or written")
        if typed_phrase != AUTHORIZATION_PHRASE:
            raise RealSyncPreflightError(
                "authorization phrase did not match exactly; nothing was approved or written")
        if quarantine_count:
            expected_quarantine = f"QUARANTINE {quarantine_count} FILES"
            typed_quarantine = self.input_fn(
                f"Type exactly {expected_quarantine!r}: ")
            if typed_quarantine != expected_quarantine:
                raise RealSyncPreflightError(
                    "quarantine confirmation did not match; "
                    "nothing was approved or written")

        self._assert_live_pair(summary, source, before_source, before_backup)
        approval_id = self.store.record_approval(
            summary.plan_id, summary.plan_version, selected_ids,
            summary.source_serial, identity)
        manager = self.authorization_manager_factory(
            self.store, real_backup_root=self.backup_root)
        authorization = None
        try:
            answers = iter((typed_plan, typed_phrase))
            authorization = manager.create(
                plan_id=summary.plan_id, plan_version=summary.plan_version,
                operation_ids=selected_ids, volume_identity=identity,
                expected_plan_fingerprint=summary.fingerprint,
                input_fn=lambda _prompt: next(answers))
            writer = self.writer_factory(
                self.backup_root, allowed_roots=[self.backup_root],
                expected_volume_identity=identity,
                real_backup_authorization=authorization,
                authorization_signature_verifier=manager.verify_signature,
                authorization_write_gate=manager.writer_is_authorized)
            engine = self.engine_factory(
                self.store, source, writer,
                real_backup_authorization_manager=manager)
            cancel = self.cancel_event_factory()
            previous_handler = signal.getsignal(signal.SIGINT)
        except BaseException as exc:
            if authorization is not None:
                manager.expire(
                    authorization.id,
                    f"sync runner setup failed: {type(exc).__name__}")
            raise

        phase = {
            Action.COPY_NEW.value: 0,
            Action.UPDATE_FILE.value: 1,
            Action.QUARANTINE_DELETE.value: 2,
        }
        execution_order = [
            str(item["operation_id"]) for item in sorted(
                selected, key=lambda item: (phase[item["action"]], item["path"]))
        ]
        try:
            def request_cancel(signal_number, frame) -> None:
                del signal_number, frame
                cancel.set()

            signal.signal(signal.SIGINT, request_cancel)
            print("Applying in order: NEW, UPDATED, then REMOVED-FROM-PHONE "
                  "(Ctrl+C requests a clean cancel).", file=self.output)
            result = engine.execute(
                summary.plan_id, summary.plan_version, approval_id,
                cancel=cancel, progress=self._progress, report_folder=None,
                real_backup_authorization_id=authorization.id,
                stop_on_failure=True, operation_order=execution_order,
                advance_baseline_on_commit=True)
        except BaseException:
            current = manager.load(authorization.id)
            if current.status == "ISSUED":
                manager.expire(
                    authorization.id, "sync runner exited before execution")
            elif current.status == "USED":
                manager.finish(current, "SYNC_RUNNER_EXCEPTION")
            raise
        finally:
            signal.signal(signal.SIGINT, previous_handler)

        readonly = self.readonly_factory(
            self.backup_root,
            forbidden_roots=[Path(self.source_root), self.store.path.parent],
            expected_volume_identity=identity)
        post_status = readonly.validate()
        post_identity = self.volume_identity_provider(self.backup_root)
        post_backup = readonly.enumerate()
        reasons, verification = self._verify_post_run(
            summary, before_backup, post_backup, selected, result, manager,
            authorization.id, post_identity)
        if not post_status.ok:
            reasons.append("post-run G: validation failed: "
                           + "; ".join(post_status.problems))
        if (post_status.volume_identity != identity or post_identity != identity):
            reasons.append("post-run G: volume identity changed or is unavailable")
        outcome = RealSyncOutcome(
            "PASS" if not reasons else "FAIL", summary.plan_id,
            summary.plan_version,
            {
                "source_serial": summary.source_serial,
                "backup_root": summary.backup_root,
                "volume_identity": identity,
                "free_bytes_before": summary.free_bytes,
                "selected_count": len(selected),
                "selected_bytes": selected_bytes,
                "selected_operation_ids": selected_ids,
                "selected_actions": [item["action"] for item in selected],
                "execution_order": execution_order,
                "excluded_actions": summary.excluded_actions,
                "excluded_classifications": summary.excluded_classifications,
            },
            result.as_report(), verification, reasons)
        self._write_report(outcome)
        print(f"{outcome.verdict}: " + (
            "only selected changes were verified."
            if outcome.verdict == "PASS" else "; ".join(reasons)),
            file=self.output)
        return outcome

    def _progress(self, update: ExecutionProgress) -> None:
        print(f"\r{update.current_file}: {update.bytes_completed:,}/"
              f"{update.total_bytes:,} bytes", file=self.output, end="", flush=True)

    def _journal_detail(self, operation_id: str, state: str) -> dict:
        row = self.store.connection.execute(
            """SELECT detail FROM operation_journal
            WHERE operation_id = ? AND state = ?
            ORDER BY rowid DESC LIMIT 1""", (operation_id, state)).fetchone()
        if row is None:
            return {}
        try:
            value = json.loads(row["detail"])
        except (TypeError, json.JSONDecodeError):
            return {}
        return value if isinstance(value, dict) else {}

    def _verify_post_run(
        self, summary: RealSyncSummary, before: Inventory, after: Inventory,
        selected: list[dict], execution: ExecutionResult,
        manager: RealBackupAuthorizationManager, authorization_id: str,
        post_identity: str | None,
    ) -> tuple[list[str], dict]:
        reasons: list[str] = []
        if after.status is not InventoryStatus.COMPLETE or after.errors:
            reasons.append(
                f"post-run G: inventory is {after.status.value}: "
                + "; ".join(after.errors[:5]))
        before_entries = {entry.rel_path: entry for entry in before.entries}
        after_entries = {entry.rel_path: entry for entry in after.entries}
        before_files = {p: e for p, e in before_entries.items() if not e.is_dir}
        after_files = {p: e for p, e in after_entries.items() if not e.is_dir}
        added = set(after_files) - set(before_files)
        removed = set(before_files) - set(after_files)
        changed = {
            path for path in before_files.keys() & after_files.keys()
            if (before_files[path].size, before_files[path].mtime)
            != (after_files[path].size, after_files[path].mtime)
        }
        selected_by_id = {str(item["operation_id"]): item for item in selected}
        committed_ids = {
            item.operation_id for item in execution.operations
            if item.state == "COMMITTED"
        }
        committed = [
            selected_by_id[operation_id] for operation_id in committed_ids
            if operation_id in selected_by_id
        ]
        expected_added = {
            str(item["path"]) for item in committed
            if item["action"] == Action.COPY_NEW.value}
        expected_updated = {
            str(item["path"]) for item in committed
            if item["action"] == Action.UPDATE_FILE.value}
        expected_removed = {
            str(item["path"]) for item in committed
            if item["action"] == Action.QUARANTINE_DELETE.value}
        if added != expected_added:
            reasons.append(
                f"added files differ from committed COPY_NEW operations: "
                f"{sorted(added)}")
        if removed != expected_removed:
            reasons.append(
                f"removed files differ from committed quarantine operations: "
                f"{sorted(removed)}")
        if changed != expected_updated:
            reasons.append(
                f"changed files differ from committed updates: {sorted(changed)}")

        before_dirs = {p for p, e in before_entries.items() if e.is_dir}
        after_dirs = {p for p, e in after_entries.items() if e.is_dir}
        expected_new_dirs = {
            "/".join(path.split("/")[:depth])
            for path in expected_added
            for depth in range(1, len(path.split("/")))
        }
        if after_dirs - before_dirs - expected_new_dirs:
            reasons.append("unexpected directories were added to G:")
        if before_dirs - after_dirs:
            reasons.append("directories unexpectedly disappeared from G:")
        allowed_dir_mtime = {
            "/".join(item["path"].split("/")[:depth])
            for item in committed
            for depth in range(1, len(item["path"].split("/")))
        }
        changed_dirs = {
            path for path in before_dirs & after_dirs
            if before_entries[path].mtime != after_entries[path].mtime
        }
        if changed_dirs - allowed_dir_mtime:
            reasons.append(
                f"unrelated directory metadata changed: {sorted(changed_dirs - allowed_dir_mtime)}")

        hashes: list[dict] = []
        expected_quarantine: set[str] = set()
        for item in committed:
            operation_id = str(item["operation_id"])
            action = str(item["action"])
            if action in {Action.COPY_NEW.value, Action.UPDATE_FILE.value}:
                detail = self._journal_detail(operation_id, "VERIFIED")
                expected_hash = detail.get("sha256")
                target = self._music_path(str(item["path"]))
                local_hash = _hash_path(target) if target.is_file() else None
                matches = isinstance(expected_hash, str) and local_hash == expected_hash
                if not matches:
                    reasons.append(
                        f"written file hash differs from device hash: {item['path']}")
                current_entry = after_files.get(str(item["path"]))
                if (current_entry is None
                        or current_entry.size != item["size"]
                        or current_entry.mtime != item.get("source_mtime")):
                    reasons.append(
                        f"written file size/mtime differs from source metadata: "
                        f"{item['path']}")
                hashes.append({
                    "path": item["path"], "operation_id": operation_id,
                    "device_sha256": expected_hash, "local_sha256": local_hash,
                    "matches": matches,
                })
                if action == Action.UPDATE_FILE.value:
                    update_detail = self._journal_detail(operation_id, "VERIFIED")
                    previous_rel = update_detail.get("previous_rel")
                    old_hash = update_detail.get("old_sha256")
                    if not isinstance(previous_rel, str) or not isinstance(old_hash, str):
                        reasons.append(
                            f"old update version was not journalled: {item['path']}")
                    else:
                        previous = safe_join(self.backup_root, previous_rel)
                        previous_hash = _hash_path(previous) if previous.is_file() else None
                        if previous_hash != old_hash:
                            reasons.append(
                                f"old update version quarantine hash failed: {item['path']}")
                        expected_quarantine.add(previous_rel)
                        hashes.append({
                            "path": item["path"], "operation_id": operation_id,
                            "quarantine_sha256": previous_hash,
                            "journal_sha256": old_hash,
                            "matches": previous_hash == old_hash,
                        })
            elif action == Action.QUARANTINE_DELETE.value:
                detail = self._journal_detail(operation_id, "COMMITTED")
                quarantine_rel = detail.get("quarantine_rel")
                digest = detail.get("sha256")
                if not isinstance(quarantine_rel, str) or not isinstance(digest, str):
                    reasons.append(
                        f"quarantine journal is incomplete: {item['path']}")
                    continue
                retained = safe_join(self.backup_root, quarantine_rel)
                actual_hash = _hash_path(retained) if retained.is_file() else None
                if actual_hash != digest:
                    reasons.append(
                        f"quarantined file hash verification failed: {item['path']}")
                expected_quarantine.add(quarantine_rel)
                hashes.append({
                    "path": item["path"], "operation_id": operation_id,
                    "quarantine_sha256": actual_hash,
                    "journal_sha256": digest, "matches": actual_hash == digest,
                })

        if (self.backup_root / ".playlistsync-tmp").exists():
            reasons.append("leftover .playlistsync-tmp exists after execution")
        quarantine_after = self._quarantine_snapshot()
        before_quarantine = {
            path: (is_dir, size, mtime)
            for path, is_dir, size, mtime in summary.quarantine_snapshot
        }
        after_quarantine = {
            path: (is_dir, size, mtime)
            for path, is_dir, size, mtime in quarantine_after
        }
        added_quarantine = set(after_quarantine) - set(before_quarantine)
        expected_new_files = expected_quarantine - set(before_quarantine)
        expected_new_dirs = {
            "/".join(path.split("/")[:depth])
            for path in expected_new_files
            for depth in range(2, len(path.split("/")))
            if "/".join(path.split("/")[:depth]).startswith(
                ".playlistsync-quarantine")
        }
        expected_new_entries = expected_new_files | expected_new_dirs
        if added_quarantine != expected_new_entries:
            reasons.append(
                "quarantine additions differ from committed updates/deletions")
        for path, data in before_quarantine.items():
            if (path not in after_quarantine
                    or after_quarantine[path][0] != data[0]
                    or (not data[0] and after_quarantine[path] != data)):
                reasons.append(f"pre-existing quarantine content changed: {path}")
                break

        if execution.state != "FULLY_SUCCESSFUL":
            reasons.append(f"execution ended in state {execution.state}")
        if set(selected_by_id) != set(item.operation_id for item in execution.operations):
            reasons.append("execution report operation set differs from selected IDs")
        if any(item.action not in {
                Action.COPY_NEW.value, Action.UPDATE_FILE.value,
                Action.QUARANTINE_DELETE.value}
               for item in execution.operations):
            reasons.append("execution report contains an excluded operation")
        reasons.extend(execution.failures)
        authorization = manager.load(authorization_id)
        events = manager.events(authorization_id)
        if (authorization.status != "EXPIRED"
                or not {"CREATED", "USED", "EXPIRED"}
                <= {str(item["event"]) for item in events}):
            reasons.append("authorization lifecycle did not reach CREATED/USED/EXPIRED")

        return reasons, {
            "inventory_status": after.status.value,
            "volume_identity": post_identity,
            "added_files": sorted(added),
            "removed_files": sorted(removed),
            "changed_files": sorted(changed),
            "committed_operation_ids": sorted(committed_ids),
            "hash_checks": hashes,
            "quarantine_additions": sorted(added_quarantine),
            "expected_quarantine_additions": sorted(expected_new_entries),
            "temporary_folder_absent": not (
                self.backup_root / ".playlistsync-tmp").exists(),
            "authorization_status": authorization.status,
            "authorization_events": events,
            "execution_state": execution.state,
        }

    def _write_report(self, outcome: RealSyncOutcome) -> None:
        from .cli import _validate_report_path
        protected = [Path(self.source_root), self.backup_root]
        json_path = self.report_folder / f"sync-{outcome.plan_id}.json"
        csv_path = self.report_folder / f"sync-{outcome.plan_id}.csv"
        for path in (json_path, csv_path):
            _validate_report_path(path, protected)
        self.report_folder.mkdir(parents=True, exist_ok=True)
        payload = {
            "app_version": __version__,
            "plan_id": outcome.plan_id,
            "plan_version": outcome.plan_version,
            "verdict": outcome.verdict,
            "preflight": outcome.preflight,
            "execution": outcome.execution,
            "verification": outcome.verification,
            "reasons": outcome.reasons,
            "content_policy": "No audio content is included.",
        }
        json_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8")
        with csv_path.open("w", newline="", encoding="utf-8-sig") as stream:
            writer = csv.DictWriter(stream, fieldnames=[
                "operation_id", "action", "path", "state", "verification",
                "bytes_written", "error",
            ])
            writer.writeheader()
            for operation in (outcome.execution or {}).get("operations", []):
                writer.writerow(operation)
        outcome.json_report = str(json_path)
        outcome.csv_report = str(csv_path)


def cli_sync(*, dry_run: bool = False) -> int:
    from .cli import _validate_database_path
    source_root = "/storage/F002-EAF4/My Playlist"
    serial = "48da8768"
    backup_root = REAL_BACKUP_ROOT
    _validate_database_path(
        default_database_path(), [Path(source_root), backup_root])
    with InventoryStore(default_database_path()) as store:
        runner = RealSyncRunner(
            store, source_root=source_root, serial=serial,
            backup_root=backup_root)
        outcome = runner.run(dry_run=dry_run)
    if outcome is None or outcome.verdict == "PASS":
        return 0
    return 1
