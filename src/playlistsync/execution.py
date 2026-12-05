"""Approval-bound, journalled execution for explicit allowlisted destinations.

The module contains no CLI or GUI entry point. Production UI/CLI workflows do
not construct this engine; the desktop exposes it only for a synthetic demo.
"""
from __future__ import annotations

import csv
import hashlib
import json
import os
import shutil
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from threading import Event
from typing import Callable

from . import __version__
from .compare import Action
from .diagnostics import _validate_json_out
from .errors import (DestinationError, DeviceDisconnected,
                     PlaylistSyncError, UnsafePath,
                     UnsupportedCapability)
from .models import FileEntry, VerificationStatus
from .paths import validate_relative
from .source.base import CHUNK_SIZE, SourceAdapter
from .store import InventoryStore, StoreError
from .dest.writable_fs import WritableDestination
from .dest.readonly_fs import ReadOnlyDestination
from .real_backup import (RealBackupAuthorization,
                          RealBackupAuthorizationManager)

EXECUTABLE_ACTIONS = {
    Action.COPY_NEW.value,
    Action.UPDATE_FILE.value,
    Action.RENAME_FILE.value,
    Action.MOVE_FILE.value,
    Action.QUARANTINE_DELETE.value,
}


@dataclass(frozen=True)
class ExecutionProgress:
    files_completed: int
    total_files: int
    bytes_completed: int
    total_bytes: int
    current_file: str
    failures: tuple[str, ...] = ()


@dataclass
class OperationResult:
    operation_id: str
    action: str
    path: str
    state: str
    verification: str
    bytes_written: int = 0
    error: str = ""


@dataclass
class ExecutionResult:
    app_version: str
    run_id: str
    plan_id: str
    plan_version: int
    approval_id: str
    state: str
    started_at: str
    completed_at: str
    baseline_advanced: bool
    operations: list[OperationResult] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)
    json_report: str | None = None
    csv_report: str | None = None
    real_backup_authorization: dict | None = None

    def as_report(self) -> dict:
        return {
            "app_version": self.app_version,
            "run_id": self.run_id,
            "plan_id": self.plan_id,
            "plan_version": self.plan_version,
            "approval_id": self.approval_id,
            "state": self.state,
            "started_at": self.started_at,
            "completed_at": self.completed_at,
            "baseline_advanced": self.baseline_advanced,
            "failures": self.failures,
            "warnings": self.warnings,
            "operations": [asdict(item) for item in self.operations],
            "real_backup_authorization": self.real_backup_authorization,
            "content_policy": "No audio content is included.",
        }


class CrashInjected(BaseException):
    """Test-only crash hook exception; bypasses normal failure finalization."""


class _Cancelled(Exception):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _file_sha256(path: Path, cancel: Event | None = None) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(CHUNK_SIZE):
            if cancel is not None and cancel.is_set():
                raise _Cancelled
            digest.update(chunk)
    return digest.hexdigest()


def _mtime(path: Path) -> int:
    return int(path.stat().st_mtime)


class ExecutionEngine:
    """Execute only operation IDs from one exact, persisted approval record."""

    def __init__(
        self,
        store: InventoryStore,
        source: SourceAdapter,
        destination: WritableDestination,
        *,
        crash_hook: Callable[[str, str], None] | None = None,
        disk_usage: Callable[[Path], object] = shutil.disk_usage,
        real_backup_authorization_manager: RealBackupAuthorizationManager | None = None,
    ) -> None:
        self.store = store
        self.source = source
        self.destination = destination
        self.destination.add_denied_roots([store.path.parent])
        self.crash_hook = crash_hook
        self.disk_usage = disk_usage
        self.real_backup_authorization_manager = real_backup_authorization_manager

    def execute(
        self,
        plan_id: str,
        plan_version: int,
        approval_id: str,
        *,
        cancel: Event | None = None,
        progress: Callable[[ExecutionProgress], None] | None = None,
        report_folder: str | Path | None = None,
        real_backup_authorization_id: str | None = None,
        stop_on_failure: bool = False,
        operation_order: list[str] | None = None,
        advance_baseline_on_commit: bool = False,
    ) -> ExecutionResult:
        plan = self.store.get_plan(plan_id)
        if int(plan["version"]) != plan_version:
            raise StoreError("plan version changed; execution blocked")
        if plan["status"] == "REQUIRES_REVIEW":
            raise StoreError("plan requires review; execution is blocked")
        approved_ids = self.store.approval_operation_ids(
            approval_id, plan_id, plan_version)
        if not approved_ids:
            raise StoreError("approval has no operations")
        by_id = {operation["id"]: operation for operation in plan["operations"]}
        if any(operation_id not in by_id for operation_id in approved_ids):
            raise StoreError("approval contains an operation outside this plan")
        if operation_order is not None:
            if (len(operation_order) != len(set(operation_order))
                    or set(operation_order) != set(approved_ids)):
                raise StoreError(
                    "execution order must contain exactly the approved operation IDs")
            approved_ids = list(operation_order)
        selected = [by_id[operation_id] for operation_id in approved_ids]
        for operation in selected:
            if (not operation["approved"] or operation["stale"]
                    or operation["action"] not in EXECUTABLE_ACTIONS):
                raise StoreError(
                    f"operation {operation['id']} is unapproved, stale, or not executable")
            if self.store.latest_journal_state(operation["id"]) is not None:
                raise StoreError(
                    f"operation {operation['id']} already has an execution journal; "
                    "inspect recovery state and create a fresh plan")
        if plan["circuit_breaker_tripped"] and any(
                item["action"] == Action.QUARANTINE_DELETE.value for item in selected):
            raise StoreError("mass-deletion circuit breaker blocks execution")

        source_meta = self.store.inventory_metadata(plan["source_inventory_id"])
        backup_meta = self.store.inventory_metadata(plan["backup_inventory_id"])
        if Path(backup_meta["root"]).resolve(strict=False) != self.destination.root:
            raise DestinationError("destination root does not match the approved plan")
        if (self.store.latest_complete_inventory_id("source", source_meta["root"])
                != plan["source_inventory_id"]
                or self.store.latest_complete_inventory_id("backup", backup_meta["root"])
                != plan["backup_inventory_id"]):
            raise StoreError("latest COMPLETE inventories changed; execution is stale")
        expected_serial_row = self.store.connection.execute(
            "SELECT serial FROM source_inventory WHERE inventory_id = ?",
            (plan["source_inventory_id"],)).fetchone()
        expected_serial = str(expected_serial_row["serial"]) if expected_serial_row else ""
        expected_volume_row = self.store.connection.execute(
            "SELECT volume_identity FROM backup_inventory WHERE inventory_id = ?",
            (plan["backup_inventory_id"],)).fetchone()
        expected_volume = (expected_volume_row["volume_identity"]
                           if expected_volume_row else None)
        if not expected_volume:
            raise StoreError("approved plan has no recorded destination volume identity")
        if (self.destination.expected_volume_identity is not None
                and self.destination.expected_volume_identity != expected_volume):
            raise DestinationError("destination writer identity differs from approved plan")
        self.destination.expected_volume_identity = expected_volume
        real_authorization: RealBackupAuthorization | None = None
        manager = self.real_backup_authorization_manager
        manager_root = (Path(manager.real_backup_root)
                        if manager is not None else None)
        destination_is_real = (
            manager_root is not None and self.destination.root == manager_root)
        if destination_is_real and not real_backup_authorization_id:
            raise DestinationError(
                "real-backup writes require a one-run authorization")
        if real_backup_authorization_id:
            if manager is None:
                raise StoreError("real-backup authorization manager is unavailable")
            attached = self.destination.real_backup_authorization
            if (attached is None
                    or attached.id != real_backup_authorization_id
                    or not manager.verify_signature(attached)):
                raise StoreError(
                    "writable destination is not bound to this signed authorization")
            real_authorization = manager.consume(
                real_backup_authorization_id,
                plan_id=plan_id, plan_version=plan_version,
                operation_ids=approved_ids,
                backup_root=backup_meta["root"],
                volume_identity=str(expected_volume),
                source_serial=expected_serial)
            if not destination_is_real:
                raise DestinationError(
                    "real-backup authorization cannot be used for another root")
        try:
            self.destination.validate()
            run_id = str(uuid.uuid4())
            session_id = self.store.start_execution_run(
                run_id, plan_id, plan_version, approval_id)
        except (OSError, PlaylistSyncError, ValueError):
            if real_authorization is not None and manager is not None:
                manager.finish(real_authorization, "PREFLIGHT_FAILED")
            raise
        del session_id
        started = _now()
        total_bytes = sum(int(op["size"] or 0) for op in selected
                          if op["action"] in {
                              Action.COPY_NEW.value, Action.UPDATE_FILE.value})
        bytes_done = 0
        completed_count = 0
        results: list[OperationResult] = []
        failures: list[str] = []
        warnings: list[str] = []
        cancelled = False
        disconnected = False
        completed_real_operation_ids: set[str] = set()
        for operation in selected:
            if cancel is not None and cancel.is_set():
                cancelled = True
                break
            if disconnected:
                break
            operation_id = str(operation["id"])
            path = str(operation["source_path"] or operation["backup_path"] or "")
            action = str(operation["action"])
            result = OperationResult(
                operation_id, action, path, "PLANNED",
                VerificationStatus.CONTENT_UNVERIFIED.value)
            temp_path: Path | None = None
            previous_path: Path | None = None
            self._stage(run_id, plan_id, operation_id, "PLANNED", {})
            try:
                if real_authorization is not None:
                    self._assert_real_backup_inventory_current(
                        plan, real_authorization, completed_real_operation_ids)
                if cancel is not None and cancel.is_set():
                    raise _Cancelled
                self._stage(
                    run_id, plan_id, operation_id, "STARTED",
                    {"temp_rel": f".playlistsync-tmp/{operation_id}.part"})
                if action in {Action.COPY_NEW.value, Action.UPDATE_FILE.value}:
                    def report_copy_progress(update: ExecutionProgress) -> None:
                        result.bytes_written = max(
                            result.bytes_written, update.bytes_completed - bytes_done)
                        if progress is not None:
                            progress(update)

                    (temp_path, verified, source_digest, written,
                     source_entry) = self._copy_to_temp(
                        operation, cancel, report_copy_progress,
                        completed_count, len(selected), bytes_done, total_bytes,
                        expected_serial)
                    result.bytes_written = written
                    result.verification = verified
                    bytes_done += written
                    self._stage(
                        run_id, plan_id, operation_id, "TEMP_WRITTEN",
                        {"temp_rel": f".playlistsync-tmp/{operation_id}.part",
                         "sha256": _file_sha256(temp_path, cancel)})
                    if cancel is not None and cancel.is_set():
                        raise _Cancelled
                    old_detail: dict[str, object] = {}
                    if action == Action.UPDATE_FILE.value:
                        old_detail = self._record_and_quarantine_old(
                            operation, run_id, plan_id, temp_path)
                        previous_path = self.destination.internal_path(
                            ".playlistsync-quarantine", "previous",
                            operation_id, *str(operation["backup_path"]).split("/"))
                        self._assert_operation_current(operation, expected_serial)
                        self._assert_source_connected(expected_serial)
                    self._stage(
                        run_id, plan_id, operation_id, "VERIFIED",
                        {"temp_rel": f".playlistsync-tmp/{operation_id}.part",
                         "sha256": source_digest,
                         "verification": verified, **old_detail})
                    if cancel is not None and cancel.is_set():
                        raise _Cancelled
                    target = self.destination.music_path(str(operation["source_path"]))
                    if real_authorization is not None:
                        self._assert_real_backup_inventory_current(
                            plan, real_authorization,
                            completed_real_operation_ids,
                            in_progress_operation_id=(
                                operation_id if action == Action.UPDATE_FILE.value
                                else None))
                    self._assert_operation_current(operation, expected_serial)
                    self._assert_source_connected(expected_serial)
                    self.destination.ensure_parent(target)
                    if target.exists():
                        raise DestinationError(
                            "destination target appeared after preflight; refusing overwrite")
                    os.replace(temp_path, target)
                    temp_parent = temp_path.parent
                    temp_path = None
                    target_info = target.stat()
                    self._remove_empty_temp_directory(temp_parent, failures)
                    baseline_changes = [{
                        "rel_path": str(operation["source_path"]),
                        "size": source_entry.size,
                        "mtime": source_entry.mtime,
                        "sha256": source_digest,
                        "verification": verified,
                        "destination_size": target_info.st_size,
                        "destination_mtime": int(target_info.st_mtime),
                    }]
                    self._commit(
                        run_id, plan_id, operation_id, baseline_changes,
                        {"path": str(operation["source_path"]),
                         "verification": verified,
                         "target_size": target_info.st_size,
                         "target_mtime": int(target_info.st_mtime)},
                        advance_baseline_on_commit)
                    result.state = "COMMITTED"
                    if real_authorization is not None:
                        completed_real_operation_ids.add(operation_id)
                elif action == Action.QUARANTINE_DELETE.value:
                    changes, quarantine_detail = self._quarantine_delete(
                        operation, run_id, plan_id, cancel, expected_serial)
                    self._commit(
                        run_id, plan_id, operation_id, changes,
                        {**quarantine_detail, "path": operation["backup_path"],
                         "verification": VerificationStatus.CONTENT_VERIFIED.value},
                        advance_baseline_on_commit)
                    result.state = "COMMITTED"
                    result.verification = VerificationStatus.CONTENT_VERIFIED.value
                    if real_authorization is not None:
                        completed_real_operation_ids.add(operation_id)
                else:
                    changes = self._rename_or_move(
                        operation, run_id, plan_id, cancel, expected_serial)
                    self._commit(
                        run_id, plan_id, operation_id, changes,
                        {"path": operation["source_path"],
                         "verification": VerificationStatus.CONTENT_VERIFIED.value},
                        advance_baseline_on_commit)
                    result.state = "COMMITTED"
                    result.verification = VerificationStatus.CONTENT_VERIFIED.value
            except _Cancelled:
                cancelled = True
                self._remove_temp(temp_path, failures)
                self._restore_previous(operation, previous_path, failures)
                self._stage(run_id, plan_id, operation_id, "CANCELLED",
                            {"reason": "cancel requested"})
                result.state = "CANCELLED"
                result.error = "cancel requested"
                results.append(result)
                break
            except DeviceDisconnected as exc:
                disconnected = True
                self._remove_temp(temp_path, failures)
                self._restore_previous(operation, previous_path, failures)
                message = f"{operation_id}: source disconnected: {exc}"
                failures.append(message)
                self._stage(run_id, plan_id, operation_id, "FAILED",
                            {"error": message})
                result.state = "FAILED"
                result.error = message
            except (OSError, PlaylistSyncError, ValueError) as exc:
                self._remove_temp(temp_path, failures)
                self._restore_previous(operation, previous_path, failures)
                message = f"{operation_id}: {type(exc).__name__}: {exc}"
                failures.append(message)
                self._stage(run_id, plan_id, operation_id, "FAILED",
                            {"error": message})
                result.state = "FAILED"
                result.error = message
            results.append(result)
            completed_count += 1
            if progress is not None:
                progress(ExecutionProgress(
                    completed_count, len(selected), bytes_done, total_bytes,
                    path, tuple(failures)))
            if stop_on_failure and result.state == "FAILED":
                break

        if disconnected:
            for operation in selected[len(results):]:
                result = OperationResult(
                    operation["id"], operation["action"],
                    operation["source_path"] or operation["backup_path"] or "",
                    "FAILED", VerificationStatus.CONTENT_UNVERIFIED.value,
                    error="not started because the source disconnected")
                results.append(result)
        elif cancelled:
            for operation in selected[len(results):]:
                results.append(OperationResult(
                    operation["id"], operation["action"],
                    operation["source_path"] or operation["backup_path"] or "",
                    "CANCELLED", VerificationStatus.CONTENT_UNVERIFIED.value,
                    error="not started because the run was cancelled"))
            warnings.append("Execution was cancelled; unstarted operations were not attempted.")
        committed = [item for item in results if item.state == "COMMITTED"]
        all_verified = (len(committed) == len(selected)
                        and all(item.verification ==
                                VerificationStatus.CONTENT_VERIFIED.value
                                for item in committed))
        if cancelled:
            state = "PARTIALLY_SUCCESSFUL" if committed else "CANCELLED"
        elif failures and committed:
            state = "PARTIALLY_SUCCESSFUL"
        elif failures:
            state = "FAILED"
        elif all_verified:
            state = "FULLY_SUCCESSFUL"
        else:
            state = "PARTIALLY_SUCCESSFUL"
            warnings.append(
                "Some committed content is unverified; the successful baseline was not advanced.")
        self.store.finish_execution_run(
            run_id, state, {"failures": failures, "warnings": warnings},
            advance_baseline=all_verified and not cancelled and not failures)
        if real_authorization is not None and manager is not None:
            manager.finish(real_authorization, state)
        result = ExecutionResult(
            __version__, run_id, plan_id, plan_version, approval_id, state,
            started, _now(), all_verified and not cancelled and not failures,
            results, warnings, failures)
        if real_authorization is not None and manager is not None:
            result.real_backup_authorization = {
                "id": real_authorization.id,
                "plan_id": real_authorization.plan_id,
                "plan_version": real_authorization.plan_version,
                "operation_ids": list(real_authorization.operation_ids),
                "operation_count": real_authorization.operation_count,
                "total_bytes": real_authorization.total_bytes,
                "plan_fingerprint": real_authorization.plan_fingerprint,
                "backup_root": real_authorization.backup_root,
                "volume_identity": real_authorization.volume_identity,
                "source_serial": real_authorization.source_serial,
                "scope": real_authorization.scope,
                "created_at": real_authorization.created_at,
                "expires_at": real_authorization.expires_at,
                "events": manager.events(real_authorization.id),
            }
        if report_folder is not None:
            json_path, csv_path = self.write_reports(
                result, report_folder, source_meta["root"], backup_meta["root"])
            result.json_report = str(json_path)
            result.csv_report = str(csv_path)
        return result

    def _stage(self, run_id: str, plan_id: str, operation_id: str,
               state: str, detail: dict) -> None:
        self.store.record_execution_stage(
            run_id, plan_id, operation_id, state, detail)
        if self.crash_hook is not None:
            self.crash_hook(operation_id, state)

    def _commit(self, run_id: str, plan_id: str, operation_id: str,
                baseline_changes: list[dict], detail: dict,
                advance_baseline_on_commit: bool = False) -> None:
        self.store.record_execution_stage(
            run_id, plan_id, operation_id, "COMMITTED", detail,
            baseline_changes=baseline_changes,
            advance_baseline_on_commit=advance_baseline_on_commit)
        if self.crash_hook is not None:
            self.crash_hook(operation_id, "COMMITTED")

    def _assert_fresh(self, source_inventory_id: str,
                      backup_inventory_id: str, source_root: str,
                      backup_root: str, expected_serial: str) -> str:
        if Path(backup_root).resolve(strict=False) != self.destination.root:
            raise DestinationError("destination root changed during execution")
        adapter_root = getattr(self.source, "root", source_root)
        if str(adapter_root) != source_root:
            raise DeviceDisconnected("source root differs from the approved inventory")
        if (self.store.latest_complete_inventory_id("source", source_root)
                != source_inventory_id
                or self.store.latest_complete_inventory_id("backup", backup_root)
                != backup_inventory_id):
            raise StoreError("latest COMPLETE inventories changed during execution")
        identity = self.destination.validate()
        if identity != self.destination.expected_volume_identity:
            raise DestinationError("destination identity changed during execution")
        if not self.source.is_connected():
            raise DeviceDisconnected("source is disconnected")
        self._assert_source_connected(expected_serial)
        return expected_serial

    def _assert_source_connected(self, expected_serial: str) -> None:
        if not self.source.is_connected():
            raise DeviceDisconnected("source is disconnected")
        devices = self.source.discover()
        device = next((item for item in devices
                       if item.identifier == expected_serial), None)
        if device is None or not device.usable:
            raise DeviceDisconnected("approved source device is not connected/usable")

    def _assert_operation_current(self, operation: dict,
                                  expected_serial: str) -> None:
        plan = self.store.get_plan(str(operation["plan_id"]))
        source_meta = self.store.inventory_metadata(plan["source_inventory_id"])
        backup_meta = self.store.inventory_metadata(plan["backup_inventory_id"])
        self._assert_fresh(
            plan["source_inventory_id"],
            plan["backup_inventory_id"], source_meta["root"], backup_meta["root"],
            expected_serial)

    def _assert_real_backup_inventory_current(
        self, plan: dict, authorization: RealBackupAuthorization,
        completed_operation_ids: set[str],
        in_progress_operation_id: str | None = None,
    ) -> None:
        source_meta = self.store.inventory_metadata(plan["source_inventory_id"])
        backup_meta = self.store.inventory_metadata(plan["backup_inventory_id"])
        root = Path(backup_meta["root"]).resolve(strict=False)
        if (root != self.destination.root
                or str(root) != authorization.backup_root
                or self.destination.expected_volume_identity
                != authorization.volume_identity):
            raise DestinationError(
                "authorized real-backup root or identity changed")

        readonly = ReadOnlyDestination(
            root,
            forbidden_roots=[
                Path(source_meta["root"]), self.store.path.parent,
            ],
            expected_volume_identity=authorization.volume_identity,
        )
        status = readonly.validate()
        if not status.ok or status.volume_identity != authorization.volume_identity:
            raise DestinationError(
                "real-backup identity could not be revalidated: "
                + "; ".join(status.problems))
        observed = readonly.enumerate()
        if observed.status.value != "COMPLETE" or observed.errors:
            raise StoreError(
                "fresh real-backup inventory is incomplete; operation blocked: "
                + "; ".join(observed.errors[:5]))

        expected = {
            entry.rel_path: entry
            for entry in self.store.load_inventory(
                plan["backup_inventory_id"]).entries
        }
        changed_by_execution: dict[str, tuple[int, int]] = {}
        operations = {str(item["id"]): item for item in plan["operations"]}
        for operation_id in completed_operation_ids:
            operation = operations[operation_id]
            if operation["action"] == Action.QUARANTINE_DELETE.value:
                expected.pop(str(operation["backup_path"]), None)
                continue
            rel_path = str(operation["source_path"])
            journal = self.store.connection.execute(
                """SELECT detail FROM operation_journal
                WHERE operation_id = ? AND state = 'COMMITTED'
                ORDER BY rowid DESC LIMIT 1""", (operation_id,)).fetchone()
            if journal is None:
                raise StoreError(
                    f"committed operation {operation_id} has no journal detail")
            try:
                detail = json.loads(journal["detail"])
                target_size = int(detail["target_size"])
                target_mtime = int(detail["target_mtime"])
            except (TypeError, ValueError, KeyError, json.JSONDecodeError) as exc:
                raise StoreError(
                    f"committed operation {operation_id} has invalid target metadata") from exc
            expected.pop(rel_path, None)
            changed_by_execution[rel_path] = (target_size, target_mtime)
            parts = rel_path.split("/")[:-1]
            for depth in range(1, len(parts) + 1):
                directory_path = "/".join(parts[:depth])
                expected.setdefault(directory_path, FileEntry(
                    directory_path, True))
        if in_progress_operation_id is not None:
            in_progress = operations.get(in_progress_operation_id)
            if (in_progress is None
                    or in_progress["action"] != Action.UPDATE_FILE.value):
                raise StoreError("only an UPDATE_FILE may be temporarily in progress")
            expected.pop(str(in_progress["backup_path"]), None)
        actual = {entry.rel_path: entry for entry in observed.entries}
        if set(actual) != set(expected) | set(changed_by_execution):
            raise StoreError(
                "fresh real-backup inventory paths differ from the approved "
                "inventory and completed authorized operations")
        for rel_path, baseline_entry in expected.items():
            current = actual.get(rel_path)
            if current is None or current.is_dir != baseline_entry.is_dir:
                raise StoreError(
                    f"real-backup path changed since plan: {rel_path}")
            if baseline_entry.is_dir:
                continue
            if (current.size != baseline_entry.size
                    or current.mtime != baseline_entry.mtime):
                raise StoreError(
                    f"real-backup file metadata changed since plan: {rel_path}")
        for rel_path, (expected_size, expected_mtime) in changed_by_execution.items():
            current = actual.get(rel_path)
            if (current is None or current.is_dir
                    or current.size != expected_size
                    or current.mtime != expected_mtime):
                raise StoreError(
                    f"previous authorized operation changed before the next "
                    f"operation: {rel_path}")

    def _preflight(self, operation: dict, expected_serial: str) -> tuple[Path | None, Path | None]:
        plan_id = str(operation["plan_id"])
        plan = self.store.get_plan(plan_id)
        source_meta = self.store.inventory_metadata(plan["source_inventory_id"])
        backup_meta = self.store.inventory_metadata(plan["backup_inventory_id"])
        self._assert_fresh(
            plan["source_inventory_id"], plan["backup_inventory_id"],
            source_meta["root"], backup_meta["root"], expected_serial)

        source_path = None
        if operation["source_path"]:
            rel = validate_relative(str(operation["source_path"]))
            observed = self.source.stat(rel)
            expected_size = operation["source_size"]
            if expected_size is None:
                expected_size = operation["size"]
            if expected_size is not None and observed.size != expected_size:
                raise StoreError(f"source size changed for {rel}")
            expected_mtime = operation["source_mtime"]
            if expected_mtime is not None and observed.mtime != expected_mtime:
                raise StoreError(f"source mtime changed for {rel}")
            expected_hash = operation["source_sha256"]
            if expected_hash:
                current_hash = self.source.source_hash(rel)
                if current_hash != expected_hash:
                    raise StoreError(f"source hash changed for {rel}")
            source_path = Path(rel)

        backup_path = None
        if operation["backup_path"]:
            rel_backup = validate_relative(str(operation["backup_path"]))
            backup_path = self.destination.music_path(rel_backup)
            if not backup_path.exists() or not backup_path.is_file():
                raise StoreError(f"expected destination file is missing: {rel_backup}")
            info = backup_path.stat()
            expected_size = operation["backup_size"]
            if expected_size is not None and info.st_size != expected_size:
                raise StoreError(f"destination size changed for {rel_backup}")
            expected_mtime = operation["backup_mtime"]
            if expected_mtime is not None and int(info.st_mtime) != expected_mtime:
                raise StoreError(f"destination mtime changed for {rel_backup}")
            expected_hash = operation["backup_sha256"]
            if expected_hash and _file_sha256(backup_path) != expected_hash:
                raise StoreError(f"destination hash changed for {rel_backup}")
        elif operation["action"] == Action.COPY_NEW.value:
            target = self.destination.music_path(str(operation["source_path"]))
            if target.exists():
                raise StoreError(
                    f"COPY_NEW target already exists in destination: {operation['source_path']}")
        return source_path, backup_path

    def _copy_to_temp(
        self, operation: dict, cancel: Event | None,
        progress: Callable[[ExecutionProgress], None] | None,
        completed_files: int, total_files: int, bytes_done: int, total_bytes: int,
        expected_serial: str,
    ) -> tuple[Path, str, str | None, int, FileEntry]:
        source_path, backup_path = self._preflight(operation, expected_serial)
        del backup_path
        if source_path is None:
            raise StoreError("copy/update operation has no source path")
        size = int(operation["size"] or 0)
        usage = self.disk_usage(self.destination.root)
        if int(usage.free) < size:
            raise DestinationError(
                f"insufficient free space: need {size} bytes, have {usage.free}")
        temp_path = self.destination.internal_path(
            ".playlistsync-tmp", f"{operation['id']}.part")
        self.destination.ensure_parent(temp_path)
        digest = hashlib.sha256()
        written = 0
        try:
            with temp_path.open("xb") as stream:
                for chunk in self.source.open_read(source_path.as_posix()):
                    if cancel is not None and cancel.is_set():
                        raise _Cancelled
                    if not self.source.is_connected():
                        raise DeviceDisconnected("source disconnected while streaming")
                    if not isinstance(chunk, bytes):
                        raise StoreError("source stream yielded non-bytes content")
                    stream.write(chunk)
                    digest.update(chunk)
                    written += len(chunk)
                    if progress is not None:
                        progress(ExecutionProgress(
                            completed_files, total_files,
                            bytes_done + written, total_bytes,
                            source_path.as_posix()))
                stream.flush()
                os.fsync(stream.fileno())
            if written != size:
                raise StoreError(
                    f"streamed size changed for {source_path}: expected {size}, got {written}")
            stream_hash = digest.hexdigest()
            expected_hash = operation["source_sha256"]
            if expected_hash and stream_hash != expected_hash:
                raise StoreError(f"stream hash mismatch for {source_path}")
            try:
                source_hash = self.source.source_hash(source_path.as_posix())
            except UnsupportedCapability:
                source_hash = None
            if source_hash is not None and source_hash != stream_hash:
                raise StoreError(
                    f"device SHA-256 does not match streamed bytes: {source_path}")
            if expected_hash and source_hash is not None and expected_hash != source_hash:
                raise StoreError(f"device SHA-256 changed since approval: {source_path}")
            source_entry = self.source.stat(source_path.as_posix())
            if source_entry.size != size:
                raise StoreError(f"source size changed while streaming: {source_path}")
            if (operation["source_mtime"] is not None
                    and source_entry.mtime != operation["source_mtime"]):
                raise StoreError(f"source mtime changed while streaming: {source_path}")
            if source_entry.mtime is None:
                raise StoreError(
                    f"source mtime is unavailable; cannot preserve metadata for "
                    f"{source_path}")
            os.utime(
                temp_path, (source_entry.mtime, source_entry.mtime))
            if int(temp_path.stat().st_mtime) != source_entry.mtime:
                raise StoreError(
                    f"could not preserve source mtime for {source_path}")
            with temp_path.open("r+b") as staged:
                os.fsync(staged.fileno())
            verification = (
                VerificationStatus.CONTENT_VERIFIED.value if source_hash is not None
                else VerificationStatus.CONTENT_UNVERIFIED.value)
            return temp_path, verification, source_hash, written, source_entry
        except BaseException:
            try:
                if temp_path.exists():
                    temp_path.unlink()
                try:
                    temp_path.parent.rmdir()
                except FileNotFoundError:
                    pass
            except OSError as cleanup_error:
                raise DestinationError(
                    f"failed copy left staging data that could not be cleaned: "
                    f"{temp_path.parent}: {cleanup_error}") from cleanup_error
            raise

    def _record_and_quarantine_old(self, operation: dict, run_id: str,
                                   plan_id: str, temp_path: Path) -> dict[str, object]:
        del temp_path
        rel = validate_relative(str(operation["backup_path"]))
        old_path = self.destination.music_path(rel)
        old_hash = _file_sha256(old_path)
        old_size = old_path.stat().st_size
        if (operation["backup_size"] is not None
                and old_size != operation["backup_size"]):
            raise StoreError(f"destination size changed for {rel}")
        if (operation["backup_sha256"]
                and old_hash != operation["backup_sha256"]):
            raise StoreError(f"destination hash changed for {rel}")
        if (operation["backup_mtime"] is not None
                and _mtime(old_path) != operation["backup_mtime"]):
            raise StoreError(f"destination mtime changed for {rel}")
        previous = self.destination.internal_path(
            ".playlistsync-quarantine", "previous",
            str(operation["id"]), *rel.split("/"))
        if previous.exists():
            raise DestinationError(f"previous-version path already exists: {previous}")
        old_info: dict[str, object] = {
            "old_path": rel, "old_size": old_size, "old_sha256": old_hash,
            "previous_rel": previous.relative_to(self.destination.root).as_posix(),
            "temp_rel": f".playlistsync-tmp/{operation['id']}.part",
        }
        self._stage(
            run_id, plan_id, str(operation["id"]), "VERIFIED",
            {**old_info, "update": True})
        self.destination.ensure_parent(previous)
        os.replace(old_path, previous)
        return old_info

    def _restore_previous(self, operation: dict, previous: Path | None,
                          failures: list[str]) -> None:
        if previous is None or not previous.exists():
            return
        try:
            original = self.destination.music_path(str(operation["backup_path"]))
            if original.exists():
                raise DestinationError(
                    f"cannot restore previous version because {original} is occupied")
            self.destination.ensure_parent(original)
            os.replace(previous, original)
        except (OSError, PlaylistSyncError) as exc:
            failures.append(
                f"previous version for {operation['id']} remains quarantined at "
                f"{previous}: {type(exc).__name__}: {exc}")

    def _quarantine_delete(self, operation: dict, run_id: str, plan_id: str,
                           cancel: Event | None, expected_serial: str) -> tuple[list[dict], dict]:
        _, backup_path = self._preflight(operation, expected_serial)
        if backup_path is None:
            raise StoreError("quarantine operation has no destination path")
        if cancel is not None and cancel.is_set():
            raise _Cancelled
        rel = validate_relative(str(operation["backup_path"]))
        info = backup_path.stat()
        digest = _file_sha256(backup_path, cancel)
        run = self.store.connection.execute(
            "SELECT session_id FROM execution_runs WHERE id = ?", (run_id,)
        ).fetchone()
        if run is None:
            raise StoreError(f"execution session is missing for run {run_id}")
        session_id = str(run["session_id"])
        quarantine = self.destination.internal_path(
            ".playlistsync-quarantine", session_id,
            *rel.split("/"))
        self.destination.ensure_parent(quarantine)
        if quarantine.exists():
            raise DestinationError(f"quarantine path already exists: {quarantine}")
        detail = {
            "original_path": rel, "quarantine_rel": str(
                quarantine.relative_to(self.destination.root).as_posix()),
            "size": info.st_size, "sha256": digest,
        }
        self._stage(run_id, plan_id, str(operation["id"]), "VERIFIED", detail)
        self._preflight(operation, expected_serial)
        self._assert_operation_current(operation, expected_serial)
        self._assert_source_connected(expected_serial)
        if _file_sha256(backup_path, cancel) != digest:
            raise StoreError(f"destination content changed before quarantine: {rel}")
        os.replace(backup_path, quarantine)
        return ([{
            "rel_path": rel, "size": None, "mtime": None, "sha256": None,
            "verification": VerificationStatus.CONTENT_VERIFIED.value,
            "deleted": True,
        }], detail)

    def _rename_or_move(self, operation: dict, run_id: str, plan_id: str,
                        cancel: Event | None, expected_serial: str) -> list[dict]:
        source_rel = validate_relative(str(operation["source_path"]))
        backup_rel = validate_relative(str(operation["backup_path"]))
        if not operation["source_sha256"] or not operation["backup_sha256"]:
            raise StoreError("rename/move requires a recorded source and backup hash")
        if operation["source_sha256"] != operation["backup_sha256"]:
            raise StoreError("rename/move recorded hashes do not match")
        _, old_path = self._preflight(operation, expected_serial)
        if old_path is None:
            raise StoreError("rename/move has no destination source")
        if cancel is not None and cancel.is_set():
            raise _Cancelled
        local_hash = _file_sha256(old_path, cancel)
        source_hash = self.source.source_hash(source_rel)
        if (local_hash != operation["backup_sha256"]
                or source_hash != operation["source_sha256"]
                or local_hash != source_hash):
            raise StoreError("rename/move hash verification failed")
        target = self.destination.music_path(source_rel)
        self.destination.ensure_parent(target)
        if target.exists():
            raise DestinationError(f"rename/move target already exists: {source_rel}")
        detail = {
            "old_path": backup_rel, "new_path": source_rel,
            "sha256": source_hash, "size": old_path.stat().st_size,
        }
        self._stage(run_id, plan_id, str(operation["id"]), "VERIFIED", detail)
        self._preflight(operation, expected_serial)
        self._assert_operation_current(operation, expected_serial)
        self._assert_source_connected(expected_serial)
        os.replace(old_path, target)
        source_info = self.source.stat(source_rel)
        destination_info = target.stat()
        return [
            {"rel_path": backup_rel, "deleted": True,
             "verification": VerificationStatus.CONTENT_VERIFIED.value},
            {"rel_path": source_rel, "size": source_info.size,
             "mtime": source_info.mtime, "sha256": source_hash,
             "destination_size": destination_info.st_size,
             "destination_mtime": int(destination_info.st_mtime),
             "verification": VerificationStatus.CONTENT_VERIFIED.value},
        ]

    def _remove_temp(self, path: Path | None, failures: list[str]) -> None:
        if path is None:
            return
        try:
            expected_parent = self.destination.internal_path(".playlistsync-tmp")
            if path.parent != expected_parent or not path.name.endswith(".part"):
                raise UnsafePath("refusing to clean an unjournalled temp path")
            if path.exists():
                path.unlink()
            self._remove_empty_temp_directory(expected_parent, failures)
        except (OSError, PlaylistSyncError) as exc:
            failures.append(f"could not remove owned temp file {path}: {exc}")

    def _remove_empty_temp_directory(
        self, directory: Path, failures: list[str] | None = None,
    ) -> None:
        try:
            expected = self.destination.internal_path(".playlistsync-tmp")
            if directory != expected:
                raise UnsafePath("refusing to remove an unexpected temp directory")
            if directory.is_dir():
                directory.rmdir()
        except OSError as exc:
            if failures is not None:
                failures.append(
                    f"could not remove empty temp directory {directory}: {exc}")
        except PlaylistSyncError as exc:
            if failures is not None:
                failures.append(str(exc))

    def recover(self) -> dict[str, object]:
        """Clean journal-owned temp files and report uncertain operations; never replay."""
        rows = self.store.connection.execute(
            """SELECT j.* FROM operation_journal j
            JOIN (SELECT operation_id, MAX(rowid) AS last_row
                  FROM operation_journal GROUP BY operation_id) latest
              ON j.rowid = latest.last_row"""
        ).fetchall()
        removed: list[str] = []
        inspect: list[dict[str, str]] = []
        for row in rows:
            state = str(row["state"])
            if state in {"COMMITTED", "FAILED", "CANCELLED", "RESTORED"}:
                continue
            if not row["run_id"]:
                continue
            plan = self.store.get_plan(str(row["plan_id"]))
            backup_meta = self.store.inventory_metadata(plan["backup_inventory_id"])
            if Path(backup_meta["root"]).resolve(strict=False) != self.destination.root:
                continue
            operation = self.store.connection.execute(
                "SELECT action FROM planned_operations WHERE id = ?",
                (row["operation_id"],)).fetchone()
            try:
                detail = json.loads(row["detail"])
            except json.JSONDecodeError as exc:
                raise StoreError(
                    f"journal detail is corrupt for {row['operation_id']}: {exc}") from exc
            if state in {"STARTED", "TEMP_WRITTEN", "VERIFIED"}:
                temp_rel = detail.get("temp_rel")
                if temp_rel == f".playlistsync-tmp/{row['operation_id']}.part":
                    temp = self.destination.internal_path(
                        ".playlistsync-tmp", f"{row['operation_id']}.part")
                    if temp.exists():
                        temp.unlink()
                        removed.append(str(temp))
            if operation:
                inspect.append({
                    "operation_id": str(row["operation_id"]),
                    "state": state,
                    "action": str(operation["action"]),
                    "instruction": (
                        "inspect destination and journal; do not replay"
                        if operation["action"] in {
                            Action.COPY_NEW.value, Action.UPDATE_FILE.value}
                        else "inspect source, destination, and quarantine; do not replay"),
                })
        return {
            "temporary_files_removed": removed,
            "inspection_required": inspect,
            "automatic_replay": False,
        }

    def restore_quarantine(self, operation_id: str,
                           plan_id: str | None = None) -> Path:
        """Restore one approved deletion quarantine by operation ID."""
        if plan_id is None:
            row = self.store.connection.execute(
                "SELECT plan_id FROM planned_operations WHERE id = ?",
                (operation_id,)).fetchone()
            if row is None:
                raise StoreError(f"operation not found: {operation_id}")
            plan_id = str(row["plan_id"])
        plan = self.store.get_plan(plan_id)
        backup_meta = self.store.inventory_metadata(plan["backup_inventory_id"])
        backup_identity = self.store.connection.execute(
            "SELECT volume_identity FROM backup_inventory WHERE inventory_id = ?",
            (plan["backup_inventory_id"],)).fetchone()
        if (Path(backup_meta["root"]).resolve(strict=False) != self.destination.root
                or backup_identity is None
                or backup_identity["volume_identity"]
                != self.destination.expected_volume_identity):
            raise DestinationError("restore destination does not match the approved plan")
        operation = next((item for item in plan["operations"]
                          if item["id"] == operation_id), None)
        if (operation is None or not operation["approved"]
                or operation["action"] != Action.QUARANTINE_DELETE.value):
            raise StoreError("restore requires a QUARANTINE_DELETE operation ID")
        latest = self.store.latest_journal_state(operation_id)
        if latest is None or latest["state"] != "COMMITTED":
            raise StoreError("operation has no committed quarantine record")
        detail = latest["detail"]
        quarantine_rel = detail.get("quarantine_rel")
        original_rel = detail.get("original_path")
        if not isinstance(quarantine_rel, str) or not isinstance(original_rel, str):
            raise StoreError("quarantine journal metadata is incomplete")
        source = self.destination.internal_path(
            ".playlistsync-quarantine", *quarantine_rel.split("/")[1:])
        target = self.destination.music_path(original_rel)
        self.destination.ensure_parent(target)
        if not source.exists() or target.exists():
            raise DestinationError(
                "restore source is missing or original path is occupied; no file moved")
        if _file_sha256(source) != detail.get("sha256"):
            raise StoreError("quarantined file hash changed; restore blocked")
        run_id = str(latest["run_id"] or "")
        if not run_id:
            raise StoreError("quarantine journal is missing its execution run ID")
        self.store.record_execution_stage(
            run_id, plan_id, operation_id, "STARTED",
            {"restore": True, "original_path": original_rel,
             "restored_from": quarantine_rel})
        os.replace(source, target)
        self.store.record_execution_stage(
            run_id, plan_id, operation_id, "RESTORED",
            {"original_path": original_rel,
             "restored_from": quarantine_rel,
             "sha256": detail["sha256"]})
        return target

    def write_reports(self, result: ExecutionResult, report_folder: str | Path,
                      source_root: str, backup_root: str) -> tuple[Path, Path]:
        folder = Path(report_folder)
        json_path = folder / f"execution-{result.run_id}.json"
        csv_path = folder / f"execution-{result.run_id}.csv"
        roots = [Path(source_root), Path(backup_root)]
        for path in (json_path, csv_path):
            _validate_json_out(str(path), roots)
            resolved = path.resolve(strict=False)
            db_root = self.store.path.resolve(strict=False).parent
            if resolved == db_root or resolved in db_root.parents or db_root in resolved.parents:
                raise UnsafePath("execution reports cannot overlap the SQLite database folder")
            self.destination.validate()
            if (resolved == self.destination.root
                    or self.destination.root in resolved.parents
                    or resolved in self.destination.root.parents):
                raise UnsafePath("execution reports cannot be written inside the destination")
        folder.mkdir(parents=True, exist_ok=True)
        json_path.write_text(
            json.dumps(result.as_report(), indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8")
        with csv_path.open("w", newline="", encoding="utf-8-sig") as stream:
            writer = csv.DictWriter(stream, fieldnames=[
                "operation_id", "action", "path", "state", "verification",
                "bytes_written", "error",
            ])
            writer.writeheader()
            for operation in result.operations:
                writer.writerow(asdict(operation))
        return json_path, csv_path
