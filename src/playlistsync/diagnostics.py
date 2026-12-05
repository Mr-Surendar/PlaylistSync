"""Read-only diagnostic CLI.

    python -m playlistsync.diagnostics adb-devices
    python -m playlistsync.diagnostics adb-scan --serial XXXX --root "/storage/XXXX-XXXX/My Playlist" [--verify-sample]
    python -m playlistsync.diagnostics dest-scan --root "G:\\My Playlist"
    python -m playlistsync.diagnostics mtp-list        (Windows only)

Nothing here writes to the phone or to the backup. The only file written is
the optional --json-out report, which you point at a folder outside both.
Commands that will run on the phone are printed before they run.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import time
from dataclasses import asdict
from pathlib import Path

from . import __version__
from .dest.readonly_fs import ReadOnlyDestination
from .errors import PlaylistSyncError, UnsafePath
from .models import Inventory
from .source.adb import AdbSourceAdapter

_BACKUP_ROOT = Path(r"G:\My Playlist")


def _summarise(inv: Inventory) -> dict:
    return {
        "status": inv.status.value,
        "files": len(inv.files),
        "directories": len(inv.entries) - len(inv.files),
        "total_bytes": inv.total_bytes,
        "duration_s": round(inv.duration_s, 2),
        "files_per_s": round(len(inv.files) / inv.duration_s, 1)
        if inv.duration_s else None,
        "errors": inv.errors[:50], "error_count": len(inv.errors),
        "warnings": inv.warnings[:50], "warning_count": len(inv.warnings),
        "can_support_deletions": inv.can_support_deletions,
        "files_without_mtime": sum(1 for f in inv.files if f.mtime is None),
    }


def _paths_overlap(path: Path, protected_root: Path) -> bool:
    return (
        path == protected_root
        or path in protected_root.parents
        or protected_root in path.parents
    )


def _validate_json_out(json_out: str | None,
                       protected_roots: list[Path]) -> None:
    if not json_out:
        return
    try:
        output = Path(json_out).resolve()
        roots = [root.resolve() for root in protected_roots]
    except (OSError, RuntimeError) as exc:
        raise UnsafePath(
            f"cannot safely resolve diagnostic report path: {exc}") from exc
    for root in roots:
        if _paths_overlap(output, root):
            raise UnsafePath(
                f"diagnostic report path overlaps protected location: {root}")


def _emit(report: dict, json_out: str | None,
          protected_roots: list[Path]) -> None:
    _validate_json_out(json_out, protected_roots)
    print(json.dumps(report, indent=2, ensure_ascii=False))
    if json_out:
        Path(json_out).write_text(
            json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"\nreport written to {json_out}", file=sys.stderr)


def cmd_adb_devices(a: argparse.Namespace) -> int:
    print(f"[will run] {a.adb} devices -l", file=sys.stderr)
    ad = AdbSourceAdapter("-", "/", adb_path=a.adb)
    devs = ad.discover()
    _emit({"tool": __version__, "devices": [asdict(d) for d in devs],
           "hint": "state 'unauthorized' means: accept the RSA prompt on the phone"
           if any(d.state == "unauthorized" for d in devs) else ""}, a.json_out,
          a.protected_roots)
    return 0 if any(d.usable for d in devs) else 2


def cmd_adb_scan(a: argparse.Namespace) -> int:
    ad = AdbSourceAdapter(a.serial, a.root, adb_path=a.adb)
    print("[will run on device, read-only]\n"
          "  command -v find stat sha256sum cat\n"
          "  find <root> -exec stat -c '%F|%s|%Y|%n' {} +", file=sys.stderr)
    if not ad.is_connected():
        print("device not connected/authorized", file=sys.stderr)
        return 2
    caps = ad.probe()
    inv = ad.enumerate(progress=lambda n: print(f"  ...{n} entries",
                                                file=sys.stderr, end="\r"))
    report: dict = {"tool": __version__, "transport": "adb",
                    "capabilities": asdict(caps), "inventory": _summarise(inv)}
    if a.verify_sample and inv.files:
        sample = min(inv.files, key=lambda f: f.size or 0)
        sample = next((f for f in sorted(inv.files, key=lambda f: f.size or 0)
                       if (f.size or 0) > 0), sample)
        print(f"[will run] cat + sha256sum on 1 file ({sample.size} bytes)",
              file=sys.stderr)
        t0 = time.monotonic()
        h = hashlib.sha256()
        for chunk in ad.open_read(sample.rel_path):
            h.update(chunk)
        res = {"streamed_sha256": h.hexdigest(),
               "stream_s": round(time.monotonic() - t0, 2)}
        try:
            remote = ad.source_hash(sample.rel_path)
            res["device_sha256"] = remote
            res["match"] = remote == res["streamed_sha256"]
        except PlaylistSyncError as exc:
            res["device_hash_error"] = str(exc)
        report["sample_verification"] = res  # path deliberately omitted
    _emit(report, a.json_out, a.protected_roots)
    return 0


def cmd_dest_scan(a: argparse.Namespace) -> int:
    dest = ReadOnlyDestination(a.root)
    status = dest.validate()
    inv = dest.enumerate()
    _emit({"tool": __version__, "destination": asdict(status),
           "inventory": _summarise(inv)}, a.json_out, a.protected_roots)
    return 0 if status.ok else 2


def cmd_mtp_list(a: argparse.Namespace) -> int:
    if sys.platform != "win32":
        print("mtp-list only works on Windows", file=sys.stderr)
        return 2
    argv = ["powershell", "-NoProfile", "-Command",
            "Get-PnpDevice -Class WPD | Select-Object FriendlyName,Status,"
            "InstanceId | ConvertTo-Json"]
    print(f"[will run] {' '.join(argv)}", file=sys.stderr)
    out = subprocess.run(argv, capture_output=True, text=True, timeout=30)
    _emit({"tool": __version__, "raw": out.stdout.strip() or out.stderr.strip(),
           "note": "Device presence only. MTP enumeration/transfer is NOT "
                   "evaluated yet (see TRANSPORT_EVALUATION.md)."}, a.json_out,
          a.protected_roots)
    return out.returncode


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="playlistsync.diagnostics",
                                description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--adb", default="adb")
    p.add_argument("--json-out")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("adb-devices").set_defaults(fn=cmd_adb_devices)
    s = sub.add_parser("adb-scan")
    s.add_argument("--serial", required=True)
    s.add_argument("--root", required=True)
    s.add_argument("--verify-sample", action="store_true")
    s.set_defaults(fn=cmd_adb_scan)
    d = sub.add_parser("dest-scan")
    d.add_argument("--root", required=True)
    d.set_defaults(fn=cmd_dest_scan)
    sub.add_parser("mtp-list").set_defaults(fn=cmd_mtp_list)
    a = p.parse_args(argv)
    try:
        protected_roots = [_BACKUP_ROOT] if os.name == "nt" else []
        if a.cmd in {"adb-scan", "dest-scan"}:
            protected_roots.append(Path(a.root))
        a.protected_roots = protected_roots
        _validate_json_out(a.json_out, protected_roots)
        return a.fn(a)
    except PlaylistSyncError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
