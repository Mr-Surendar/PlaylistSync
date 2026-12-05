# PlaylistSync — Architecture

Status: Milestones 1-4 are implemented. Milestone 5C includes fixed-root
`real-copy`, `real-change`, and preferred combined `sync` commands. The
combined runner has synthetic tests only and has not been run against the
phone or G: in this implementation task. Phone writes remain unavailable.

## 1. Layers and dependency boundaries

```
app.py (PySide6 screens and workers)
   └── services.py ── source/adb.py ── models.py
          │           dest/readonly_fs.py
          ├────────── store.py (SQLite persistence)
          ├────────── compare.py (pure, proposal-only comparison)
          └────────── reports.py (JSON/CSV/human summary)
cli.py ────────────── the same read-only adapters and comparison services
execution.py ──────── SourceAdapter + dest/writable_fs.py + InventoryStore
real_copy.py / real_change.py / real_sync.py ── fixed-root authorized runners
baseline_verification.py ── targeted read-only verification of plan-listed files
```

`compare.py` imports only pure models/errors and standard-library logic. It has
no SQLite, ADB, filesystem, or GUI imports. Callers inject inventories,
baseline state, adoption review decisions, and an optional hashing provider.
The comparison engine remains proposal-only; the separate execution module
receives persisted plans and approvals.

## 2. Inventory and store

`Inventory` carries `COMPLETE`, `INCOMPLETE`, `CANCELLED`,
`SOURCE_DISCONNECTED`, or `ERROR`. Only complete snapshots can be comparison
inputs. The separate `can_support_deletions` gate also requires an error-free,
non-empty source.

`InventoryStore` places the database at
`%APPDATA%\PlaylistSync\playlistsync.sqlite3`. Migrations use
`PRAGMA user_version`; SQLite runs with WAL and foreign keys enabled. The
schema has separate source/backup snapshot metadata and entries, a
`baseline_files` table, review/configuration tables, stable plans, stale
operation markers, approval records bound to plan ID/version/operation IDs,
execution runs, per-operation staged baseline changes, and append-only
operation-journal events. Schema version 6 adds signed one-run real-backup
authorization records and their creation/use/expiry journal. Schema version 7
scopes successful baselines by source device identity, source root, destination
root, and destination volume identity. Legacy rows with a complete successful
execution-journal origin are migrated to that exact scope; rows without
verifiable origin are retained in `unscoped_baseline_files` and never used for
comparison. Schema version 5 persists the expected source and backup
size/mtime/hash with each proposal. Schema version 10 adds destination
size/mtime recorded at verification or write time. A scan writes a new
observed snapshot; it never updates the baseline.

Comparison reads only the baseline matching the selected complete source and
destination snapshots. A successful run to a different root or volume cannot
affect the adoption state or comparison for another destination.

After a verified copy or update, execution preserves the source mtime on the
staged file before atomic promotion and commits its verified SHA-256, size, and
destination metadata with the COMMITTED journal state. FAST comparison can
reuse that exact-pair verified hash without rehashing when the source metadata
and destination size/mtime still match the recorded values. A later
destination metadata change returns the file to review rather than assuming
content is unchanged.

`verify-baseline --plan <plan-id>` is a narrow read-only hash operation over
common `UNVERIFIED` paths in a saved plan. It checks metadata before and after
device-side `sha256sum` and local chunked hashing, then records only matching
hashes in the local baseline/cache. It does not write to the phone or backup.

Hash cache entries are keyed by inventory side, root, relative path, size,
and mtime. A changed path/size/mtime cannot reuse a cached digest.

## 3. Source and destination

The source contract and ADB adapter are read-only. ADB uses only `find`,
`stat`, `cat`, `sha256sum`, and `command -v` device-side commands. The measured
source root is `/storage/F002-EAF4/My Playlist` on serial `48da8768`.

`ReadOnlyDestination` remains unchanged and is the only destination used by
normal scans, comparison, and approvals. Its mutator methods raise
`ReadOnlyViolation`.

`WritableDestination` is a separate implementation. It requires explicit
allowlisted roots and rejects `G:\My Playlist`, the current and previously
recorded identity of the real `G:\` volume (including aliases), drive roots,
app data, reports, and the active database folder. If an attached `G:` volume
cannot be identified, it fails closed. The normal UI keeps its Execution tab
disabled outside demo mode. `--demo` builds a synthetic source, destination,
database, and approval under a temporary directory, then enables that tab.

The fixed-root real-backup runners are separate from normal scans/UI approval.
Each uses a process-signed, single-use authorization after exact
`APPLY TO REAL BACKUP` confirmation. It binds the plan fingerprint, selected
operation IDs/count/bytes, phone serial, exact destination root and volume
identity, and a 30-minute lifetime. The signed exception is limited to that
writer instance; the general denylist remains active for all other
destinations. The signing key is not persisted, so an authorization is invalid
after process restart. The current combined `sync` runner and new test paths
have synthetic tests only and were not run against G: in this implementation
task.

The 5A update decision for `In the world of U1💙/Aarariraro - K. J. Yesudas.flac`
is to keep the phone version. The baseline verification now uses targeted
hashes; any future update proposal remains subject to a separate explicit
selection, and its old backup version is retained in quarantine, never
permanently deleted.

MTP is parked. The WPD diagnostic detects device presence only; there is no
MTP file enumeration implementation.

## 4. Comparison rules

* FAST (default) does not hash audio. Same path and size with mtimes within
  2 seconds is `UNCHANGED_FILE` / `METADATA_MATCHED`, but content is
  unverified unless an exact-pair baseline has a verified hash and source and
  destination size/mtime still match the recorded metadata. That case reuses
  the cached hash; a later metadata change returns the file to review. Missing
  or uncertain metadata without a trusted baseline produces `UNVERIFIED` /
  `REQUIRES_REVIEW`. Whole-hour offsets are called out as possibly timezone/DST
  related, not treated as an update.
* Only a size difference or a known SHA-256 mismatch produces `UPDATE_FILE`.
* TARGETED hashes equal-size/same-path uncertain timestamps and unmatched
  same-size move candidates. FULL hashes all files. Both modes are explicit
  and warn before hashing. Source hashes use ADB `sha256sum`; backup hashes use
  local chunked `hashlib`. Unsupported/failed hashing is reported, not
  fabricated. Hashes are cached only while `(path,size,mtime)` still matches.
* A unique `(size, SHA-256)` source/backup match proposes a rename or move.
  Size-only or duplicate matches require review; they never create a unique
  move.
* Paths compare case-sensitively. Case-only collisions are flagged because
  they cannot safely coexist on a typical Windows filesystem. Duplicate
  basenames in separate folders and Unicode paths remain distinct.
* A missing source path can propose a deletion only if the source passes the
  deletion gate. Proposals are always unapproved.
* With no successful baseline, backup-only files are adoption items. They are
  held by default; an explicit group review/release records a decision in
  SQLite before a deletion proposal may be generated.
* Adoption state is evaluated separately for each source/destination identity
  pair. A baseline from the disposable C: 5A destination is not a baseline for
  `G:\My Playlist`.
* More than 5% of backup files **or** more than 50 deletion proposals trips
  the configurable circuit breaker and marks the entire plan
  `REQUIRES_REVIEW`.

The comparison engine still creates proposal rows only. `QUARANTINE_DELETE`
is not a permanent delete: the separate executor moves approved files to
retained quarantine.

## 5. CLI and reports

`python -m playlistsync.cli` provides:

* `scan-source`: persist a read-only ADB inventory.
* `scan-backup`: persist the selected read-only filesystem inventory.
* `compare`: compare the latest complete snapshots, persist an unapproved
  versioned plan, and emit JSON and CSV previews plus a short summary.
* `show-plan`: show saved plan data.
* `review-adoption`: persist a hold/release decision for a backup top-level
  group.
* `analyze`: produce aggregate metadata-only backup/source difference counts,
  including backup-only groups by top folder, extension, and size; cross-folder
  basename/size matches; duplicate backup basename/size counts; and total
  bytes.
* `verify-baseline --plan <plan-id>`: targeted, read-only hashing of the
  plan's common `UNVERIFIED` items, recording only matching hashes locally.
* `sync [--dry-run]`: fixed-root combined plan, selection, authorization,
  execution, and post-run verification. It is the preferred real-backup
  command; `real-copy` and `real-change` remain separate bounded workflows.

Reports contain relative root labels, app/session/plan IDs, timestamps,
inventory status/counts/bytes, proposal counts, verification state, estimates,
circuit-breaker state, and warnings. They contain no audio bytes. Output paths
are validated against protected roots before writing.

## 6. Desktop UI and approvals

`python -m playlistsync.app` opens the PySide6 review UI. Screens cover
dashboard/status, sortable/filterable changes, adoption groups, reports, and
settings. The Execution (demo only) tab is disabled unless launched with
`python -m playlistsync.app --demo`. UI callbacks invoke application services;
they contain no comparison or synchronization algorithm. Scans, comparison,
hashing, and demo execution use cancellable background workers with progress
updates.

On open and immediately before approval, the service checks the latest
COMPLETE inventories, configured roots, ADB serial, and stored/current backup
volume identity. A changed or unavailable identity marks operations STALE and
blocks approval; no silent re-plan occurs. The default selection excludes
deletions, review-required/unverified rows, and updates. A deletion proposal
has a separate confirmation step. Approval inserts a SQLite record containing
the plan ID, version, and exact operation IDs, and marks those rows approved.
In normal UI mode it does not execute them. Logs rotate under
`%APPDATA%\PlaylistSync\logs`.

## 7. Execution engine and real-backup runners

`ExecutionEngine` accepts one approval ID and resolves its exact approved
operation list from SQLite; plan ID/version mismatch, stale inventories,
unapproved operations, prior journal entries, or a changed device/destination
identity block execution. Each operation rechecks source connection and
expected metadata/hash, destination identity and metadata, relative-path
safety, and required free space.

Copies stream to `.playlistsync-tmp/<operation-id>.part`, hash while streaming,
flush/fsync, verify against device-side `sha256sum` when available, and only
then promote with `os.replace`. Updates keep the old version in retained
quarantine before promotion; failed verification leaves it in place.
Quarantine deletion is a move under
`.playlistsync-quarantine/<execution-session>/<relative-path>` and has a
restore-by-operation-ID service. Rename/move requires the same recorded,
revalidated hash on both sides. Internal folders are excluded from inventories.

Journal events use `PLANNED`, `STARTED`, `TEMP_WRITTEN`, `VERIFIED`,
`COMMITTED`, `FAILED`, and `CANCELLED`. COMMITTED journal events and staged
baseline rows share one SQLite transaction. The synthetic demo's canonical
baseline advances only after all approved operations succeed. The real sync
runner advances exact-path baseline metadata with each committed operation;
failed or unverified operations do not receive a verified baseline update.
Recovery removes only operation-owned temp files recorded in the journal and
reports uncertain replace/rename states for inspection; it never replays.
Execution JSON/CSV reports contain metadata only.

`real-copy` executes only the plan's complete COPY_NEW set;
`real-change` allows explicitly selected UPDATE_FILE and QUARANTINE_DELETE
items; `sync` selects COPY_NEW and UPDATE_FILE by default and requires explicit
quarantine selection. All use fixed roots and the general denylist with a
single-use, process-local authorization scoped to the exact plan fingerprint,
selected operation IDs/count/bytes, phone serial, G: root, and volume
identity. `sync` executes copies, updates, then quarantines and stops on the
first failure. Its dry-run builds fresh scans and a plan in memory without
writing files, reports, plans, inventories, or authorizations; real mode
persists fresh plan metadata, then writes only after typed confirmations.
Post-run checks compare complete metadata inventories and verify written and
retained hashes. Content-only changes that preserve both size and mtime are
outside the FAST inventory diff.

Only the separate `--demo` UI path has synthetic execution enabled. The
fixed-root real-backup commands exist, but the combined `sync` runner and its
`--dry-run` were tested only on synthetic data and were not run against the
real phone or G: in this implementation task.
