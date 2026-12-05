"""Single-process runner for individually selected real-backup changes."""
from __future__ import annotations

import csv
import hashlib
import json
import shutil
import signal
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, TextIO

from . import __version__
from .compare import Action, Classification
from .dest.readonly_fs import INTERNAL_NAMES, ReadOnlyDestination, volume_identity
from .dest.writable_fs import REAL_BACKUP_ROOT, WritableDestination
from .errors import (
    DeviceDisconnected, DestinationError, UnsupportedCapability, UnsafePath,
)
from .execution import ExecutionEngine, ExecutionProgress, ExecutionResult
from .models import Inventory, InventoryStatus
from .paths import safe_join, validate_relative
from .real_backup import (
    AUTHORIZATION_PHRASE,
    MAX_REAL_CHANGE_BYTES,
    MAX_REAL_CHANGE_COUNT,
    RealBackupAuthorizationManager,
    RealChangeAuthorizationManager,
    plan_fingerprint,
)
from .real_copy import (
    DEFAULT_REPORT_FOLDER,
    MINIMUM_FREE_SPACE_MARGIN,
    _inventory_matches,
)
from .source.adb import AdbSourceAdapter
from .store import InventoryStore, StoreError, default_database_path


class RealChangePreflightError(StoreError):
    """Preflight rejected a real-change plan before approval or authorization."""


@dataclass(frozen=True)
class RealChangeSummary:
    plan_id: str
    plan_version: int
    plan_fingerprint: str
    source_serial: str
    backup_root: str
    volume_identity: str
    free_bytes: int
    candidates: tuple[dict, ...]
    excluded_actions: dict[str, int]
    excluded_classifications: dict[str, int]
    quarantine_snapshot: tuple[tuple[str, bool, int | None, int], ...]


@dataclass
class RealChangeOutcome:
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


class RealChangeRunner:
    """Run only numbered UPDATE_FILE and QUARANTINE_DELETE selections.

    Production defaults are fixed to the configured ADB phone and G: backup.
    Constructor injection is used by synthetic tests; the CLI has no root,
    serial, identity, or action-widening options.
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
        authorization_manager_factory: Callable[..., RealBackupAuthorizationManager]
        = RealChangeAuthorizationManager,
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
        self._active_cancel: threading.Event | None = None

    def preflight(
        self, plan_id: str,
    ) -> tuple[RealChangeSummary, object, Inventory, Inventory]:
        plan = self.store.get_plan(plan_id)
        if plan["status"] == "REQUIRES_REVIEW" or bool(plan["circuit_breaker_tripped"]):
            raise RealChangePreflightError(
                "plan requires review; real-change is blocked")

        source_meta = self.store.inventory_metadata(plan["source_inventory_id"])
        backup_meta = self.store.inventory_metadata(plan["backup_inventory_id"])
        if source_meta["root"] != self.source_root:
            raise RealChangePreflightError(
                "plan source root differs from the configured phone root")
        if Path(backup_meta["root"]).resolve(strict=False) != self.backup_root:
            raise RealChangePreflightError(
                "plan destination is not the fixed G:\\My Playlist root")
        source_row = self.store.connection.execute(
            "SELECT serial FROM source_inventory WHERE inventory_id = ?",
            (plan["source_inventory_id"],)).fetchone()
        backup_row = self.store.connection.execute(
            "SELECT volume_identity FROM backup_inventory WHERE inventory_id = ?",
            (plan["backup_inventory_id"],)).fetchone()
        if source_row is None or str(source_row["serial"]) != self.serial:
            raise RealChangePreflightError(
                "plan phone serial does not match the fixed device")
        expected_identity = str(backup_row["volume_identity"] or "") if backup_row else ""
        if not expected_identity:
            raise RealChangePreflightError(
                "plan has no recorded G: volume identity")

        source = self.source_factory(self.serial, self.source_root, self.adb_path)
        devices = source.discover()
        device = next((item for item in devices if item.identifier == self.serial), None)
        if device is None or not device.usable or not source.is_connected():
            state = device.state if device else "not detected"
            raise DeviceDisconnected(
                f"phone {self.serial!r} is not connected and authorized "
                f"(state: {state})")
        capabilities = source.probe()
        if not capabilities.can_enumerate:
            raise RealChangePreflightError(
                "phone cannot provide a complete read-only inventory")
        fresh_source = source.enumerate()
        if (fresh_source.status is not InventoryStatus.COMPLETE
                or fresh_source.errors):
            raise RealChangePreflightError(
                f"fresh phone inventory is {fresh_source.status.value}: "
                + "; ".join(fresh_source.errors[:5]))

        readonly = self.readonly_factory(
            self.backup_root,
            forbidden_roots=[Path(self.source_root), self.store.path.parent],
            expected_volume_identity=expected_identity)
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
        if (fresh_backup.status is not InventoryStatus.COMPLETE
                or fresh_backup.errors):
            raise RealChangePreflightError(
                f"fresh G: inventory is {fresh_backup.status.value}: "
                + "; ".join(fresh_backup.errors[:5]))

        saved_source = self.store.load_inventory(plan["source_inventory_id"])
        saved_backup = self.store.load_inventory(plan["backup_inventory_id"])
        if (self.store.latest_complete_inventory_id("source", source_meta["root"])
                != plan["source_inventory_id"]
                or self.store.latest_complete_inventory_id("backup", backup_meta["root"])
                != plan["backup_inventory_id"]
                or not _inventory_matches(saved_source, fresh_source)
                or not _inventory_matches(saved_backup, fresh_backup)):
            raise RealChangePreflightError(
                "plan is stale: fresh complete inventory differs from its saved plan")

        operations = plan["operations"]
        candidates = [
            operation for operation in operations
            if operation["action"] in {
                Action.UPDATE_FILE.value, Action.QUARANTINE_DELETE.value}
        ]
        if len(candidates) > MAX_REAL_CHANGE_COUNT:
            raise RealChangePreflightError(
                f"plan has {len(candidates)} real-change candidates; the limit is "
                f"{MAX_REAL_CHANGE_COUNT}")
        if any(operation["approved"] or operation["stale"]
               for operation in candidates):
            raise RealChangePreflightError(
                "real-change candidates must be unapproved and fresh")
        if any(operation["classification"]
               == Classification.BACKUP_ONLY_AT_ADOPTION.value
               for operation in candidates):
            raise RealChangePreflightError(
                "held backup-only items cannot be selected by real-change")
        if any(self.store.latest_journal_state(str(operation["id"])) is not None
               for operation in candidates):
            raise RealChangePreflightError(
                "a candidate already has an execution journal; build a fresh plan")

        if any(operation["action"] == Action.UPDATE_FILE.value
               for operation in candidates) and not capabilities.source_side_hash:
            raise RealChangePreflightError(
                "device-side sha256sum is unavailable; verified updates are blocked")

        numbered: list[dict] = []
        sorted_candidates = sorted(
            candidates,
            key=lambda item: (
                0 if item["action"] == Action.UPDATE_FILE.value else 1,
                str(item["source_path"] or item["backup_path"] or "")))
        for number, operation in enumerate(sorted_candidates, start=1):
            action = str(operation["action"])
            if action == Action.UPDATE_FILE.value:
                if (not operation["source_path"] or not operation["backup_path"]
                        or operation["source_path"] != operation["backup_path"]):
                    raise RealChangePreflightError(
                        f"UPDATE_FILE {operation['id']} has invalid source/destination paths")
                rel_path = validate_relative(str(operation["source_path"]))
                source_entry = source.stat(rel_path)
                target = self._music_target(rel_path)
                if not target.is_file():
                    raise RealChangePreflightError(
                        f"UPDATE_FILE destination is missing: {rel_path}")
                old_size = target.stat().st_size
                raw_new_size = (operation["source_size"]
                                if operation["source_size"] is not None
                                else operation["size"])
                if raw_new_size is None or int(raw_new_size) < 0:
                    raise RealChangePreflightError(
                        f"UPDATE_FILE has an invalid source size: {rel_path}")
                new_size = int(raw_new_size)
                if (source_entry.size != new_size
                        or (operation["source_mtime"] is not None
                            and source_entry.mtime != operation["source_mtime"])
                        or (operation["backup_size"] is not None
                            and old_size != int(operation["backup_size"]))
                        or (operation["backup_mtime"] is not None
                            and int(target.stat().st_mtime)
                            != int(operation["backup_mtime"]))):
                    raise RealChangePreflightError(
                        f"UPDATE_FILE metadata differs from the saved plan: {rel_path}")
                try:
                    new_hash = source.source_hash(rel_path)
                except UnsupportedCapability as exc:
                    raise RealChangePreflightError(
                        "device-side sha256sum became unavailable") from exc
                if operation["source_sha256"] and new_hash != operation["source_sha256"]:
                    raise RealChangePreflightError(
                        f"phone hash differs from the saved plan: {rel_path}")
                old_hash = _hash_path(target)
                if operation["backup_sha256"] and old_hash != operation["backup_sha256"]:
                    raise RealChangePreflightError(
                        f"backup hash differs from the saved plan: {rel_path}")
                previous = self.backup_root / ".playlistsync-quarantine" / \
                    "previous" / str(operation["id"])
                previous_target = previous.joinpath(*rel_path.split("/"))
                if previous_target.exists():
                    raise RealChangePreflightError(
                        f"previous-version quarantine target already exists: {rel_path}")
                numbered.append({
                    "number": number, "operation_id": str(operation["id"]),
                    "action": action, "path": rel_path,
                    "old_size": old_size, "new_size": new_size,
                    "old_sha256": old_hash, "new_sha256": new_hash,
                })
            else:
                if operation["source_path"] or not operation["backup_path"]:
                    raise RealChangePreflightError(
                        f"QUARANTINE_DELETE {operation['id']} has invalid paths")
                rel_path = validate_relative(str(operation["backup_path"]))
                target = self._music_target(rel_path)
                if not target.is_file():
                    raise RealChangePreflightError(
                        f"quarantine candidate is missing from G: {rel_path}")
                size = target.stat().st_size
                if ((operation["backup_size"] is not None
                     and size != int(operation["backup_size"]))
                        or (operation["backup_mtime"] is not None
                            and int(target.stat().st_mtime)
                            != int(operation["backup_mtime"]))):
                    raise RealChangePreflightError(
                        f"quarantine candidate size differs from the plan: {rel_path}")
                numbered.append({
                    "number": number, "operation_id": str(operation["id"]),
                    "action": action, "path": rel_path,
                    "size": size,
                })

        temp_folder = self.backup_root / ".playlistsync-tmp"
        if temp_folder.exists():
            raise RealChangePreflightError(
                "leftover .playlistsync-tmp exists on G:; inspect recovery first")
        free_bytes = int(self.disk_usage(self.backup_root).free)
        quarantine_snapshot = self._quarantine_snapshot()
        excluded_actions = {
            action.value: sum(op["action"] == action.value for op in operations)
            for action in Action
            if action not in {Action.UPDATE_FILE, Action.QUARANTINE_DELETE}
        }
        excluded_classifications: dict[str, int] = {}
        for operation in operations:
            if operation["action"] not in {
                Action.UPDATE_FILE.value, Action.QUARANTINE_DELETE.value}:
                name = str(operation["classification"])
                excluded_classifications[name] = (
                    excluded_classifications.get(name, 0) + 1)
        summary = RealChangeSummary(
            str(plan["id"]), int(plan["version"]), plan_fingerprint(plan),
            self.serial, str(self.backup_root), measured_identity, free_bytes,
            tuple(numbered), excluded_actions, excluded_classifications,
            quarantine_snapshot)
        return summary, source, fresh_source, fresh_backup

    def _music_target(self, rel_path: str) -> Path:
        rel_path = validate_relative(rel_path)
        if any(part.casefold() in {name.casefold() for name in INTERNAL_NAMES}
               for part in rel_path.split("/")):
            raise UnsafePath("PlaylistSync internal folders cannot be music paths")
        target = safe_join(self.backup_root, rel_path)
        current = self.backup_root
        for component in Path(rel_path).parts:
            current = current / component
            if current.is_symlink():
                raise UnsafePath(f"symlink component is not a music path: {current}")
        return target

    def _quarantine_snapshot(
        self,
    ) -> tuple[tuple[str, bool, int | None, int], ...]:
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
                path.relative_to(self.backup_root).as_posix(),
                path.is_dir(), info.st_size if path.is_file() else None,
                int(info.st_mtime)))
        return tuple(sorted(snapshot))

    def _show_summary(self, summary: RealChangeSummary) -> None:
        print("REAL-CHANGE PREFLIGHT — no files changed yet", file=self.output)
        print(f"Plan: {summary.plan_id} v{summary.plan_version}", file=self.output)
        print(f"Phone serial: {summary.source_serial}", file=self.output)
        print(f"G: root: {summary.backup_root}", file=self.output)
        print(f"G: volume identity: {summary.volume_identity}", file=self.output)
        print(f"G: free space: {summary.free_bytes:,} bytes", file=self.output)
        print("Selectable UPDATE_FILE and QUARANTINE_DELETE proposals "
              "(numbered; no selection is the default):", file=self.output)
        for item in summary.candidates:
            print(f"  {item['number']}. {item['action']} — {item['path']} — "
                  f"{item.get('size', item.get('new_size', 0)):,} bytes — "
                  f"{item['operation_id']}", file=self.output)
            if item["action"] == Action.UPDATE_FILE.value:
                print(f"     old: {item['old_size']:,} bytes "
                      f"SHA-256 {item['old_sha256']}", file=self.output)
                print(f"     new: {item['new_size']:,} bytes "
                      f"SHA-256 {item['new_sha256']}", file=self.output)
        print(f"Excluded action counts: "
              f"{json.dumps(summary.excluded_actions, sort_keys=True)}",
              file=self.output)
        print(f"Excluded classification counts: "
              f"{json.dumps(summary.excluded_classifications, sort_keys=True)}",
              file=self.output)
        print("No COPY_NEW, RENAME, MOVE, held, or unlisted operation can be "
              "selected.", file=self.output)

    def _select(self, summary: RealChangeSummary) -> list[dict]:
        raw = self.input_fn(
            "Enter item numbers to include, comma-separated (blank selects none): ")
        if not raw.strip():
            return []
        numbers = [part.strip() for part in raw.split(",")]
        if (any(not part.isdecimal() for part in numbers)
                or len(numbers) != len(set(numbers))):
            raise RealChangePreflightError(
                "selection must contain unique listed item numbers only")
        by_number = {int(item["number"]): item for item in summary.candidates}
        selected: list[dict] = []
        for part in numbers:
            number = int(part)
            if number not in by_number:
                raise RealChangePreflightError(
                    f"selection number {number} is not in the displayed list")
            selected.append(by_number[number])
        selected.sort(key=lambda item: int(item["number"]))
        if len(selected) > MAX_REAL_CHANGE_COUNT:
            raise RealChangePreflightError(
                f"selection exceeds the {MAX_REAL_CHANGE_COUNT}-item limit")
        return selected

    def _assert_summary_unchanged(self, summary: RealChangeSummary) -> None:
        plan = self.store.get_plan(summary.plan_id)
        if (int(plan["version"]) != summary.plan_version
                or plan_fingerprint(plan) != summary.plan_fingerprint):
            raise RealChangePreflightError(
                "plan changed after the summary; no authorization was created")

    def run(self, plan_id: str, *, dry_run: bool = False) -> RealChangeOutcome | None:
        summary, source, pre_source, pre_backup = self.preflight(plan_id)
        self._show_summary(summary)
        if dry_run:
            print("DRY RUN — stopped after read-only preflight; no item was "
                  "selected or authorized.", file=self.output)
            return None

        selected = self._select(summary)
        if not selected:
            print("No items selected; nothing was approved or written.",
                  file=self.output)
            return None
        selected_ids = [str(item["operation_id"]) for item in selected]
        selected_bytes = sum(
            int(item.get("new_size", item.get("size", 0))) for item in selected)
        deletion_count = sum(
            item["action"] == Action.QUARANTINE_DELETE.value for item in selected)
        update_bytes = sum(
            int(item["new_size"]) for item in selected
            if item["action"] == Action.UPDATE_FILE.value)
        required_bytes = (
            update_bytes + MINIMUM_FREE_SPACE_MARGIN
            if update_bytes else 0)
        if summary.free_bytes < required_bytes:
            raise DestinationError(
                f"insufficient G: free space: need {required_bytes:,} bytes "
                f"({update_bytes:,} update bytes"
                f"{' + 2 GiB margin' if update_bytes else ''}), "
                f"have {summary.free_bytes:,}")
        if selected_bytes > MAX_REAL_CHANGE_BYTES:
            raise RealChangePreflightError(
                f"selected change total exceeds {MAX_REAL_CHANGE_BYTES:,} bytes")

        print(f"Selected authorization scope: {len(selected)} operation(s), "
              f"{selected_bytes:,} bytes", file=self.output)
        print(f"Required G: free space for selected updates: "
              f"{required_bytes:,} bytes", file=self.output)
        print("Selected operation IDs:", file=self.output)
        for item in selected:
            print(f"  {item['operation_id']} — {item['action']} — {item['path']}",
                  file=self.output)

        typed_plan = self.input_fn(
            f"Type the exact plan ID to authorize ({summary.plan_id}):")
        typed_phrase = self.input_fn(
            f"Type exactly {AUTHORIZATION_PHRASE!r}:")
        if typed_plan != summary.plan_id:
            raise RealChangePreflightError(
                "typed plan ID did not exactly match; nothing was approved or written")
        if typed_phrase != AUTHORIZATION_PHRASE:
            raise RealChangePreflightError(
                "authorization phrase did not match exactly; nothing was approved or written")
        if deletion_count:
            quarantine_phrase = f"QUARANTINE {deletion_count} FILES"
            typed_quarantine = self.input_fn(
                f"Type exactly {quarantine_phrase!r} to confirm quarantining "
                f"{deletion_count} selected file(s):")
            if typed_quarantine != quarantine_phrase:
                raise RealChangePreflightError(
                    "quarantine confirmation did not match exactly; "
                    "nothing was approved or written")

        self._assert_summary_unchanged(summary)
        approval_id = self.store.record_approval(
            summary.plan_id, summary.plan_version, selected_ids,
            summary.source_serial, summary.volume_identity)
        manager = self.authorization_manager_factory(
            self.store, real_backup_root=self.backup_root)
        authorization = None
        try:
            authorization_answers = iter((typed_plan, typed_phrase))
            authorization = manager.create(
                plan_id=summary.plan_id, plan_version=summary.plan_version,
                operation_ids=selected_ids,
                volume_identity=summary.volume_identity,
                expected_plan_fingerprint=summary.plan_fingerprint,
                input_fn=lambda _: next(authorization_answers))
            writer = self.writer_factory(
                self.backup_root, allowed_roots=[self.backup_root],
                expected_volume_identity=summary.volume_identity,
                real_backup_authorization=authorization,
                authorization_signature_verifier=manager.verify_signature,
                authorization_write_gate=manager.writer_is_authorized)
            engine = self.engine_factory(
                self.store, source, writer,
                real_backup_authorization_manager=manager)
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
            print("Applying selected changes (Ctrl+C requests a clean cancel):",
                  file=self.output)
            result = engine.execute(
                summary.plan_id, summary.plan_version, approval_id,
                cancel=cancel, progress=self._progress, report_folder=None,
                real_backup_authorization_id=authorization.id,
                stop_on_failure=True)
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

        post_status = self.readonly_factory(
            self.backup_root,
            forbidden_roots=[Path(self.source_root), self.store.path.parent],
            expected_volume_identity=summary.volume_identity).validate()
        post_identity = self.volume_identity_provider(self.backup_root)
        post_backup = self.readonly_factory(
            self.backup_root,
            forbidden_roots=[Path(self.source_root), self.store.path.parent],
            expected_volume_identity=summary.volume_identity).enumerate()
        reasons, verification = self._verify_post_run(
            summary, pre_source, pre_backup, post_backup, selected, result,
            manager, authorization.id, post_identity)
        if not post_status.ok:
            reasons.append("post-run G: validation failed: "
                           + "; ".join(post_status.problems))
        if (post_status.volume_identity != summary.volume_identity
                or post_identity != summary.volume_identity):
            reasons.append("post-run G: volume identity changed or is unavailable")
        verdict = "PASS" if not reasons else "FAIL"
        outcome = RealChangeOutcome(
            verdict, summary.plan_id, summary.plan_version,
            {
                "source_serial": summary.source_serial,
                "backup_root": summary.backup_root,
                "volume_identity": summary.volume_identity,
                "free_bytes_before": summary.free_bytes,
                "selected_count": len(selected),
                "selected_bytes": selected_bytes,
                "selected_operation_ids": selected_ids,
                "selected_actions": [item["action"] for item in selected],
                "excluded_actions": summary.excluded_actions,
                "excluded_classifications": summary.excluded_classifications,
            },
            result.as_report(), verification, reasons)
        self._write_report(outcome)
        print(f"{verdict}: " + (
            "selected changes verified; unselected files were unchanged."
            if verdict == "PASS" else "; ".join(reasons)), file=self.output)
        return outcome

    def _progress(self, update: ExecutionProgress) -> None:
        print(f"\r{update.current_file}: {update.bytes_completed:,}/"
              f"{update.total_bytes:,} bytes", file=self.output, end="", flush=True)

    def _verify_post_run(
        self, summary: RealChangeSummary, pre_source: Inventory,
        pre_backup: Inventory, post_backup: Inventory, selected: list[dict],
        execution: ExecutionResult, manager: RealBackupAuthorizationManager,
        authorization_id: str, post_volume_identity: str | None,
    ) -> tuple[list[str], dict]:
        del pre_source
        reasons: list[str] = []
        if (post_backup.status is not InventoryStatus.COMPLETE
                or post_backup.errors):
            reasons.append(
                f"post-run G: inventory is {post_backup.status.value}: "
                + "; ".join(post_backup.errors[:5]))

        before = {entry.rel_path: entry for entry in pre_backup.entries}
        after = {entry.rel_path: entry for entry in post_backup.entries}
        selected_updates = {
            str(item["path"]): item for item in selected
            if item["action"] == Action.UPDATE_FILE.value}
        selected_deletes = {
            str(item["path"]): item for item in selected
            if item["action"] == Action.QUARANTINE_DELETE.value}
        before_files = {path for path, entry in before.items() if not entry.is_dir}
        after_files = {path for path, entry in after.items() if not entry.is_dir}
        added_files = after_files - before_files
        removed_files = before_files - after_files
        changed_files = {
            path for path in before_files & after_files
            if (before[path].size, before[path].mtime)
            != (after[path].size, after[path].mtime)
        }
        if added_files:
            reasons.append(f"unexpected files added to G: {sorted(added_files)}")
        if removed_files != set(selected_deletes):
            reasons.append(
                f"removed files differ from selected quarantine operations: "
                f"{sorted(removed_files)}")
        if changed_files - set(selected_updates):
            reasons.append(
                f"unselected files changed on G: "
                f"{sorted(changed_files - set(selected_updates))}")

        before_dirs = {path for path, entry in before.items() if entry.is_dir}
        after_dirs = {path for path, entry in after.items() if entry.is_dir}
        if before_dirs != after_dirs:
            reasons.append("G: directory paths changed during real-change")
        allowed_dir_mtime_changes: set[str] = set()
        for path in (*selected_updates, *selected_deletes):
            parts = path.split("/")[:-1]
            allowed_dir_mtime_changes.update(
                "/".join(parts[:depth]) for depth in range(1, len(parts) + 1))
        changed_dirs = {
            path for path in before_dirs & after_dirs
            if before[path].mtime != after[path].mtime
        }
        if changed_dirs - allowed_dir_mtime_changes:
            reasons.append(
                f"unrelated directory metadata changed on G: "
                f"{sorted(changed_dirs - allowed_dir_mtime_changes)}")

        hashes: list[dict] = []
        expected_quarantine: dict[str, str] = {}
        for path, item in selected_updates.items():
            target = self._music_target(path)
            local_hash = _hash_path(target) if target.is_file() else None
            matches = local_hash == item["new_sha256"]
            if not matches:
                reasons.append(f"updated file hash differs from phone: {path}")
            hashes.append({
                "path": path, "operation_id": item["operation_id"],
                "device_sha256": item["new_sha256"],
                "local_sha256": local_hash, "matches": matches,
            })
            verified = self._latest_journal_detail(
                str(item["operation_id"]), "VERIFIED")
            previous_rel = verified.get("previous_rel")
            old_hash = verified.get("old_sha256")
            if (not isinstance(previous_rel, str) or old_hash != item["old_sha256"]):
                reasons.append(f"old update version was not journalled: {path}")
                continue
            quarantine_path = safe_join(self.backup_root, previous_rel)
            previous_hash = _hash_path(quarantine_path) if quarantine_path.is_file() else None
            old_matches = previous_hash == item["old_sha256"]
            if not old_matches:
                reasons.append(f"retained old version hash differs: {path}")
            expected_quarantine[previous_rel] = item["old_sha256"]
            hashes.append({
                "path": path, "operation_id": item["operation_id"],
                "retained_old_sha256": previous_hash,
                "expected_old_sha256": item["old_sha256"],
                "matches": old_matches,
            })

        for path, item in selected_deletes.items():
            detail = self._latest_journal_detail(
                str(item["operation_id"]), "COMMITTED")
            quarantine_rel = detail.get("quarantine_rel")
            digest = detail.get("sha256")
            if not isinstance(quarantine_rel, str) or not isinstance(digest, str):
                reasons.append(f"quarantine journal is incomplete: {path}")
                continue
            quarantine_path = safe_join(self.backup_root, quarantine_rel)
            local_hash = _hash_path(quarantine_path) if quarantine_path.is_file() else None
            matches = local_hash == digest
            if not matches:
                reasons.append(f"quarantined file hash verification failed: {path}")
            expected_quarantine[quarantine_rel] = digest
            hashes.append({
                "path": path, "operation_id": item["operation_id"],
                "quarantine_sha256": local_hash,
                "journal_sha256": digest, "matches": matches,
            })

        if (self.backup_root / ".playlistsync-tmp").exists():
            reasons.append("leftover .playlistsync-tmp exists after execution")
        quarantine_files = {
            path.relative_to(self.backup_root).as_posix()
            for path in (self.backup_root / ".playlistsync-quarantine").rglob("*")
            if path.is_file()
        } if (self.backup_root / ".playlistsync-quarantine").exists() else set()
        expected_quarantine_files = set(expected_quarantine)
        before_quarantine = {
            path: (is_dir, size, mtime)
            for path, is_dir, size, mtime in summary.quarantine_snapshot
        }
        after_quarantine = self._quarantine_snapshot()
        after_quarantine_map = {
            path: (is_dir, size, mtime) for path, is_dir, size, mtime in after_quarantine
        }
        added_quarantine_files = {
            path for path in quarantine_files if path not in before_quarantine}
        expected_new_quarantine = expected_quarantine_files - set(before_quarantine)
        if added_quarantine_files != expected_new_quarantine:
            reasons.append(
                "quarantine additions differ from the selected operations")
        if set(before_quarantine) - set(after_quarantine_map):
            reasons.append("an existing quarantined path disappeared")
        changed_existing_quarantine = {
            path for path, details in before_quarantine.items()
            if path in after_quarantine_map
            and not details[0]
            and after_quarantine_map[path] != details
        }
        if changed_existing_quarantine:
            reasons.append("an existing quarantined file changed")
        expected_quarantine_dirs = {
            "/".join(path.split("/")[:depth])
            for path in expected_new_quarantine
            for depth in range(1, len(path.split("/")))
            if "/".join(path.split("/")[:depth]).startswith(
                ".playlistsync-quarantine/")
        }
        added_quarantine_dirs = {
            path for path, (is_dir, _, _) in after_quarantine_map.items()
            if is_dir and path not in before_quarantine
        }
        if not added_quarantine_dirs.issubset(expected_quarantine_dirs):
            reasons.append("unexpected directories were added to quarantine")
        execution_ops = {item.operation_id: item for item in execution.operations}
        if set(execution_ops) != {str(item["operation_id"]) for item in selected}:
            reasons.append("execution report operation set differs from selected IDs")
        if any(item.action not in {
                Action.UPDATE_FILE.value, Action.QUARANTINE_DELETE.value}
               for item in execution.operations):
            reasons.append("execution report contains an excluded action")
        if execution.state != "FULLY_SUCCESSFUL":
            reasons.append(f"execution ended in state {execution.state}")
        reasons.extend(execution.failures)

        authorization = manager.load(authorization_id)
        events = manager.events(authorization_id)
        if (authorization.status != "EXPIRED"
                or not {"CREATED", "USED", "EXPIRED"}
                <= {str(item["event"]) for item in events}):
            reasons.append("authorization lifecycle did not reach CREATED/USED/EXPIRED")

        return reasons, {
            "inventory_status": post_backup.status.value,
            "volume_identity": post_volume_identity,
            "added_files": sorted(added_files),
            "removed_files": sorted(removed_files),
            "changed_files": sorted(changed_files),
            "updated_hashes": hashes,
            "quarantine_files": sorted(expected_quarantine_files),
            "quarantine_additions": sorted(added_quarantine_files),
            "temporary_folder_absent": not (
                self.backup_root / ".playlistsync-tmp").exists(),
            "authorization_status": authorization.status,
            "authorization_events": events,
            "execution_state": execution.state,
        }

    def _latest_journal_detail(self, operation_id: str, state: str) -> dict:
        row = self.store.connection.execute(
            """SELECT detail FROM operation_journal
            WHERE operation_id = ? AND state = ?
            ORDER BY rowid DESC LIMIT 1""", (operation_id, state)).fetchone()
        if row is None:
            return {}
        try:
            result = json.loads(row["detail"])
        except (TypeError, json.JSONDecodeError):
            return {}
        return result if isinstance(result, dict) else {}

    def _write_report(self, outcome: RealChangeOutcome) -> None:
        from .cli import _validate_report_path
        protected = [Path(self.source_root), self.backup_root]
        json_path = self.report_folder / f"real-change-{outcome.plan_id}.json"
        csv_path = self.report_folder / f"real-change-{outcome.plan_id}.csv"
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


def cli_real_change(plan_id: str, *, dry_run: bool = False) -> int:
    source_root = "/storage/F002-EAF4/My Playlist"
    serial = "48da8768"
    backup_root = REAL_BACKUP_ROOT
    from .cli import _validate_database_path, _validate_report_path
    _validate_database_path(
        default_database_path(), [Path(source_root), backup_root])
    for extension in ("json", "csv"):
        _validate_report_path(
            DEFAULT_REPORT_FOLDER / f"real-change-{plan_id}.{extension}",
            [Path(source_root), backup_root])
    with InventoryStore(default_database_path()) as store:
        runner = RealChangeRunner(
            store, source_root=source_root, serial=serial,
            backup_root=backup_root)
        runner.run(plan_id, dry_run=dry_run)
    return 0
