"""Application services for the read-only UI and approval-record workflow."""
from __future__ import annotations

import hashlib
import json
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path
from threading import Event
from typing import Callable

from .compare import (Action, ChangePlan, HashingMode, PlannedOperation,
                      analyze_inventory_difference, compare_inventories,
                      protected_folder_summary)
from .diagnostics import _validate_json_out
from .errors import (DeviceDisconnected, IncompleteInventoryError,
                     PlaylistSyncError, TransportError,
                     UnsupportedCapability, UnsafePath)
from .models import FileEntry, Inventory, InventoryStatus
from .paths import safe_join
from .reports import plan_report, write_csv, write_json
from .source.adb import AdbSourceAdapter
from .source.base import CancelToken
from .dest.readonly_fs import ReadOnlyDestination
from .store import InventoryStore, StoreError, default_database_path

DEFAULT_SOURCE_ROOT = "/storage/F002-EAF4/My Playlist"
DEFAULT_BACKUP_ROOT = r"G:\My Playlist"
DEFAULT_ADB_SERIAL = "48da8768"
DEFAULT_REPORT_FOLDER = Path(tempfile.gettempdir()) / "PlaylistSync" / "reports"
_CHUNK_SIZE = 1024 * 1024


class ServiceError(PlaylistSyncError):
    """A user-facing application-service failure."""


class ApprovalBlocked(ServiceError):
    """Approval was refused because the saved proposal is no longer safe."""


@dataclass(frozen=True)
class IdentityStatus:
    source_state: str
    source_serial: str | None
    backup_available: bool
    backup_identity: str | None
    messages: tuple[str, ...] = ()


@dataclass(frozen=True)
class FreshnessResult:
    fresh: bool
    reasons: tuple[str, ...]
    stale_operation_ids: tuple[str, ...]


def _roots_do_not_overlap(source_root: str, backup_root: str) -> None:
    source = Path(source_root).resolve()
    backup = Path(backup_root).resolve()
    if source == backup or source in backup.parents or backup in source.parents:
        raise UnsafePath("source and backup roots must be separate, non-overlapping locations")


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


class PlaylistSyncService:
    """Coordinates existing adapters, comparison, and SQLite; never mutates media."""

    def __init__(self, source_root: str = DEFAULT_SOURCE_ROOT,
                 backup_root: str = DEFAULT_BACKUP_ROOT,
                 serial: str = DEFAULT_ADB_SERIAL, adb_path: str = "adb",
                 database_path: str | Path | None = None,
                 source_factory: Callable[[str, str, str], AdbSourceAdapter] | None = None,
                 destination_factory: Callable[..., ReadOnlyDestination] | None = None,
                 identity_provider: Callable[[str], IdentityStatus] | None = None) -> None:
        self.source_root = source_root
        self.backup_root = backup_root
        self.serial = serial
        self.adb_path = adb_path
        self.database_path = Path(database_path) if database_path else None
        self.source_factory = source_factory or (
            lambda selected_serial, root, adb: AdbSourceAdapter(
                selected_serial, root, adb))
        self.destination_factory = destination_factory or ReadOnlyDestination
        self.identity_provider = identity_provider
        _roots_do_not_overlap(source_root, backup_root)

    def _store(self) -> InventoryStore:
        return InventoryStore(self.database_path)

    def settings(self) -> dict:
        defaults = {
            "source_root": self.source_root,
            "backup_root": self.backup_root,
            "serial": self.serial,
            "hashing_mode": HashingMode.FAST.value,
            "max_deletion_fraction": 0.05,
            "max_deletions": 50,
            "report_folder": str(DEFAULT_REPORT_FOLDER),
            "theme": "system",
        }
        with self._store() as store:
            raw = store.get_configuration("ui_settings")
        if raw is None:
            return defaults
        try:
            values = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise StoreError(f"saved UI settings are invalid JSON: {exc}") from exc
        if not isinstance(values, dict):
            raise StoreError("saved UI settings must be a JSON object")
        result = {**defaults, **values}
        if result["hashing_mode"] not in {mode.value for mode in HashingMode}:
            raise StoreError("saved hashing mode is not FAST, TARGETED, or FULL")
        if result["theme"] not in {"system", "light", "dark"}:
            raise StoreError("saved theme is not system, light, or dark")
        return result

    def save_settings(self, values: dict) -> None:
        source_root = str(values.get("source_root", "")).strip()
        backup_root = str(values.get("backup_root", "")).strip()
        if not source_root or not source_root.startswith("/"):
            raise UnsafePath("source root must be an absolute Android path")
        if not backup_root:
            raise UnsafePath("backup root cannot be empty")
        _roots_do_not_overlap(source_root, backup_root)
        if values.get("hashing_mode") not in {mode.value for mode in HashingMode}:
            raise ServiceError("hashing mode must be FAST, TARGETED, or FULL")
        if values.get("theme") not in {"system", "light", "dark"}:
            raise ServiceError("theme must be system, light, or dark")
        fraction = float(values.get("max_deletion_fraction", 0.05))
        count = int(values.get("max_deletions", 50))
        if not 0 <= fraction <= 1 or count < 0:
            raise ServiceError("deletion thresholds must be non-negative and fraction <= 1")
        self.validate_report_folder(str(values.get("report_folder", DEFAULT_REPORT_FOLDER)),
                                    source_root, backup_root)
        payload = {
            "source_root": source_root,
            "backup_root": backup_root,
            "serial": str(values.get("serial", self.serial)).strip(),
            "hashing_mode": values["hashing_mode"],
            "max_deletion_fraction": fraction,
            "max_deletions": count,
            "report_folder": str(values.get("report_folder", DEFAULT_REPORT_FOLDER)),
            "theme": values["theme"],
        }
        with self._store() as store:
            store.set_configuration("ui_settings", json.dumps(payload, ensure_ascii=False))
        self.source_root = source_root
        self.backup_root = backup_root
        self.serial = payload["serial"]

    def scan_source(self, cancel: CancelToken,
                    progress: Callable[[str], None]) -> str:
        _roots_do_not_overlap(self.source_root, self.backup_root)
        adapter = self.source_factory(self.serial, self.source_root, self.adb_path)
        devices = adapter.discover()
        device = next((item for item in devices if item.identifier == self.serial), None)
        if device is None or not device.usable:
            state = device.state if device else "not detected"
            message = (f"ADB device {self.serial!r} is {state}; "
                       "authorize or reconnect it")
            inventory = Inventory(
                status=InventoryStatus.SOURCE_DISCONNECTED, errors=[message])
            with self._store() as store:
                session_id = store.new_session()
                inventory_id = store.save_inventory(
                    "source", inventory, self.source_root, session_id,
                    serial=self.serial,
                    model=device.description if device else "")
                store.finish_session(session_id, inventory.status.value)
            raise IncompleteInventoryError(
                f"phone inventory is SOURCE_DISCONNECTED: {message} "
                f"(saved as {inventory_id})")
        capabilities = adapter.probe()
        if not capabilities.can_enumerate:
            raise UnsupportedCapability(
                "ADB device does not demonstrate read-only find/stat enumeration")
        inventory = adapter.enumerate(cancel, lambda count: progress(
            f"Reading phone inventory: {count} entries"))
        with self._store() as store:
            session_id = store.new_session()
            inventory_id = store.save_inventory(
                "source", inventory, self.source_root, session_id,
                serial=self.serial, model=device.description)
            store.finish_session(session_id, inventory.status.value)
        if inventory.status is not InventoryStatus.COMPLETE:
            raise IncompleteInventoryError(
                f"phone inventory is {inventory.status.value}: "
                + ("; ".join(inventory.errors[:5]) or "scan did not complete"))
        return inventory_id

    def scan_backup(self, cancel: CancelToken,
                    progress: Callable[[str], None]) -> str:
        _roots_do_not_overlap(self.source_root, self.backup_root)
        destination = self.destination_factory(
            self.backup_root,
            forbidden_roots=[Path(self.source_root), default_database_path().parent])
        status = destination.validate()
        if not status.ok:
            raise ServiceError("backup drive unavailable: " + "; ".join(status.problems))
        inventory = destination.enumerate(cancel, lambda count: progress(
            f"Reading backup inventory: {count} files"))
        with self._store() as store:
            session_id = store.new_session()
            inventory_id = store.save_inventory(
                "backup", inventory, self.backup_root, session_id,
                volume_identity=status.volume_identity)
            store.finish_session(session_id, inventory.status.value)
        if inventory.status is not InventoryStatus.COMPLETE:
            raise IncompleteInventoryError(
                f"backup inventory is {inventory.status.value}: "
                + ("; ".join(inventory.errors[:5]) or "scan did not complete"))
        return inventory_id

    def compare_latest(self, hashing_mode: str, cancel: CancelToken,
                       progress: Callable[[str], None]) -> str:
        _roots_do_not_overlap(self.source_root, self.backup_root)
        mode = HashingMode(hashing_mode)
        with self._store() as store:
            source_id = store.latest_complete_inventory_id("source", self.source_root)
            backup_id = store.latest_complete_inventory_id("backup", self.backup_root)
            if not source_id or not backup_id:
                raise IncompleteInventoryError(
                    "comparison needs the latest COMPLETE phone and backup inventories")
            if (store.latest_inventory_id("source", self.source_root) != source_id
                    or store.latest_inventory_id("backup", self.backup_root) != backup_id):
                raise IncompleteInventoryError(
                    "the most recent phone or backup scan is incomplete; "
                    "do not compare it as if files were deleted")
            source = store.load_inventory(source_id)
            backup = store.load_inventory(backup_id)
            adapter = None
            if mode is not HashingMode.FAST:
                adapter = self.source_factory(self.serial, self.source_root, self.adb_path)
                device = next((item for item in adapter.discover()
                               if item.identifier == self.serial), None)
                if device is None or not device.usable:
                    state = device.state if device else "not detected"
                    raise DeviceDisconnected(
                        f"cannot hash source: ADB device {self.serial!r} is {state}")
                if not adapter.probe().source_side_hash:
                    raise UnsupportedCapability(
                        "phone does not support device-side sha256sum")
            def provider(kind: str, entry: FileEntry) -> str:
                if cancel.is_set():
                    raise InterruptedError("comparison cancelled")
                root = self.source_root if kind == "source" else self.backup_root
                cached = store.get_hash(kind, root, entry)
                if cached:
                    return cached
                if kind == "source":
                    if adapter is None:
                        raise UnsupportedCapability("source-side hashing is unavailable")
                    current = adapter.stat(entry.rel_path)
                    if (current.size != entry.size
                            or (entry.mtime is not None and current.mtime != entry.mtime)):
                        raise OSError(f"phone file changed since scan: {entry.rel_path}")
                    digest = adapter.source_hash(entry.rel_path)
                else:
                    digest_object = hashlib.sha256()
                    path = safe_join(Path(self.backup_root), entry.rel_path)
                    with path.open("rb") as stream:
                        while chunk := stream.read(_CHUNK_SIZE):
                            if cancel.is_set():
                                raise InterruptedError("comparison cancelled")
                            digest_object.update(chunk)
                    digest = digest_object.hexdigest()
                store.put_hash(kind, root, entry, digest)
                return digest

            def report_hash_progress(kind: str, path: str, done: int, count: int) -> None:
                if kind == "comparison":
                    progress(f"Comparing {done}/{count}: {path}")
                else:
                    progress(f"Hashing {kind} {done}/{count}: {path}")

            session_id = store.new_session()
            version = store.next_plan_version(source_id, backup_id)
            settings = self.settings()
            plan = compare_inventories(
                source, backup, source_id, backup_id,
                source_root=Path(self.source_root).name,
                backup_root=Path(self.backup_root).name,
                session_id=session_id,
                baseline=store.baseline_for_pair(source_id, backup_id),
                adoption_releases=store.adoption_releases(self.backup_root),
                hashing_mode=mode,
                hash_provider=provider if mode is not HashingMode.FAST else None,
                targeted_paths=_target_paths(source, backup)
                if mode is HashingMode.TARGETED else None,
                plan_version=version,
                max_deletion_fraction=float(settings["max_deletion_fraction"]),
                max_deletions=int(settings["max_deletions"]),
                cancelled=cancel.is_set,
                progress=report_hash_progress)
            if cancel.is_set():
                raise InterruptedError("comparison cancelled")
            store.save_plan(plan)
            store.finish_session(session_id, plan.status)
            return plan.id

    def latest_inventory_summary(self) -> dict[str, dict | None]:
        result: dict[str, dict | None] = {"source": None, "backup": None}
        with self._store() as store:
            for kind, root in (("source", self.source_root),
                               ("backup", self.backup_root)):
                inventory_id = store.latest_inventory_id(kind, root)
                if inventory_id:
                    metadata = store.inventory_metadata(inventory_id)
                    result[kind] = {
                        "id": inventory_id,
                        "status": metadata["status"],
                        "file_count": metadata["file_count"],
                        "directory_count": metadata["directory_count"],
                        "total_bytes": metadata["total_bytes"],
                        "created_at": metadata["created_at"],
                        "errors": json.loads(metadata["errors_json"]),
                    }
        return result

    def get_plan(self, plan_id: str) -> dict:
        with self._store() as store:
            return store.get_plan(plan_id)

    def latest_plan_id(self) -> str | None:
        with self._store() as store:
            return store.latest_plan_id()

    def plan_file_entries(self, plan_id: str) -> tuple[dict[str, FileEntry],
                                                       dict[str, FileEntry]]:
        plan = self.get_plan(plan_id)
        with self._store() as store:
            source_meta = store.inventory_metadata(plan["source_inventory_id"])
            backup_meta = store.inventory_metadata(plan["backup_inventory_id"])
            source = store.load_inventory(plan["source_inventory_id"],
                                          require_complete=False)
            backup = store.load_inventory(plan["backup_inventory_id"],
                                          require_complete=False)

            def with_cached_hash(kind: str, root: str,
                                 entries: list[FileEntry]) -> dict[str, FileEntry]:
                result = {}
                for entry in entries:
                    digest = entry.sha256 or store.get_hash(kind, root, entry)
                    result[entry.rel_path] = FileEntry(
                        entry.rel_path, entry.is_dir, entry.size, entry.mtime, digest)
                return result

            return (
                with_cached_hash("source", str(source_meta["root"]), source.files),
                with_cached_hash("backup", str(backup_meta["root"]), backup.files),
            )

    def adoption_groups(self, plan_id: str) -> list[dict]:
        plan = self.get_plan(plan_id)
        backup_meta = self._inventory_meta(plan["backup_inventory_id"])
        with self._store() as store:
            released = store.adoption_releases(str(backup_meta["root"]))
        groups: dict[str, dict] = {}
        for operation in plan["operations"]:
            if operation["classification"] != "BACKUP_ONLY_AT_ADOPTION":
                continue
            path = operation["backup_path"] or ""
            group = path.split("/", 1)[0]
            row = groups.setdefault(group, {
                "group": group, "files": 0, "bytes": 0,
                "decision": "released" if group in released else "held"})
            row["files"] += 1
            row["bytes"] += int(operation["size"] or 0)
        return [groups[group] for group in sorted(groups)]

    def review_adoption(self, plan_id: str, group: str, decision: str) -> None:
        if decision not in {"released", "held"}:
            raise ServiceError("adoption decision must be 'released' or 'held'")
        plan = self.get_plan(plan_id)
        backup_meta = self._inventory_meta(plan["backup_inventory_id"])
        root = str(backup_meta["root"])
        with self._store() as store:
            latest = store.latest_complete_inventory_id("backup", root)
            if latest != plan["backup_inventory_id"]:
                raise ApprovalBlocked("backup inventory changed; rebuild the comparison")
            inventory = store.load_inventory(latest)
            present_groups = {entry.rel_path.split("/", 1)[0] for entry in inventory.files}
            if group not in present_groups:
                raise ServiceError(f"adoption group is not present in the latest backup: {group}")
            store.review_adoption(root, group, decision)

    def _inventory_meta(self, inventory_id: str) -> dict:
        with self._store() as store:
            return store.inventory_metadata(inventory_id)

    def identity_status(self, plan_id: str | None = None) -> IdentityStatus:
        if self.identity_provider is not None and plan_id is not None:
            return self.identity_provider(plan_id)
        source_state = "not detected"
        source_serial = None
        messages: list[str] = []
        try:
            probe = self.source_factory(self.serial, self.source_root, self.adb_path)
            device = next((item for item in probe.discover()
                           if item.identifier == self.serial), None)
            if device is None:
                source_state = "not detected"
                messages.append(f"ADB device {self.serial!r} is not connected")
            else:
                source_state = device.state
                if device.usable:
                    source_serial = device.identifier
                else:
                    messages.append(
                        f"ADB device {self.serial!r} is {device.state}; "
                        "authorize or reconnect it")
        except TransportError as exc:
            source_state = "ADB unavailable"
            messages.append(str(exc))

        destination = self.destination_factory(self.backup_root)
        status = destination.validate()
        if not status.ok:
            messages.extend(status.problems)
        return IdentityStatus(
            source_state=source_state,
            source_serial=source_serial,
            backup_available=status.ok,
            backup_identity=status.volume_identity,
            messages=tuple(messages))

    def validate_freshness(self, plan_id: str,
                           identity: IdentityStatus | None = None) -> FreshnessResult:
        identity = identity or self.identity_status(plan_id)
        with self._store() as store:
            plan = store.get_plan(plan_id)
            source_meta = store.inventory_metadata(plan["source_inventory_id"])
            backup_meta = store.inventory_metadata(plan["backup_inventory_id"])
            latest_source = store.latest_complete_inventory_id(
                "source", str(source_meta["root"]))
            latest_backup = store.latest_complete_inventory_id(
                "backup", str(backup_meta["root"]))
            source_reasons: list[str] = []
            backup_reasons: list[str] = []
            reasons: list[str] = []
            if self.source_root != str(source_meta["root"]):
                source_reasons.append("configured phone root differs from this plan")
            if self.backup_root != str(backup_meta["root"]):
                backup_reasons.append("configured backup root differs from this plan")
            if latest_source != plan["source_inventory_id"]:
                source_reasons.append("latest COMPLETE phone inventory changed")
            if latest_backup != plan["backup_inventory_id"]:
                backup_reasons.append("latest COMPLETE backup inventory changed")
            source_identity = store.connection.execute(
                "SELECT serial FROM source_inventory WHERE inventory_id = ?",
                (plan["source_inventory_id"],)).fetchone()
            expected_serial = str(source_identity["serial"]) if source_identity else ""
            if not identity.source_serial:
                source_reasons.append(
                    "phone identity is unavailable; reconnect the authorized device")
            elif identity.source_serial != expected_serial:
                source_reasons.append("phone device identity changed")
            backup_identity = store.connection.execute(
                "SELECT volume_identity FROM backup_inventory WHERE inventory_id = ?",
                (plan["backup_inventory_id"],)).fetchone()
            expected_volume = backup_identity["volume_identity"] if backup_identity else None
            if not identity.backup_available:
                backup_reasons.append("backup drive is unavailable")
            elif (expected_volume is None or identity.backup_identity is None
                  or identity.backup_identity != expected_volume):
                backup_reasons.append("backup volume identity changed or is unknown")
            reasons.extend(source_reasons)
            reasons.extend(backup_reasons)
            reasons.extend(identity.messages)
            operations = plan["operations"]
            stale_reasons: dict[str, list[str]] = {}
            for operation in operations:
                side_reasons = list(reasons)
                if operation["stale"]:
                    existing_reason = (operation["stale_reason"]
                                       or "already marked STALE")
                    side_reasons.append(existing_reason)
                    reasons.append(existing_reason)
                if side_reasons:
                    stale_reasons[operation["id"]] = side_reasons
            store.mark_operations_stale(plan_id, stale_reasons)
            stale_ids = tuple(sorted(stale_reasons))
            fresh = not reasons and not stale_ids
            return FreshnessResult(fresh, tuple(dict.fromkeys(reasons)), stale_ids)

    def approve(self, plan_id: str, plan_version: int,
                operation_ids: list[str], confirm_deletions: bool = False) -> str:
        identity = self.identity_status(plan_id)
        freshness = self.validate_freshness(plan_id, identity)
        if not freshness.fresh:
            raise ApprovalBlocked(
                "approval blocked because this plan is stale or identity could not "
                "be verified: " + "; ".join(freshness.reasons))
        with self._store() as store:
            plan = store.get_plan(plan_id)
            if int(plan["version"]) != plan_version:
                raise ApprovalBlocked("plan version changed; reload before approval")
            selected = set(operation_ids)
            operations = {item["id"]: item for item in plan["operations"]}
            if not selected or not selected.issubset(operations):
                raise ApprovalBlocked("select one or more operations from this plan")
            if any(operations[item]["stale"] for item in selected):
                raise ApprovalBlocked("stale operations cannot be approved")
            deletions = [item for item in selected
                         if operations[item]["action"] == Action.QUARANTINE_DELETE.value]
            if deletions and not confirm_deletions:
                raise ApprovalBlocked(
                    "deletion proposals require a separate explicit confirmation")
            return store.record_approval(
                plan_id, plan_version, sorted(selected),
                identity.source_serial, identity.backup_identity)

    def approval_summary(self, plan_id: str, operation_ids: list[str]) -> dict[str, dict]:
        plan = self.get_plan(plan_id)
        selected = set(operation_ids)
        summary: dict[str, dict] = {}
        for operation in plan["operations"]:
            if operation["id"] not in selected:
                continue
            row = summary.setdefault(
                operation["action"], {"count": 0, "bytes": 0})
            row["count"] += 1
            row["bytes"] += int(operation["size"] or 0)
        return summary

    def export_reports(self, plan_id: str, report_folder: str | Path) -> tuple[Path, Path]:
        folder = Path(report_folder)
        self.validate_report_folder(str(folder))
        json_path = folder / f"plan-{plan_id}.json"
        csv_path = folder / f"plan-{plan_id}.csv"
        plan_data = self.get_plan(plan_id)
        source_meta = self._inventory_meta(plan_data["source_inventory_id"])
        backup_meta = self._inventory_meta(plan_data["backup_inventory_id"])
        roots = [Path(source_meta["root"]), Path(backup_meta["root"])]
        for path in (json_path, csv_path):
            _validate_json_out(str(path), roots)
            resolved = path.resolve()
            db_dir = (self.database_path.parent if self.database_path
                      else default_database_path().parent).resolve()
            if (resolved == db_dir or resolved in db_dir.parents
                    or db_dir in resolved.parents):
                raise UnsafePath(
                    f"report output overlaps the PlaylistSync database location: {db_dir}")
        source = self._load_inventory(plan_data["source_inventory_id"])
        backup = self._load_inventory(plan_data["backup_inventory_id"])
        operations = [
            PlannedOperation(
                id=item["id"], classification=item["classification"],
                action=item["action"], source_path=item["source_path"],
                backup_path=item["backup_path"], size=item["size"],
                verification=item["verification"], reason=item["reason"],
                approved=bool(item["approved"]),
                source_mtime=item["source_mtime"],
                backup_mtime=item["backup_mtime"],
                source_size=item["source_size"],
                backup_size=item["backup_size"],
                source_sha256=item["source_sha256"],
                backup_sha256=item["backup_sha256"])
            for item in plan_data["operations"]
        ]
        plan = ChangePlan(
            id=plan_data["id"], version=int(plan_data["version"]),
            source_inventory_id=plan_data["source_inventory_id"],
            backup_inventory_id=plan_data["backup_inventory_id"],
            session_id=plan_data["session_id"], created_at=plan_data["created_at"],
            status=plan_data["status"], hashing_mode=plan_data["hashing_mode"],
            source_root=Path(source_meta["root"]).name,
            backup_root=Path(backup_meta["root"]).name,
            source_status=source_meta["status"], backup_status=backup_meta["status"],
            source_files=int(source_meta["file_count"]),
            source_directories=int(source_meta["directory_count"]),
            source_total_bytes=int(source_meta["total_bytes"]),
            backup_files=int(backup_meta["file_count"]),
            backup_directories=int(backup_meta["directory_count"]),
            backup_total_bytes=int(backup_meta["total_bytes"]),
            operations=operations, warnings=plan_data["warnings"],
            estimated_copy_bytes=int(plan_data["estimated_copy_bytes"]),
            deletion_count=int(plan_data["deletion_count"]),
            circuit_breaker_tripped=bool(plan_data["circuit_breaker_tripped"]),
            adoption_mode=bool(plan_data["adoption_mode"]))
        with self._store() as store:
            protected = store.protected_folders()
            approvals = [
                {
                    "id": row["id"],
                    "plan_version": row["plan_version"],
                    "operation_ids": json.loads(row["operation_ids_json"]),
                    "created_at": row["created_at"],
                }
                for row in store.connection.execute(
                    """SELECT id, plan_version, operation_ids_json, created_at
                    FROM plan_approvals WHERE plan_id = ? ORDER BY created_at""",
                    (plan_id,))
            ]
        details = protected_folder_summary(protected, source, backup)
        report = plan_report(
            plan, analyze_inventory_difference(source, backup), source, backup,
            {**asdict(details), "configured_names_repr": [ascii(n) for n in protected]})
        report["content_policy"] = "No audio content is included."
        report["approval_records"] = approvals
        stale_operations = {
            item["id"]: {
                "stale": bool(item["stale"]),
                "stale_reason": item["stale_reason"],
            }
            for item in plan_data["operations"]
        }
        for operation in report["operations"]:
            operation.update(stale_operations[operation["id"]])
        write_json(json_path, report)
        write_csv(json_path.with_suffix(".csv"), plan,
                  {**asdict(details), "configured_names_repr": [ascii(n) for n in protected]},
                  stale_operations)
        return json_path, csv_path

    def validate_report_folder(self, report_folder: str,
                               source_root: str | None = None,
                               backup_root: str | None = None) -> None:
        if not report_folder.strip():
            raise UnsafePath("report folder cannot be empty")
        source_root = source_root or self.source_root
        backup_root = backup_root or self.backup_root
        candidate = Path(report_folder) / "path-validation.json"
        _validate_json_out(str(candidate), [Path(source_root), Path(backup_root)])
        resolved = candidate.resolve()
        db_dir = (self.database_path.parent if self.database_path
                  else default_database_path().parent).resolve()
        if (resolved == db_dir or resolved in db_dir.parents
                or db_dir in resolved.parents):
            raise UnsafePath(
                f"report output overlaps the PlaylistSync database location: {db_dir}")

    def _load_inventory(self, inventory_id: str) -> Inventory:
        with self._store() as store:
            return store.load_inventory(inventory_id, require_complete=False)
