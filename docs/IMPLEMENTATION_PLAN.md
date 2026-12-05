# Implementation plan

| Milestone | Scope | Status |
|---|---|---|
| 1 | Models, path safety, read-only ADB/source and destination adapters, diagnostics | **Complete; Windows tests and read-only scans completed** |
| 2 | SQLite snapshots/migrations, comparison proposals, adoption review, hashing modes, JSON/CSV and metadata analysis CLI | **Complete and accepted** |
| 2.1 | Protected-folder discrepancy check and targeted metadata/hash comparison | **Accepted; folder deletion confirmed by user; protected list remains empty/inactive** |
| 3 | PySide6 review UI, cancellable services, stale validation, SQLite-only approval workflow | **Implemented and accepted** |
| 4 | Approved-operation execution, durable journal/recovery inspection, retained quarantine, synthetic-only demo UI | **Implemented and tested only on synthetic `tmp_path` data; real backup apply is denied** |
| 5 | Controlled real-device integration beyond read-only scanning | **Not started; requires separate explicit approval** |
| 6 | PyInstaller packaging and clean-machine test | **Not started** |
| 7 | Optional Android journal | **Not started** |

## Dependencies and transport

Runtime UI dependency: PySide6. Development tests use pytest. ADB
Platform-Tools are external and are not bundled. ADB is the selected primary
transport based on measured results in `TRANSPORT_EVALUATION.md`. MTP remains
parked; PlaylistSync has no WPD file enumerator.

## Safety gates retained

* Source and backup scans persist observations only.
* SQLite is under `%APPDATA%\PlaylistSync`; observed snapshots never overwrite
  the last successful baseline.
* FAST compare is metadata-only. Content hashing is explicit and warned.
* Only a complete, error-free, non-empty source can authorize deletion
  proposals. Adoption holds backup-only items until a release is recorded.
* Proposals and approvals are records only in normal CLI/UI mode. The only
  execution path is the temporary synthetic demo.
* A disconnected phone or missing/changed backup prevents comparison approval;
  it is not interpreted as an empty inventory.
* The writer requires an explicit allowlist and denies `G:\My Playlist`, its
  current volume identity, drive roots, app-data/report/database locations,
  and paths outside the allowlist. There is no CLI apply command and the
  normal UI keeps execution disabled.
* Journal recovery inspects but never replays uncertain operations. The
  successful baseline advances only after every approved operation is
  content-verified. Quarantine is retained and never auto-purged.

## Verification limitations

Three symlink-dependent tests and one POSIX permission-mode case are skipped
on Windows; those behaviors are not verified on this machine. See `SAFETY.md`.

## Proposed Milestone 5 test procedure (not authorized)

1. Use a separate, clearly named test folder on a non-production test volume
   with synthetic audio-like files and an explicit allowlist.
2. Re-run the full suite and the recovery/rollback tests on that folder; record
   before/after snapshots and volume identity, and confirm the real backup
   denylist still blocks both `G:\My Playlist` and aliases of its volume.
3. Review the generated execution reports and retained quarantine manually.
4. Stop. Do not select or configure the real phone or `G:\My Playlist` until
   the user explicitly approves a separate real-data integration scope.
