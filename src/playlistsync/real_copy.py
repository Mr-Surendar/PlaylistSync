"""Single-process, narrowly-scoped runner for the authorized 5C copy."""
from __future__ import annotations

import csv
import hashlib
import json
import os
import shutil
import signal
import sys
import threading
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, TextIO

from . import __version__
from .compare import Action, Classification
from .dest.readonly_fs import INTERNAL_NAMES, ReadOnlyDestination, volume_identity
from .dest.writable_fs import REAL_BACKUP_ROOT, WritableDestination
from .errors import DeviceDisconnected, DestinationError
from .execution import ExecutionEngine, ExecutionProgress, ExecutionResult
from .models import Inventory, InventoryStatus
from .paths import safe_join, validate_relative
from .real_backup import (
    MAX_COPY_BYTES,
    MAX_COPY_COUNT,
    RealBackupAuthorizationManager,
    plan_fingerprint,
)
from .source.adb import AdbSourceAdapter
from .store import InventoryStore, StoreError, default_database_path

MINIMUM_FREE_SPACE_MARGIN = 2 * 1024 * 1024 * 1024
DEFAULT_REPORT_FOLDER = Path(os.environ.get("TEMP", Path.home())) / "PlaylistSync" / "reports"


class RealCopyPreflightError(StoreError):
    """Preflight rejected the plan before any approval or authorization write."""


@dataclass(frozen=True)
class RealCopySummary:
    plan_id: str
    plan_version: int
    plan_fingerprint: str
    source_serial: str
    backup_root: str
    volume_identity: str
    free_bytes: int
    total_copy_bytes: int
    operations: tuple[dict, ...]
    held_count: int
    excluded_updates: tuple[str, ...]
    excluded_other_actions: dict[str, int]
    excluded_classifications: dict[str, int]


@dataclass
class RealCopyOutcome:
    verdict: str
    plan_id: str
    plan_version: int
    preflight: dict
    execution: dict | None
    verification: dict
    reasons: list[str]
    json_report: str | None = None
    csv_report: str | None = None


def _inventory_matches(left: Inventory, right: Inventory) -> bool:
    if left.status is not InventoryStatus.COMPLETE \
            or right.status is not InventoryStatus.COMPLETE:
        return False
    def entries(inventory: Inventory) -> list[tuple]:
        return sorted(
            (entry.rel_path, entry.is_dir, entry.size, entry.mtime, entry.sha256)
            for entry in inventory.entries)
    return entries(left) == entries(right)


def _hash_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


class RealCopyRunner:
    """Run only the plan's COPY_NEW proposals after explicit typed consent.

    Production defaults are fixed to the configured phone and G: roots.
    Constructor injection exists for synthetic tests only; the CLI exposes no
    root, serial, or volume override.
    """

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
        cancel_event_factory: Callable[[], threading.Event] = threading.Event,
        authorization_manager_factory: Callable[..., RealBackupAuthorizationManager]
        = RealBackupAuthorizationManager,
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
        self.cancel_event_factory = cancel_event_factory
        self.authorization_manager_factory = authorization_manager_factory
        self._active_cancel: threading.Event | None = None

    def preflight(self, plan_id: str) -> tuple[RealCopySummary, object, Inventory, Inventory]:
        plan = self.store.get_plan(plan_id)
        if plan["status"] == "REQUIRES_REVIEW" or bool(plan["circuit_breaker_tripped"]):
            raise RealCopyPreflightError("plan requires review; real-copy is blocked")
        if not bool(plan["adoption_mode"]):
            raise RealCopyPreflightError(
                "plan is not in adoption mode for this exact source/destination pair")

        source_meta = self.store.inventory_metadata(plan["source_inventory_id"])
        backup_meta = self.store.inventory_metadata(plan["backup_inventory_id"])
        if source_meta["root"] != self.source_root:
            raise RealCopyPreflightError("plan source root differs from the configured phone root")
        if Path(backup_meta["root"]).resolve(strict=False) != self.backup_root:
            raise RealCopyPreflightError("plan destination is not the fixed G:\\My Playlist root")
        source_row = self.store.connection.execute(
            "SELECT serial FROM source_inventory WHERE inventory_id = ?",
            (plan["source_inventory_id"],)).fetchone()
        backup_row = self.store.connection.execute(
            "SELECT volume_identity FROM backup_inventory WHERE inventory_id = ?",
            (plan["backup_inventory_id"],)).fetchone()
        if source_row is None or str(source_row["serial"]) != self.serial:
            raise RealCopyPreflightError("plan phone serial does not match the fixed device")
        expected_identity = str(backup_row["volume_identity"] or "") if backup_row else ""
        if not expected_identity:
            raise RealCopyPreflightError("plan has no recorded G: volume identity")

        source = self.source_factory(self.serial, self.source_root, self.adb_path)
        devices = source.discover()
        device = next((item for item in devices if item.identifier == self.serial), None)
        if device is None or not device.usable or not source.is_connected():
            state = device.state if device else "not detected"
            raise DeviceDisconnected(
                f"phone {self.serial!r} is not connected and authorized (state: {state})")
        capabilities = source.probe()
        if not capabilities.can_enumerate:
            raise RealCopyPreflightError("phone cannot provide a complete read-only inventory")
        if not capabilities.source_side_hash:
            raise RealCopyPreflightError(
                "device-side sha256sum is unavailable; verified 5C copying is blocked")
        fresh_source = source.enumerate()
        if fresh_source.status is not InventoryStatus.COMPLETE:
            raise RealCopyPreflightError(
                f"fresh phone inventory is {fresh_source.status.value}; "
                "no copy authorization was created")

        readonly = self.readonly_factory(self.backup_root)
        destination_status = readonly.validate()
        if not destination_status.ok:
            raise DestinationError("; ".join(destination_status.problems))
        if destination_status.volume_identity != expected_identity:
            raise DestinationError(
                f"read-only G: scan reports volume identity "
                f"{destination_status.volume_identity or 'unavailable'}, "
                f"expected {expected_identity}")
        measured_identity = self.volume_identity_provider(self.backup_root)
        if not measured_identity or measured_identity != expected_identity:
            raise DestinationError(
                f"G: volume identity mismatch (expected {expected_identity}, "
                f"found {measured_identity or 'unavailable'})")
        fresh_backup = readonly.enumerate()
        if fresh_backup.status is not InventoryStatus.COMPLETE:
            raise RealCopyPreflightError(
                f"fresh G: inventory is {fresh_backup.status.value}; "
                "no copy authorization was created")

        operations = plan["operations"]
        copies = [op for op in operations if op["action"] == Action.COPY_NEW.value]
        if not copies:
            raise RealCopyPreflightError(
                "plan contains no COPY_NEW proposals; nothing can be authorized")
        if len(copies) > MAX_COPY_COUNT:
            raise RealCopyPreflightError(
                f"plan has {len(copies)} COPY_NEW proposals; the limit is "
                f"{MAX_COPY_COUNT}")
        if any(op["size"] is None or int(op["size"]) < 0 for op in copies):
            raise RealCopyPreflightError(
                "a COPY_NEW proposal has an invalid byte size")
        total_bytes = sum(int(op["size"]) for op in copies)
        if total_bytes > MAX_COPY_BYTES:
            raise RealCopyPreflightError(
                f"COPY_NEW total is {total_bytes:,} bytes; the limit is "
                f"{MAX_COPY_BYTES:,} bytes")
        for op in copies:
            if not op["source_path"] or op["backup_path"]:
                raise RealCopyPreflightError(
                    f"invalid COPY_NEW proposal {op['id']}; it is not source-only")
            rel_path = validate_relative(str(op["source_path"]))
            target = safe_join(self.backup_root, rel_path)
            if target.exists():
                raise RealCopyPreflightError(
                    f"target already exists on G:; refusing overwrite: {rel_path}")

        saved_source = self.store.load_inventory(plan["source_inventory_id"])
        saved_backup = self.store.load_inventory(plan["backup_inventory_id"])
        if (self.store.latest_complete_inventory_id("source", source_meta["root"])
                != plan["source_inventory_id"]
                or self.store.latest_complete_inventory_id("backup", backup_meta["root"])
                != plan["backup_inventory_id"]
                or not _inventory_matches(saved_source, fresh_source)
                or not _inventory_matches(saved_backup, fresh_backup)):
            raise RealCopyPreflightError(
                "plan is stale: fresh complete inventory differs from its saved plan")

        held = [op for op in operations
                if op["classification"] == Classification.BACKUP_ONLY_AT_ADOPTION.value]
        updates = [op for op in operations
                   if op["action"] == Action.UPDATE_FILE.value]
        if any(op["approved"] for op in operations
               if op["action"] != Action.COPY_NEW.value):
            raise RealCopyPreflightError(
                "a non-COPY_NEW proposal is already approved; real-copy is blocked")
        if any(op["approved"] for op in held):
            raise RealCopyPreflightError(
                "a held backup-only item is approved; real-copy is blocked")
        for op in copies:
            if (op["classification"] == Classification.BACKUP_ONLY_AT_ADOPTION.value):
                raise RealCopyPreflightError(
                    f"invalid COPY_NEW proposal {op['id']}; it is not source-only")
            if op["approved"] or op["stale"]:
                raise RealCopyPreflightError(
                    f"COPY_NEW operation {op['id']} is already approved or stale")
            rel_path = validate_relative(str(op["source_path"]))
            target = safe_join(self.backup_root, rel_path)
            if target.exists():
                raise RealCopyPreflightError(
                    f"target already exists on G:; refusing overwrite: {rel_path}")
            if self.store.latest_journal_state(str(op["id"])) is not None:
                raise RealCopyPreflightError(
                    f"operation {op['id']} already has an execution journal")

        temp_folder = self.backup_root / ".playlistsync-tmp"
        if temp_folder.exists():
            raise RealCopyPreflightError(
                "leftover .playlistsync-tmp exists on G:; inspect recovery state first")
        free_bytes = int(self.disk_usage(self.backup_root).free)
        required_bytes = total_bytes + MINIMUM_FREE_SPACE_MARGIN
        if free_bytes < required_bytes:
            raise DestinationError(
                f"insufficient G: free space: need {required_bytes} bytes "
                f"({total_bytes} copy bytes + 2 GiB margin), have {free_bytes}")

        excluded_actions = {
            action.value: sum(
                op["action"] == action.value for op in operations)
            for action in Action if action is not Action.COPY_NEW
        }
        excluded_classifications = dict(Counter(
            str(op["classification"]) for op in operations
            if op["action"] != Action.COPY_NEW.value))
        summary = RealCopySummary(
            str(plan["id"]), int(plan["version"]), plan_fingerprint(plan),
            self.serial,
            str(self.backup_root), measured_identity, free_bytes, total_bytes,
            tuple(sorted(
                ({"operation_id": str(op["id"]),
                  "path": str(op["source_path"]),
                  "size": int(op["size"] or 0)} for op in copies),
                key=lambda item: item["path"])),
            len(held),
            tuple(sorted(
                str(op["source_path"]) for op in operations
                if op["action"] == Action.UPDATE_FILE.value)),
            excluded_actions, excluded_classifications,
        )
        return summary, source, fresh_source, fresh_backup

    def _show_summary(self, summary: RealCopySummary) -> None:
        print("REAL-COPY PREFLIGHT — no files changed yet", file=self.output)
        print(f"Plan: {summary.plan_id} v{summary.plan_version}", file=self.output)
        print(f"Phone serial: {summary.source_serial}", file=self.output)
        print(f"G: root: {summary.backup_root}", file=self.output)
        print(f"G: volume identity: {summary.volume_identity}", file=self.output)
        print(f"G: free space: {summary.free_bytes:,} bytes", file=self.output)
        print(f"Required free space: "
              f"{summary.total_copy_bytes + MINIMUM_FREE_SPACE_MARGIN:,} bytes "
              "(copy total + 2 GiB)", file=self.output)
        print(f"COPY_NEW files ({len(summary.operations)}):", file=self.output)
        for op in summary.operations:
            print(f"  {op['path']} — {op['size']:,} bytes — "
                  f"{op['operation_id']}", file=self.output)
        print(f"Excluded UPDATE_FILE: "
              f"{len(summary.excluded_updates)} "
              f"({', '.join(summary.excluded_updates) or 'none'})", file=self.output)
        print(f"Held backup-only items excluded: {summary.held_count}", file=self.output)
        print(f"Excluded action counts: "
              f"{json.dumps(summary.excluded_other_actions, sort_keys=True)}",
              file=self.output)
        print(f"Excluded classification counts: "
              f"{json.dumps(summary.excluded_classifications, sort_keys=True)}",
              file=self.output)
        print("Deletions in this run: 0", file=self.output)
        print(f"Authorization scope: {len(summary.operations)} COPY_NEW "
              f"operations; {summary.total_copy_bytes:,} total bytes",
              file=self.output)
        print("Authorization operation IDs:", file=self.output)
        for op in summary.operations:
            print(f"  {op['operation_id']}", file=self.output)

    def _assert_summary_plan_unchanged(self, summary: RealCopySummary) -> None:
        plan = self.store.get_plan(summary.plan_id)
        if (int(plan["version"]) != summary.plan_version
                or plan_fingerprint(plan) != summary.plan_fingerprint):
            raise RealCopyPreflightError(
                "plan changed after the summary; no authorization was created")

    def run(self, plan_id: str, *, dry_run: bool = False) -> RealCopyOutcome | None:
        summary, source, pre_source, pre_backup = self.preflight(plan_id)
        self._show_summary(summary)
        if dry_run:
            print("DRY RUN — stopped after read-only preflight; no approval or "
                  "authorization was written.", file=self.output)
            return None

        typed_plan = self.input_fn(
            f"Type the exact plan ID to authorize ({summary.plan_id}):")
        typed_phrase = self.input_fn("Type exactly 'APPLY TO REAL BACKUP':")
        if typed_plan != summary.plan_id:
            raise RealCopyPreflightError(
                "typed plan ID did not exactly match; nothing was approved or written")
        if typed_phrase != "APPLY TO REAL BACKUP":
            raise RealCopyPreflightError(
                "authorization phrase did not match exactly; nothing was approved or written")

        self._assert_summary_plan_unchanged(summary)
        operation_ids = [str(op["operation_id"]) for op in summary.operations]
        approval_id = self.store.record_approval(
            summary.plan_id, summary.plan_version, operation_ids,
            summary.source_serial, summary.volume_identity)
        manager = self.authorization_manager_factory(
            self.store, real_backup_root=self.backup_root)
        authorization = None
        try:
            authorization_answers = iter(
                (typed_plan, "APPLY TO REAL BACKUP"))
            authorization = manager.create(
                plan_id=summary.plan_id, plan_version=summary.plan_version,
                operation_ids=operation_ids, volume_identity=summary.volume_identity,
                expected_plan_fingerprint=summary.plan_fingerprint,
                input_fn=lambda _prompt: next(authorization_answers))
            writer = self.writer_factory(
                self.backup_root, allowed_roots=[self.backup_root],
                expected_volume_identity=summary.volume_identity,
                real_backup_authorization=authorization,
                authorization_signature_verifier=manager.verify_signature,
                authorization_write_gate=manager.writer_is_authorized)
            engine = self._engine(source, writer, manager)
            cancel = self.cancel_event_factory()
            self._active_cancel = cancel
            previous_handler = signal.getsignal(signal.SIGINT)
        except BaseException as exc:
            if authorization is not None:
                manager.expire(
                    authorization.id,
                    f"runner setup failed before execution: {type(exc).__name__}")
            raise
        try:
            def request_cancel(signal_number, frame) -> None:
                del signal_number, frame
                cancel.set()

            signal.signal(signal.SIGINT, request_cancel)
            print("Copying approved files (Ctrl+C requests a clean cancel):",
                  file=self.output)
            result = engine.execute(
                summary.plan_id, summary.plan_version, approval_id,
                cancel=cancel, progress=self._progress,
                report_folder=None,
                real_backup_authorization_id=authorization.id,
                stop_on_failure=True)
            print(file=self.output)
        except BaseException:
            current_authorization = manager.load(authorization.id)
            if current_authorization.status == "ISSUED":
                manager.expire(
                    authorization.id,
                    "runner exited before authorization was consumed")
            elif current_authorization.status == "USED":
                manager.finish(current_authorization, "RUNNER_EXCEPTION")
            raise
        finally:
            signal.signal(signal.SIGINT, previous_handler)

        post_destination = self.readonly_factory(self.backup_root)
        post_status = post_destination.validate()
        post_identity = self.volume_identity_provider(self.backup_root)
        post_backup = post_destination.enumerate()
        reasons, verification = self._verify_post_run(
            summary, pre_source, pre_backup, post_backup, result, manager,
            authorization.id, post_identity)
        if not post_status.ok:
            reasons.append("post-run G: validation failed: "
                           + "; ".join(post_status.problems))
        if post_status.volume_identity != summary.volume_identity:
            reasons.append(
                f"post-run read-only scan identity differs: expected "
                f"{summary.volume_identity}, found "
                f"{post_status.volume_identity or 'unavailable'}")
        if post_identity != summary.volume_identity:
            reasons.append(
                f"post-run volume identity changed: expected "
                f"{summary.volume_identity}, found {post_identity or 'unavailable'}")
        verdict = "PASS" if not reasons else "FAIL"
        outcome = RealCopyOutcome(
            verdict, summary.plan_id, summary.plan_version,
            {
                "source_serial": summary.source_serial,
                "backup_root": summary.backup_root,
                "volume_identity": summary.volume_identity,
                "free_bytes_before": summary.free_bytes,
                "copy_bytes": summary.total_copy_bytes,
                "copy_count": len(summary.operations),
                "operation_ids": [
                    str(item["operation_id"]) for item in summary.operations],
                "held_count": summary.held_count,
                "excluded_updates": list(summary.excluded_updates),
                "excluded_other_actions": summary.excluded_other_actions,
                "excluded_classifications": summary.excluded_classifications,
            },
            result.as_report(), verification, reasons)
        self._write_report(outcome)
        print(f"{verdict}: " + (
            "all requested copies verified; G: inventory changed only by "
            f"{len(summary.operations)} authorized new files."
            if verdict == "PASS" else "; ".join(reasons)), file=self.output)
        return outcome

    def _engine(self, source, writer, manager) -> ExecutionEngine:
        return self.engine_factory(
            self.store, source, writer,
            real_backup_authorization_manager=manager)

    def _progress(self, update: ExecutionProgress) -> None:
        print(f"\r{update.current_file}: {update.bytes_completed:,}/"
              f"{update.total_bytes:,} bytes", file=self.output, end="", flush=True)

    def _verify_post_run(
        self, summary: RealCopySummary, pre_source: Inventory,
        pre_backup: Inventory, post_backup: Inventory,
        execution: ExecutionResult, manager: RealBackupAuthorizationManager,
        authorization_id: str, post_volume_identity: str | None,
    ) -> tuple[list[str], dict]:
        del pre_source
        reasons: list[str] = []
        if post_backup.status is not InventoryStatus.COMPLETE:
            reasons.append(f"post-run G: inventory is {post_backup.status.value}")
        before = {entry.rel_path: entry for entry in pre_backup.entries}
        after = {entry.rel_path: entry for entry in post_backup.entries}
        expected = {str(item["path"]): item for item in summary.operations}
        expected_directories: set[str] = set()
        for path in expected:
            parts = path.split("/")
            expected_directories.update(
                "/".join(parts[:depth]) for depth in range(1, len(parts)))
        expected_new_directories = expected_directories - set(before)
        added = set(after) - set(before)
        added_files = {path for path in added if not after[path].is_dir}
        added_directories = {path for path in added if after[path].is_dir}
        removed = set(before) - set(after)
        changed = sorted(
            path for path in before.keys() & after.keys()
            if (before[path].is_dir, before[path].size, before[path].mtime)
            != (after[path].is_dir, after[path].size, after[path].mtime))
        expected_added_paths = set(expected) | expected_new_directories
        if added != expected_added_paths or added_files != set(expected):
            reasons.append(
                f"inventory additions differ: expected {len(expected)}, "
                f"observed {len(added_files)} files and "
                f"{len(added_directories)} directories")
        if added_directories != expected_new_directories:
            reasons.append("unexpected directory additions on G:")
        if removed:
            reasons.append(f"unexpected removals from G: ({len(removed)} paths)")
        if changed:
            reasons.append(f"unexpected modifications on G: ({len(changed)} paths)")

        operation_by_path = {
            str(op["path"]): str(op["operation_id"])
            for op in summary.operations}
        hashes = []
        for rel_path, operation_id in operation_by_path.items():
            target = safe_join(self.backup_root, rel_path)
            journal = self.store.connection.execute(
                """SELECT detail FROM operation_journal
                WHERE plan_id = ? AND operation_id = ? AND state = 'VERIFIED'
                ORDER BY rowid DESC LIMIT 1""",
                (summary.plan_id, operation_id)).fetchone()
            source_hash = None
            if journal:
                try:
                    source_hash = json.loads(journal["detail"]).get("sha256")
                except (TypeError, json.JSONDecodeError):
                    source_hash = None
            cursor = self.backup_root
            safe_target = not cursor.is_symlink()
            for component in Path(rel_path).parts:
                cursor = cursor / component
                safe_target = safe_target and not cursor.is_symlink()
            safe_target = safe_target and target.is_file()
            local_hash = _hash_file(target) if safe_target else None
            matches = bool(source_hash and local_hash == source_hash)
            if not matches:
                reasons.append(f"content hash verification failed: {rel_path}")
            hashes.append({
                "path": rel_path, "operation_id": operation_id,
                "device_sha256": source_hash, "local_sha256": local_hash,
                "matches": matches,
            })

        for name in sorted(INTERNAL_NAMES):
            if (self.backup_root / name).exists():
                reasons.append(f"internal folder remains on G: after run: {name}")
        auth = manager.load(authorization_id)
        events = manager.events(authorization_id)
        event_names = [item["event"] for item in events]
        if auth.status != "EXPIRED" or not {"CREATED", "USED", "EXPIRED"} <= set(event_names):
            reasons.append("authorization lifecycle did not reach CREATED/USED/EXPIRED")
        if execution.state not in {"FULLY_SUCCESSFUL"}:
            reasons.append(f"execution ended in state {execution.state}")
        reasons.extend(execution.failures)
        if any(op.action != Action.COPY_NEW.value for op in execution.operations):
            reasons.append("execution report contains a non-COPY_NEW action")
        return reasons, {
            "inventory_status": post_backup.status.value,
            "volume_identity": post_volume_identity,
            "expected_added_files": len(expected),
            "observed_added_files": len(added_files),
            "expected_added_directories": len(expected_new_directories),
            "observed_added_directories": len(added_directories),
            "observed_added_paths": len(added),
            "removed_paths": len(removed),
            "changed_existing_paths": len(changed),
            "hashes": hashes,
            "internal_folders_absent": not any(
                (self.backup_root / name).exists() for name in INTERNAL_NAMES),
            "authorization_status": auth.status,
            "authorization_events": events,
            "execution_state": execution.state,
        }

    def _write_report(self, outcome: RealCopyOutcome) -> None:
        from .cli import _validate_report_path
        protected = [Path(self.source_root), self.backup_root]
        json_path = self.report_folder / f"real-copy-{outcome.plan_id}.json"
        csv_path = self.report_folder / f"real-copy-{outcome.plan_id}.csv"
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
                "bytes_written", "error", "device_sha256", "local_sha256",
                "hash_matches",
            ])
            writer.writeheader()
            operations = (outcome.execution or {}).get("operations", [])
            hashes = {
                item["operation_id"]: item
                for item in outcome.verification.get("hashes", [])}
            for operation in operations:
                proof = hashes.get(operation["operation_id"], {})
                writer.writerow({
                    **operation,
                    "device_sha256": proof.get("device_sha256", ""),
                    "local_sha256": proof.get("local_sha256", ""),
                    "hash_matches": proof.get("matches", ""),
                })
        outcome.json_report = str(json_path)
        outcome.csv_report = str(csv_path)


def cli_real_copy(plan_id: str, *, dry_run: bool = False) -> int:
    source_root = "/storage/F002-EAF4/My Playlist"
    serial = "48da8768"
    backup_root = REAL_BACKUP_ROOT
    report_folder = DEFAULT_REPORT_FOLDER
    from .cli import _validate_report_path, _validate_database_path
    _validate_database_path(default_database_path(), [Path(source_root), backup_root])
    for extension in ("json", "csv"):
        _validate_report_path(
            report_folder / f"real-copy-{plan_id}.{extension}",
            [Path(source_root), backup_root])
    with InventoryStore(default_database_path()) as store:
        runner = RealCopyRunner(
            store, source_root=source_root, serial=serial,
            backup_root=backup_root, report_folder=report_folder)
        runner.run(plan_id, dry_run=dry_run)
    return 0
