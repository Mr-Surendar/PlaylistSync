"""Targeted, read-only verification of uncertain files in a saved plan."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
from typing import Callable

from .dest.readonly_fs import ReadOnlyDestination, volume_identity
from .errors import DestinationError, DeviceDisconnected
from .models import InventoryStatus
from .paths import safe_join, validate_relative
from .source.base import CHUNK_SIZE, SourceAdapter
from .store import InventoryStore, StoreError

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def _local_sha256(path: Path, expected_size: int, expected_mtime: int) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        before = os.fstat(stream.fileno())
        if (before.st_size != expected_size
                or int(before.st_mtime) != expected_mtime):
            raise StoreError(f"backup metadata changed before hashing: {path.name}")
        while chunk := stream.read(CHUNK_SIZE):
            digest.update(chunk)
        after = os.fstat(stream.fileno())
    if (after.st_size != expected_size
            or int(after.st_mtime) != expected_mtime):
        raise StoreError(f"backup metadata changed while hashing: {path.name}")
    return digest.hexdigest()


def verify_unverified_plan(
    store: InventoryStore,
    plan_id: str,
    source: SourceAdapter,
    destination_root: str | Path,
    *,
    expected_serial: str,
    expected_volume_identity: str,
    readonly_factory: Callable[..., ReadOnlyDestination] = ReadOnlyDestination,
    volume_identity_provider: Callable[[Path], str | None] = volume_identity,
) -> dict:
    """Hash only common UNVERIFIED plan paths and cache matching digests."""
    plan = store.get_plan(plan_id)
    source_meta = store.inventory_metadata(plan["source_inventory_id"])
    destination_meta = store.inventory_metadata(plan["backup_inventory_id"])
    root = Path(destination_root).expanduser().resolve(strict=False)
    if source_meta["root"] != getattr(source, "root", source_meta["root"]):
        raise StoreError("source adapter root differs from the saved plan")
    if Path(destination_meta["root"]).resolve(strict=False) != root:
        raise StoreError("destination root differs from the saved plan")
    source_row = store.connection.execute(
        "SELECT serial FROM source_inventory WHERE inventory_id = ?",
        (plan["source_inventory_id"],)).fetchone()
    volume_row = store.connection.execute(
        "SELECT volume_identity FROM backup_inventory WHERE inventory_id = ?",
        (plan["backup_inventory_id"],)).fetchone()
    if source_row is None or source_row["serial"] != expected_serial:
        raise StoreError("saved plan does not belong to the configured phone")
    if (volume_row is None
            or volume_row["volume_identity"] != expected_volume_identity):
        raise DestinationError("saved plan has a different destination identity")
    if (store.latest_complete_inventory_id("source", source_meta["root"])
            != plan["source_inventory_id"]
            or store.latest_complete_inventory_id(
                "backup", destination_meta["root"])
            != plan["backup_inventory_id"]):
        raise StoreError("saved plan inventories are no longer the latest COMPLETE scans")

    source_inventory = store.load_inventory(plan["source_inventory_id"])
    destination_inventory = store.load_inventory(plan["backup_inventory_id"])
    source_entries = {entry.rel_path: entry for entry in source_inventory.files}
    destination_entries = {
        entry.rel_path: entry for entry in destination_inventory.files}
    operations = [
        operation for operation in plan["operations"]
        if operation["action"] == "REQUIRES_REVIEW"
        and operation["classification"] == "UNVERIFIED"
        and operation["source_path"]
        and operation["source_path"] == operation["backup_path"]
    ]
    if not operations:
        raise StoreError("the saved plan has no common UNVERIFIED files to verify")
    if len(operations) > 50:
        raise StoreError("targeted baseline verification is capped at 50 files")
    total_bytes = sum(
        int(source_entries[str(operation["source_path"])].size or 0)
        for operation in operations)
    if total_bytes > 10_000_000_000:
        raise StoreError(
            "targeted baseline verification exceeds the 10 GB safety cap")

    devices = source.discover()
    device = next(
        (item for item in devices if item.identifier == expected_serial), None)
    if device is None or not device.usable or not source.is_connected():
        raise DeviceDisconnected(
            f"phone {expected_serial!r} is not connected and authorized")
    capabilities = source.probe()
    if not capabilities.source_side_hash:
        raise StoreError("device-side sha256sum is unavailable")

    readonly = readonly_factory(
        root, forbidden_roots=[Path(source_meta["root"]), store.path.parent],
        expected_volume_identity=expected_volume_identity)
    status = readonly.validate()
    measured_identity = volume_identity_provider(root)
    if (not status.ok or status.volume_identity != expected_volume_identity
            or measured_identity != expected_volume_identity):
        details = "; ".join(status.problems) or (
            f"expected {expected_volume_identity}, found "
            f"{measured_identity or status.volume_identity or 'unavailable'}")
        raise DestinationError(f"destination identity could not be verified: {details}")

    results: list[dict] = []
    source_bytes = 0
    destination_bytes = 0
    for operation in operations:
        rel_path = validate_relative(str(operation["source_path"]))
        source_entry = source_entries.get(rel_path)
        destination_entry = destination_entries.get(rel_path)
        if source_entry is None or destination_entry is None:
            raise StoreError(f"saved inventory is missing {rel_path}")
        if (source_entry.size is None or source_entry.mtime is None
                or destination_entry.size is None
                or destination_entry.mtime is None):
            raise StoreError(f"saved metadata is incomplete for {rel_path}")

        before_source = source.stat(rel_path)
        if (before_source.size != source_entry.size
                or before_source.mtime != source_entry.mtime):
            raise StoreError(f"phone metadata changed since plan: {rel_path}")
        source_digest = source.source_hash(rel_path)
        after_source = source.stat(rel_path)
        if (after_source.size != source_entry.size
                or after_source.mtime != source_entry.mtime):
            raise StoreError(f"phone metadata changed while hashing: {rel_path}")
        if not _SHA256_RE.fullmatch(source_digest):
            raise StoreError(f"device returned an invalid SHA-256 for {rel_path}")

        candidate = safe_join(root, rel_path)
        current = root
        for component in rel_path.split("/"):
            current = current / component
            if current.is_symlink():
                raise DestinationError(
                    f"symlink encountered during targeted verification: {rel_path}")
        before_destination = candidate.stat()
        if (not candidate.is_file()
                or before_destination.st_size != destination_entry.size
                or int(before_destination.st_mtime) != destination_entry.mtime):
            raise StoreError(f"backup metadata changed since plan: {rel_path}")
        destination_digest = _local_sha256(
            candidate, destination_entry.size, destination_entry.mtime)
        matches = source_digest == destination_digest
        results.append({
            "rel_path": rel_path,
            "source_size": source_entry.size,
            "source_mtime": source_entry.mtime,
            "destination_size": destination_entry.size,
            "destination_mtime": destination_entry.mtime,
            "sha256": source_digest if matches else None,
            "matches": matches,
        })
        source_bytes += source_entry.size
        destination_bytes += destination_entry.size

    if not source.is_connected():
        raise DeviceDisconnected("phone disconnected before verification completed")
    final_status = readonly.validate()
    if (not final_status.ok
            or final_status.volume_identity != expected_volume_identity
            or volume_identity_provider(root) != expected_volume_identity):
        raise DestinationError("destination identity changed during verification")

    store.record_targeted_baseline_verification(
        plan_id, plan["source_inventory_id"], plan["backup_inventory_id"], results)
    matches = sum(bool(result["matches"]) for result in results)
    return {
        "plan_id": plan_id,
        "files_checked": len(results),
        "files_matched": matches,
        "files_mismatched": len(results) - matches,
        "mismatches": [
            result["rel_path"] for result in results if not result["matches"]],
        "source_bytes_hashed_on_device": source_bytes,
        "destination_bytes_hashed_locally": destination_bytes,
        "adb_content_bytes_transferred_to_host": 0,
    }
