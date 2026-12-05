"""Narrow, signed, one-run authorization for a future real-backup operation."""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .compare import Action, Classification
from .errors import DestinationError, UnsafePath
from .store import InventoryStore, StoreError
from .dest.writable_fs import REAL_BACKUP_ROOT

AUTHORIZATION_PHRASE = "APPLY TO REAL BACKUP"
AUTHORIZATION_LIFETIME_SECONDS = 30 * 60
MAX_COPY_COUNT = 50
MAX_COPY_BYTES = 10 * 1_000_000_000
MAX_REAL_CHANGE_COUNT = 50
MAX_REAL_CHANGE_BYTES = 10 * 1_000_000_000
MAX_SYNC_COUNT = 50
MAX_SYNC_BYTES = 10 * 1_000_000_000
REAL_CHANGE_ACTIONS = {
    Action.UPDATE_FILE.value,
    Action.QUARANTINE_DELETE.value,
}
SYNC_ACTIONS = {
    Action.COPY_NEW.value,
    Action.UPDATE_FILE.value,
    Action.QUARANTINE_DELETE.value,
}


def _resolved_root(value: str | Path) -> str:
    return str(Path(value).expanduser().resolve(strict=False))


@dataclass(frozen=True)
class RealBackupAuthorization:
    id: str
    plan_id: str
    plan_version: int
    operation_ids: tuple[str, ...]
    operation_count: int
    total_bytes: int
    plan_fingerprint: str
    backup_root: str
    volume_identity: str
    source_serial: str
    scope: str
    created_at: float
    expires_at: float
    signature: str
    status: str


def plan_fingerprint(plan: dict) -> str:
    snapshot = {key: value for key, value in plan.items()
                if key != "operations"}
    snapshot["operations"] = [
        {key: value for key, value in operation.items()
         if key != "approved"}
        for operation in sorted(
            plan["operations"], key=lambda item: str(item["id"]))
    ]
    encoded = json.dumps(
        snapshot, sort_keys=True, ensure_ascii=False,
        separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _copy_new_scope(plan: dict) -> tuple[tuple[str, ...], int]:
    copies = [
        operation for operation in plan["operations"]
        if operation["action"] == Action.COPY_NEW.value
    ]
    if any(operation["size"] is None or int(operation["size"]) < 0
           for operation in copies):
        raise StoreError("COPY_NEW operation has an invalid byte size")
    operation_ids = tuple(sorted(str(operation["id"]) for operation in copies))
    total_bytes = sum(int(operation["size"]) for operation in copies)
    if len(operation_ids) > MAX_COPY_COUNT:
        raise StoreError(
            f"COPY_NEW operation count exceeds the limit of {MAX_COPY_COUNT}")
    if total_bytes > MAX_COPY_BYTES:
        raise StoreError(
            f"COPY_NEW total exceeds the limit of {MAX_COPY_BYTES} bytes")
    return operation_ids, total_bytes


def _selected_scope(
    plan: dict, scope: str, operation_ids: list[str] | tuple[str, ...],
) -> tuple[tuple[str, ...], int]:
    if not operation_ids or len(operation_ids) != len(set(operation_ids)):
        raise StoreError("authorization requires a non-empty unique operation list")
    operations = {str(item["id"]): item for item in plan["operations"]}
    if not set(operation_ids).issubset(operations):
        raise StoreError("authorization contains an operation outside the plan")
    if scope == "COPY_NEW":
        for operation_id in operation_ids:
            operation = operations[operation_id]
            if (not operation["approved"]
                    or operation["action"] != Action.COPY_NEW.value
                    or operation["classification"]
                    == Classification.BACKUP_ONLY_AT_ADOPTION.value
                    or not operation["source_path"]
                    or operation["backup_path"]):
                raise StoreError(
                    f"operation {operation_id} is not an eligible COPY_NEW proposal")
        ids, total = _copy_new_scope(plan)
        if tuple(sorted(operation_ids)) != ids:
            raise StoreError("authorization must contain the exact COPY_NEW operation set")
        return ids, total
    if scope == "SYNC":
        if len(operation_ids) > MAX_SYNC_COUNT:
            raise StoreError(
                f"sync operation count exceeds the limit of {MAX_SYNC_COUNT}")
        total_bytes = 0
        for operation_id in operation_ids:
            operation = operations[operation_id]
            action = str(operation["action"])
            if (not operation["approved"]
                    or action not in SYNC_ACTIONS
                    or operation["classification"]
                    == Classification.BACKUP_ONLY_AT_ADOPTION.value):
                raise StoreError(
                    f"operation {operation_id} is not an eligible sync proposal")
            if action == Action.COPY_NEW.value:
                if not operation["source_path"] or operation["backup_path"]:
                    raise StoreError(
                        f"COPY_NEW operation {operation_id} has unsafe paths")
                size = operation["size"]
            elif action == Action.UPDATE_FILE.value:
                if (not operation["source_path"] or not operation["backup_path"]
                        or operation["source_path"] != operation["backup_path"]):
                    raise StoreError(
                        f"UPDATE_FILE operation {operation_id} has unsafe paths")
                size = operation["source_size"]
                if size is None:
                    size = operation["size"]
            else:
                if operation["source_path"] or not operation["backup_path"]:
                    raise StoreError(
                        f"QUARANTINE_DELETE operation {operation_id} has unsafe paths")
                size = operation["backup_size"]
                if size is None:
                    size = operation["size"]
            if size is None or int(size) < 0:
                raise StoreError(
                    f"sync operation {operation_id} has an invalid byte size")
            total_bytes += int(size)
        if total_bytes > MAX_SYNC_BYTES:
            raise StoreError(
                f"sync total exceeds the limit of {MAX_SYNC_BYTES} bytes")
        return tuple(sorted(operation_ids)), total_bytes
    if scope != "UPDATE_QUARANTINE":
        raise StoreError(f"unsupported real-backup authorization scope: {scope}")
    if len(operation_ids) > MAX_REAL_CHANGE_COUNT:
        raise StoreError(
            f"real-change operation count exceeds the limit of "
            f"{MAX_REAL_CHANGE_COUNT}")

    total_bytes = 0
    for operation_id in operation_ids:
        operation = operations[operation_id]
        action = str(operation["action"])
        if (not operation["approved"]
                or action not in REAL_CHANGE_ACTIONS
                or operation["classification"]
                == Classification.BACKUP_ONLY_AT_ADOPTION.value):
            raise StoreError(
                f"operation {operation_id} is not an eligible real-change proposal")
        if action == Action.UPDATE_FILE.value:
            if (not operation["source_path"] or not operation["backup_path"]
                    or operation["source_path"] != operation["backup_path"]):
                raise StoreError(
                    f"UPDATE_FILE operation {operation_id} has unsafe paths")
            size = operation["source_size"]
            if size is None:
                size = operation["size"]
        else:
            if operation["source_path"] or not operation["backup_path"]:
                raise StoreError(
                    f"QUARANTINE_DELETE operation {operation_id} has unsafe paths")
            size = operation["backup_size"]
            if size is None:
                size = operation["size"]
        if size is None or int(size) < 0:
            raise StoreError(
                f"real-change operation {operation_id} has an invalid byte size")
        total_bytes += int(size)
    if total_bytes > MAX_REAL_CHANGE_BYTES:
        raise StoreError(
            f"real-change total exceeds the limit of {MAX_REAL_CHANGE_BYTES} bytes")
    return tuple(sorted(operation_ids)), total_bytes


class RealBackupAuthorizationManager:
    """Create and consume a process-signed, one-use real-backup authorization."""

    authorization_scope = "COPY_NEW"

    def __init__(
        self,
        store: InventoryStore,
        *,
        signing_key: bytes | None = None,
        real_backup_root: str | Path = REAL_BACKUP_ROOT,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.store = store
        self._signing_key = signing_key or secrets.token_bytes(32)
        if len(self._signing_key) < 32:
            raise ValueError("real-backup signing key must be at least 32 bytes")
        self.real_backup_root = _resolved_root(real_backup_root)
        self.clock = clock

    def create(
        self,
        *,
        plan_id: str,
        plan_version: int,
        operation_ids: list[str],
        volume_identity: str,
        input_fn: Callable[[str], str] | None = None,
        expected_plan_fingerprint: str | None = None,
    ) -> RealBackupAuthorization:
        reader = input_fn or input
        typed_plan_id = reader(
            f"Type the exact plan ID to authorize ({plan_id}): ")
        typed_phrase = reader(
            f"Type exactly {AUTHORIZATION_PHRASE!r}: ")
        if typed_plan_id != plan_id:
            raise StoreError("typed plan ID does not exactly match the requested plan")
        if typed_phrase != AUTHORIZATION_PHRASE:
            raise StoreError("real-backup authorization phrase does not match exactly")
        plan = self.store.get_plan(plan_id)
        if int(plan["version"]) != plan_version:
            raise StoreError("plan version changed; real-backup authorization blocked")
        current_fingerprint = plan_fingerprint(plan)
        if (expected_plan_fingerprint is not None
                and current_fingerprint != expected_plan_fingerprint):
            raise StoreError(
                "plan changed after the summary; real-backup authorization blocked")
        if plan["status"] == "REQUIRES_REVIEW" or plan["circuit_breaker_tripped"]:
            raise StoreError("plan requires review; real-backup authorization blocked")
        source_meta = self.store.inventory_metadata(plan["source_inventory_id"])
        backup_meta = self.store.inventory_metadata(plan["backup_inventory_id"])
        backup_root = _resolved_root(backup_meta["root"])
        if backup_root != self.real_backup_root:
            raise UnsafePath("authorization is only available for the configured real-backup root")
        if self.store.latest_complete_inventory_id(
            "source", source_meta["root"]
        ) != plan["source_inventory_id"]:
            raise StoreError("source inventory is stale; authorization blocked")
        if self.store.latest_complete_inventory_id(
            "backup", backup_meta["root"]
        ) != plan["backup_inventory_id"]:
            raise StoreError("backup inventory is stale; authorization blocked")
        source_row = self.store.connection.execute(
            "SELECT serial FROM source_inventory WHERE inventory_id = ?",
            (plan["source_inventory_id"],),
        ).fetchone()
        backup_row = self.store.connection.execute(
            "SELECT volume_identity FROM backup_inventory WHERE inventory_id = ?",
            (plan["backup_inventory_id"],),
        ).fetchone()
        if source_row is None or not source_row["serial"]:
            raise StoreError("plan has no recorded source device serial")
        if (backup_row is None or not backup_row["volume_identity"]
                or backup_row["volume_identity"] != volume_identity):
            raise DestinationError("destination volume identity differs from the plan")

        operation_ids, total_bytes = _selected_scope(
            plan, self.authorization_scope, operation_ids)

        now = self.clock()
        authorization_id = str(uuid.uuid4())
        payload = {
            "id": authorization_id,
            "plan_id": plan_id,
            "plan_version": plan_version,
            "operation_ids": sorted(operation_ids),
            "operation_count": len(operation_ids),
            "total_bytes": total_bytes,
            "plan_fingerprint": current_fingerprint,
            "backup_root": backup_root,
            "volume_identity": volume_identity,
            "source_serial": str(source_row["serial"]),
            "scope": self.authorization_scope,
            "created_at": now,
            "expires_at": now + AUTHORIZATION_LIFETIME_SECONDS,
        }
        signature = self._sign(payload)
        self.store.create_real_backup_authorization({
            **payload,
            "signature": signature,
        })
        return RealBackupAuthorization(
            id=authorization_id, plan_id=plan_id, plan_version=plan_version,
            operation_ids=tuple(payload["operation_ids"]),
            operation_count=payload["operation_count"],
            total_bytes=payload["total_bytes"],
            plan_fingerprint=payload["plan_fingerprint"],
            backup_root=backup_root, volume_identity=volume_identity,
            source_serial=payload["source_serial"], scope=payload["scope"],
            created_at=now,
            expires_at=payload["expires_at"], signature=signature,
            status="ISSUED")

    def load(self, authorization_id: str) -> RealBackupAuthorization:
        row = self.store.get_real_backup_authorization(authorization_id)
        return RealBackupAuthorization(
            id=str(row["id"]), plan_id=str(row["plan_id"]),
            plan_version=int(row["plan_version"]),
            operation_ids=tuple(row["operation_ids"]),
            operation_count=int(row["operation_count"]),
            total_bytes=int(row["total_bytes"]),
            plan_fingerprint=str(row["plan_fingerprint"]),
            backup_root=str(row["backup_root"]),
            volume_identity=str(row["volume_identity"]),
            source_serial=str(row["source_serial"]),
            scope=str(row["scope"]),
            created_at=float(row["created_at"]),
            expires_at=float(row["expires_at"]),
            signature=str(row["signature"]), status=str(row["status"]))

    def verify_signature(self, authorization: RealBackupAuthorization) -> bool:
        expected = self._sign(self._payload(authorization))
        return hmac.compare_digest(expected, authorization.signature)

    def consume(
        self,
        authorization_id: str,
        *,
        plan_id: str,
        plan_version: int,
        operation_ids: list[str],
        backup_root: str | Path,
        volume_identity: str,
        source_serial: str,
    ) -> RealBackupAuthorization:
        authorization = self.load(authorization_id)
        if not self.verify_signature(authorization):
            raise StoreError("real-backup authorization signature is invalid")
        if authorization.expires_at <= self.clock():
            self._expire(authorization, "30-minute authorization lifetime elapsed")
            raise StoreError("real-backup authorization has expired")
        exact_request = (
            authorization.plan_id == plan_id
            and authorization.plan_version == plan_version
            and authorization.operation_ids == tuple(sorted(operation_ids))
            and authorization.operation_count == len(operation_ids)
            and authorization.backup_root == _resolved_root(backup_root)
            and authorization.volume_identity == volume_identity
            and authorization.source_serial == source_serial
            and authorization.scope == self.authorization_scope
        )
        if not exact_request:
            raise StoreError("real-backup authorization does not match this execution")
        plan = self.store.get_plan(plan_id)
        current_fingerprint = plan_fingerprint(plan)
        if (int(plan["version"]) != plan_version
                or authorization.plan_fingerprint != current_fingerprint):
            raise StoreError(
                "plan changed after authorization; real-backup execution blocked")
        current_ids, current_total_bytes = _selected_scope(
            plan, authorization.scope, authorization.operation_ids)
        if (authorization.operation_ids != current_ids
                or authorization.operation_count != len(current_ids)
                or authorization.total_bytes != current_total_bytes):
            raise StoreError(
                "plan changed after authorization; real-backup execution blocked")
        self.store.transition_real_backup_authorization(
            authorization.id, "ISSUED", "USED", "USED",
            {"plan_id": plan_id, "plan_version": plan_version,
             "operation_ids": list(authorization.operation_ids),
             "operation_count": authorization.operation_count,
             "total_bytes": authorization.total_bytes})
        return authorization

    def writer_is_authorized(
        self, authorization: RealBackupAuthorization,
        root: str | Path, volume_identity: str,
    ) -> bool:
        try:
            current = self.load(authorization.id)
            plan = self.store.get_plan(authorization.plan_id)
            operation_ids, total_bytes = _selected_scope(
                plan, authorization.scope, authorization.operation_ids)
            current_fingerprint = plan_fingerprint(plan)
        except StoreError:
            return False
        if not self.verify_signature(authorization):
            return False
        return (
            current.signature == authorization.signature
            and current.plan_id == authorization.plan_id
            and current.plan_version == authorization.plan_version
            and current.scope == authorization.scope == self.authorization_scope
            and current.operation_ids == authorization.operation_ids
            and current.operation_count == len(operation_ids)
            and current.total_bytes == total_bytes
            and current.plan_fingerprint == current_fingerprint
            and operation_ids == authorization.operation_ids
            and current.status == "USED"
            and current.expires_at > self.clock()
            and current.backup_root == _resolved_root(root)
            and current.backup_root == self.real_backup_root
            and current.volume_identity == volume_identity
        )

    def finish(self, authorization: RealBackupAuthorization,
               outcome: str) -> None:
        self.store.transition_real_backup_authorization(
            authorization.id, "USED", "EXPIRED", "EXPIRED",
            {"reason": "single execution consumed",
             "execution_outcome": outcome})

    def expire_if_needed(self, authorization_id: str) -> bool:
        authorization = self.load(authorization_id)
        row = self.store.get_real_backup_authorization(authorization_id)
        if row["status"] == "ISSUED" and authorization.expires_at <= self.clock():
            self._expire(authorization, "30-minute authorization lifetime elapsed")
            return True
        return False

    def expire(self, authorization_id: str, reason: str) -> None:
        """Close an issued authorization when setup fails before consumption."""
        authorization = self.load(authorization_id)
        if authorization.status == "ISSUED":
            self.store.transition_real_backup_authorization(
                authorization.id, "ISSUED", "EXPIRED", "EXPIRED",
                {"reason": reason})

    def events(self, authorization_id: str) -> list[dict]:
        return self.store.real_backup_authorization_events(authorization_id)

    def _expire(self, authorization: RealBackupAuthorization, reason: str) -> None:
        self.store.transition_real_backup_authorization(
            authorization.id, "ISSUED", "EXPIRED", "EXPIRED",
            {"reason": reason})

    def _sign(self, payload: dict) -> str:
        message = json.dumps(
            payload, sort_keys=True, ensure_ascii=False,
            separators=(",", ":")).encode("utf-8")
        return hmac.new(self._signing_key, message, hashlib.sha256).hexdigest()

    @staticmethod
    def _payload(authorization: RealBackupAuthorization) -> dict:
        return {
            "id": authorization.id,
            "plan_id": authorization.plan_id,
            "plan_version": authorization.plan_version,
            "operation_ids": list(authorization.operation_ids),
            "operation_count": authorization.operation_count,
            "total_bytes": authorization.total_bytes,
            "plan_fingerprint": authorization.plan_fingerprint,
            "backup_root": authorization.backup_root,
            "volume_identity": authorization.volume_identity,
            "source_serial": authorization.source_serial,
            "scope": authorization.scope,
            "created_at": authorization.created_at,
            "expires_at": authorization.expires_at,
        }


class RealChangeAuthorizationManager(RealBackupAuthorizationManager):
    """Separate authorization scope for selected UPDATE_FILE/QUARANTINE_DELETE."""

    authorization_scope = "UPDATE_QUARANTINE"


class RealSyncAuthorizationManager(RealBackupAuthorizationManager):
    """Single-use scope for selected copies, updates, and quarantines."""

    authorization_scope = "SYNC"
