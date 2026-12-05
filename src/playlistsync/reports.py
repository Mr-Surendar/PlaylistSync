"""Metadata-only human, JSON, and CSV preview reports."""
from __future__ import annotations

import csv
import json
from dataclasses import asdict
from pathlib import Path
from typing import TextIO

from . import __version__
from .compare import ChangePlan, DifferenceAnalysis
from .models import Inventory


def plan_report(plan: ChangePlan, analysis: DifferenceAnalysis | None = None,
                source: Inventory | None = None,
                backup: Inventory | None = None,
                protected_folders: dict | None = None) -> dict:
    report = {
        "app_version": __version__,
        "session_id": plan.session_id,
        "plan_id": plan.id,
        "plan_version": plan.version,
        "created_at": plan.created_at,
        "source_root": plan.source_root,
        "backup_root": plan.backup_root,
        "inventory_status": {
            "source": plan.source_status,
            "backup": plan.backup_status,
        },
        "inventories": {
            "source": {
                "files": plan.source_files,
                "directories": plan.source_directories,
                "total_bytes": plan.source_total_bytes,
            },
            "backup": {
                "files": plan.backup_files,
                "directories": plan.backup_directories,
                "total_bytes": plan.backup_total_bytes,
            },
        },
        "classification_counts": plan.classification_counts,
        "action_counts": plan.action_counts,
        "estimated_bytes_to_copy": plan.estimated_copy_bytes,
        "deletion_count": plan.deletion_count,
        "circuit_breaker": {
            "tripped": plan.circuit_breaker_tripped,
            "plan_status": plan.status,
        },
        "hashing_mode": plan.hashing_mode,
        "adoption_mode": plan.adoption_mode,
        "warnings": plan.warnings,
        "operations": [asdict(op) for op in plan.operations],
        "content_policy": "No audio content is included.",
    }
    if source is not None and backup is not None:
        report["inventory_errors"] = {
            "source": source.errors,
            "backup": backup.errors,
        }
        report["inventory_warnings"] = {
            "source": source.warnings,
            "backup": backup.warnings,
        }
    if analysis is not None:
        report["metadata_difference_analysis"] = asdict(analysis)
    if protected_folders is not None:
        report["protected_folders"] = protected_folders
    return report


def write_json(path: Path, report: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n",
                    encoding="utf-8")


def write_csv(path: Path, plan: ChangePlan,
              protected_folders: dict | None = None,
              stale_operations: dict[str, dict] | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8-sig") as stream:
        writer = csv.DictWriter(stream, fieldnames=[
            "record_type", "protected_folders_json", "operation_id", "classification", "action", "source_path",
            "backup_path", "size_bytes", "verification", "approved", "stale",
            "stale_reason", "reason",
        ])
        writer.writeheader()
        if protected_folders is not None:
            writer.writerow({
                "record_type": "protected_folders",
                "protected_folders_json": json.dumps(
                    protected_folders, ensure_ascii=False),
            })
        for op in plan.operations:
            writer.writerow({
                "record_type": "operation",
                "operation_id": op.id,
                "classification": op.classification,
                "action": op.action,
                "source_path": op.source_path or "",
                "backup_path": op.backup_path or "",
                "size_bytes": op.size if op.size is not None else "",
                "verification": op.verification,
                "approved": str(op.approved).lower(),
                "stale": str(bool(
                    (stale_operations or {}).get(op.id, {}).get("stale", False))).lower(),
                "stale_reason": (stale_operations or {}).get(op.id, {}).get(
                    "stale_reason", ""),
                "reason": op.reason,
            })


def summary_text(plan: ChangePlan) -> str:
    return (
        f"PlaylistSync plan {plan.id} v{plan.version}: {plan.status}\n"
        f"Source: {plan.source_files} files / {plan.source_total_bytes} bytes "
        f"({plan.source_status})\n"
        f"Backup: {plan.backup_files} files / {plan.backup_total_bytes} bytes "
        f"({plan.backup_status})\n"
        f"Proposals: {len(plan.operations)} rows; "
        f"{plan.deletion_count} unapproved deletion proposal(s); "
        f"{plan.estimated_copy_bytes} estimated bytes to copy.\n"
        f"Hash mode: {plan.hashing_mode}; adoption mode: {plan.adoption_mode}."
    )


def write_text(stream: TextIO, text: str) -> None:
    stream.write(text)
    stream.write("\n")
