# Safety guarantees (Milestones 1-5C)

* Source adapters have no write API; the ADB adapter issues only
  `find/stat/cat/sha256sum/command -v` device commands and quotes every path.
* `ReadOnlyDestination` cannot mutate: every mutator raises; validation never
  creates files. Synthetic tests compare destination snapshots after scans and
  assert no quarantine/tmp directory appears.
* Incomplete, cancelled, disconnected, errored, or empty inventories cannot
  authorize deletion proposals. The UI persists disconnected source scans as
  `SOURCE_DISCONNECTED` and refuses comparisons while the most recent scan is
  incomplete, so an offline phone cannot appear to have deleted all files.
* Missing, denied, and disconnected transport conditions remain distinct.
* Relative paths reject traversal, absolute paths, backslashes, reserved names,
  trailing dot/space, illegal characters, and symlink escapes.
* Diagnostic `--json-out` paths are checked before diagnostics run. On
  Windows, paths equal to, inside, or above `G:\My Playlist` are rejected;
  source/destination diagnostic scans also protect their selected roots.
  Resolution follows existing symlinks. ADB report output is host-side; ADB
  source commands never write to the phone.
* SQLite is stored under `%APPDATA%\PlaylistSync\`, not either music root.
  Inventory scans persist observations separately from `baseline_files` and
  never update the baseline. Schema version 7 keys baseline rows by source
  device identity, source root, destination root, and destination volume
  identity. Comparisons read only rows matching the exact selected pair; a
  successful C: test run cannot establish a baseline for G: or another volume.
  Existing baseline rows migrate to a scope only when their successful
  execution journal resolves the full pair. Otherwise they are retained in
  `unscoped_baseline_files`, which comparison never reads. Schema version 10
  also records the destination size and mtime alongside each verified
  baseline hash. FAST comparison treats a file as `UNCHANGED_FILE` /
  `METADATA_MATCHED` only when the exact-pair baseline has a verified hash and
  both source metadata and destination size/mtime still match the values
  recorded at verification/write time. It reuses the cached hash rather than
  rehashing; a later destination metadata change is not trusted as unchanged.
* FAST comparison does not hash audio. FULL/TARGETED hashing requires explicit
  selection and warns first. Normal scan/compare/approval flows perform no
  music-root writes. The source contract exposes read methods only. Reading
  content can be subject to OS-managed access-time policy; FAST mode avoids
  content reads.
* A deletion proposal requires `source.can_support_deletions`. Backup-only
  adoption items are held until an explicit group review/release. The
  mass-deletion circuit breaker marks the plan `REQUIRES_REVIEW`. Adoption
  mode is determined per exact source/destination pair, not from a global
  baseline.
* Windows verification limitation: three symlink-dependent tests and the
  unreadable-directory permission test were skipped. Symlink rejection and
  unreadable-folder handling remain **unverified on this Windows machine**.
* M2.1: the user confirmed that the `In the world of U1💙` folder had been
  deleted manually (about 931 files, 8 GB, and one directory), consistent with
  the old/new backup scan difference. `protected_folders` remains empty and
  inactive; this finding is accepted and is not being re-investigated.
* M2.1 TARGETED hashing used device-side SHA-256 and local chunked backup
  hashing. No audio bytes were sent from the phone to the PC, and no
  application write operation targeted either music root. Windows reported
  `DisableLastAccess = 2` (system-managed last-access updates enabled). The
  pre-hash access times were not captured, so that run cannot certify that
  OS-managed access metadata stayed unchanged; no app-level timestamp
  restoration was attempted.
* `ReadOnlyDestination` remains unchanged and is the adapter used by all
  normal scans. `WritableDestination` is separate, requires a non-empty
  absolute allowlist, and rejects drive roots, `G:\My Playlist`, all of `G:`,
  the current and previously recorded identity of the real `G:` volume
  (including another drive-letter alias), `%APPDATA%\PlaylistSync`, report
  folders, and the active database
  folder. An attached `G:` volume with unavailable identity causes a fail-closed
  error. Allowlist roots that overlap these denied paths/identities are rejected
  at construction. Relative paths, internal-folder names, and symlink
  components are rejected before writes.
* The normal scan/review CLI has no unrestricted apply/execute command. The
  separate fixed-root 5C runners require scoped authorization; the normal UI
  Execution tab is disabled. `--demo` constructs only a temporary
  `FakeSource`, synthetic destination, temporary SQLite database, and a
  synthetic approval. Settings in demo mode cannot be edited to point at real
  roots.
* Execution requires an approval record matching the exact `(plan_id,
  plan_version, operation_ids)`. Before each operation and again before
  promotion/move, it checks that the approved complete inventories remain
  latest, the same source device is connected, the destination volume identity
  matches, source/destination metadata and any recorded hashes still match,
  paths remain safe, and sufficient space is available. Unapproved, stale,
  previously journalled, and review-only operations are rejected. Deletions
  require their own approved operation and are quarantined, never permanently
  removed.
* Copies are streamed into a journal-owned `.playlistsync-tmp/<operation>.part`
  on the destination volume, hashed, flushed, fsynced, and verified against
  source-side `sha256sum` when available before atomic promotion. Updates retain
  the old version in `.playlistsync-quarantine`; failed content verification
  leaves the original in place. Rename/move requires a recorded matching hash.
  Quarantine has no auto-purge. Read-only inventories exclude both internal
  folders.
* Journal events are committed to SQLite at each state. COMMITTED state and
  staged baseline rows are transactional; the canonical successful baseline
  advances only when every approved operation succeeds and is content-verified.
  A partial or unverified run does not advance it. Recovery removes only
  temp files whose operation/path are recorded in the journal and reports
  uncertain replace/rename states for manual inspection; it never replays.
  Execution reports are JSON/CSV metadata only and are checked outside the
  source, destination, database, and application-data locations.
* Deletions, `REQUIRES_REVIEW`, and `UNVERIFIED` items are not preselected;
  select-all follows the same exclusion policy. `UPDATE_FILE` proposals are
  not preselected and require individual size/hash confirmation when selected.
  Deletion proposals have a separate confirmation step.
* The UI stores settings under the application-data directory, applies the
  existing report-output path protection, and rotates logs under
  `%APPDATA%\PlaylistSync\logs`.
* Milestone 5C adds `RealBackupAuthorizationManager`; it is not a CLI flag or
  configuration switch. Creation prompts for the exact saved plan ID and the
  exact phrase `APPLY TO REAL BACKUP`. The runner derives its scope from every
  `COPY_NEW` operation in the named plan, refuses an empty set, more than 50
  operations, or more than 10 GB total, and excludes all other actions and
  held items. It signs a record bound to plan ID/version, a fingerprint of all
  plan metadata and operations, the exact COPY_NEW operation-ID set, its count
  and total bytes, the configured `G:\My Playlist` root, its measured volume
  identity, the source serial, and a 30-minute deadline.
* The authorization is single-use. SQLite records `CREATED`, `USED`, and
  `EXPIRED` events; completed execution reports include those events. The
  signing key is generated in memory for the manager lifetime and is not
  persisted. An authorization therefore fails closed after process restart
  and must be created and consumed in the same process.
* The general `WritableDestination` denylist remains unchanged: without a
  valid authorization it still refuses `G:\My Playlist`, all of G:, and the
  G: volume identity, including aliases. The only exception is a narrowly
  bound writer instance for the exact root and identity in a valid signed
  authorization. That writer becomes usable only after the record is
  consumed; it cannot authorize another root or operation set. The current
  plan fingerprint, COPY_NEW ID set, count, and byte total are checked when
  creating and consuming the authorization and again at write authorization
  checks, so adding, removing, or changing any plan operation invalidates it.
* Authorized execution performs a fresh `ReadOnlyDestination` inventory
  before each operation and again before promoting each copied file. It
  compares that complete tree against the planned backup inventory plus
  earlier committed copies from the same authorized run. It also checks the
  exact root/volume identity and refuses a final path that already exists.
  A mismatch blocks the operation; no silent re-plan or overwrite occurs.
* The 5C mechanism is implemented but has **not** been run against G:. Its
  runner tests use synthetic roots, fake volume identities, and fake source
  data only. The command is
  `playlistsync real-copy --plan <plan-id> [--dry-run]`; it has no flags to
  change roots, source identity, or action scope. Dry-run performs read-only
  preflight and does not create approval/authorization records or execution
  reports.
* Before prompting, real-copy confirms a connected/authorized phone, fresh
  COMPLETE read-only inventories identical to the named plan, adoption mode,
  the plan's exact G: root and volume identity, every COPY_NEW target absent,
  no existing `.playlistsync-tmp`, the copy-count/byte caps, and available
  free space equal to the copy total plus a 2 GiB margin. It stops before
  approval on any mismatch.
* The summary shows plan/version, phone serial, G: root/identity/free space,
  every COPY_NEW path/size/operation ID, the full authorized ID list, exact
  operation count and total bytes immediately before the prompts, excluded
  action/classification counts, excluded update paths, held-item count, and
  zero deletions. The only approved IDs are all COPY_NEW operations in the
  unchanged plan; update, rename, move, deletion, and held operations cannot
  be added to this runner's authorization.
* After the summary, the runner requests the exact plan ID and
  `APPLY TO REAL BACKUP`. The approval record and signed authorization are
  created only after both inputs match. Authorization creation, use, and
  expiry and operation stages are journalled in SQLite. The same process
  consumes the authorization and executes the copies; the in-memory signing
  key is not persisted.
* Each copy streams to a journalled staging file, compares streamed bytes to
  device-side `sha256sum`, fsyncs, and atomically promotes. Ctrl+C requests
  cancellation and removes the current staged file; completed files remain.
  The runner stops at the first failed operation. After execution it rescans
  G: read-only, checks the complete metadata-inventory delta, verifies every
  copied file's local SHA-256 against its recorded device hash, checks for
  staging/quarantine folders, and requires CREATED/USED/EXPIRED authorization
  events. JSON/CSV results go to `%TEMP%\PlaylistSync\reports`.
* The user reported that the 16-file `real-copy` run passed and accepted it.
  The `real-change` runner described below has not been run against G:.
  Metadata inventory comparison detects path, size, and mtime changes; it
  cannot detect an unrelated file whose content changed while preserving both
  size and mtime.
* User decision for `In the world of U1💙/Aarariraro - K. J. Yesudas.flac`:
  keep the phone version. The UPDATE_FILE remains unapproved and excluded
  from the COPY_NEW-only runner. Its prior backup version must be retained in
  quarantine if a separate later update is authorized; it must never be
  permanently deleted.

* `playlistsync real-change --plan <plan-id> [--dry-run]` is a separate
  real-backup runner; it does not add scope to `real-copy`. Its parser exposes
  only `--plan` and `--dry-run`, and roots, phone serial, volume identity, and
  executable action types are fixed in code. The writer still uses the
  unchanged `WritableDestination` denylist and requires the signed
  real-backup authorization mechanism.
* Real-change preflight requires fresh COMPLETE read-only inventories of the
  fixed phone and G: roots that match the named saved plan, a usable phone,
  the exact planned G: root and measured volume identity, safe existing
  candidate paths with expected metadata, no leftover `.playlistsync-tmp`,
  and a plan that is not stale or marked for review. Device-side
  `sha256sum` is mandatory when an update is present. Every update's prior
  version is checked against its planned size/mtime/hash when available and
  is retained in quarantine before the verified replacement is promoted.
* The real-change summary numbers only `UPDATE_FILE` and
  `QUARANTINE_DELETE` proposals, shows update old/new sizes and SHA-256 values,
  and reports excluded action/classification counts. The user must enter
  explicit comma-separated item numbers; blank means no selection and
  `all` is not accepted. The exact selected IDs/count/total bytes are shown
  before authorization. All other actions, including copies, renames, moves,
  adoption-held items, and unselected proposals, are rejected by the
  authorization scope.
* Real-change requires the exact plan ID and `APPLY TO REAL BACKUP`; when
  quarantines are selected it requires a second exact, count-specific phrase
  (`QUARANTINE <count> FILES`). The signed authorization binds the plan ID,
  version and full plan fingerprint, exact selected operation IDs/count/bytes,
  source serial, G: root, and volume identity. It is process-local, single-use,
  and expires after one execution or 30 minutes. Schema version 9 records the
  authorization scope so the existing COPY_NEW-only authorization remains
  separate from the selected UPDATE_FILE/QUARANTINE_DELETE scope. Creation,
  use, and expiry are journalled and included in execution reports.
* A selected `UPDATE_FILE` is streamed to `.playlistsync-tmp`, verified
  against the phone's device-side SHA-256, and only then promoted; the old
  backup file is retained below
  `.playlistsync-quarantine/previous/<operation-id>/`. A selected
  `QUARANTINE_DELETE` is moved to
  `.playlistsync-quarantine/<session>/<original-path>` and its operation
  journal records the retained path and hash. Neither action permanently
  deletes data. Quarantine has no automatic purge. The existing
  `ExecutionEngine.restore_quarantine(operation_id)` API is tested using
  synthetic data, but there is no real-backup restore CLI in this stage;
  real G: restoration requires its own explicitly authorized workflow.
* Before each selected operation, the execution engine revalidates the
  destination identity and complete inventory, source connection and selected
  source metadata/hash where applicable, destination metadata/hash, and safe
  paths; update execution also enforces free space for the staged replacement.
  Execution stops on the first failure. A post-run read-only inventory checks
  that file additions/removals/metadata changes correspond only to selected
  operations, selected update hashes match device hashes, retained quarantine
  hashes match their journal, and no staging or unexpected quarantine entries
  remain. Unselected files with content changes that preserve both size and
  mtime cannot be detected by the FAST metadata diff.
* `real-change` has a 50-candidate/selection cap and a 10-GB selected-byte cap.
  Updates require the replacement bytes plus a 2-GiB free-space margin;
  quarantine-only selections do not need additional copy space. JSON/CSV
  execution reports are validated under `%TEMP%\PlaylistSync\reports`.
* The fresh read-only plan produced for the accepted 16-file copy run is plan
  `fec5c649-5338-50f3-ba4c-fd4cd32e595d` v1. It is no longer an adoption plan:
  the exact-pair baseline exists, so 14 backup-only paths are now
  unapproved `QUARANTINE_DELETE` proposals. No operation from this plan has
  been approved or executed.

* Verified copies and updates set the staged file's mtime to the source mtime
  before atomic promotion. The committed baseline records the verified
  SHA-256, source size/mtime, and destination size/mtime in the same commit
  transaction as the journal state. This lets a subsequent FAST scan classify
  unchanged app-written files without hashing their contents again.
* The read-only `verify-baseline --plan <plan-id>` command is limited to
  common paths listed as `UNVERIFIED` in that saved plan. It uses device-side
  `sha256sum` and local chunked hashing, checks metadata before and after each
  read, and records only verified matches in the local baseline/hash cache.
  It does not write to either music root. The requested 17-file verification
  matched all 17; 1,209,994,988 bytes were hashed on each side, and no phone
  audio bytes were transferred to the PC.
* `playlistsync sync [--dry-run]` is the preferred combined real-backup
  runner. Its roots/serial are fixed in code; the CLI has no flags to widen
  scope. It builds a fresh FAST plan, includes COPY_NEW and UPDATE_FILE by
  default, leaves QUARANTINE_DELETE unselected, and never executes review,
  held, unverified, rename, or move items. Quarantine requires explicit item
  selection or the exact count-specific `QUARANTINE ALL <count>` phrase; any
  selected quarantine also requires the exact `QUARANTINE <count> FILES`
  confirmation.
* `sync --dry-run` performs read-only source/destination scans and builds its
  plan in memory. It writes no files, reports, plans, inventories, approvals,
  or authorizations, and its displayed plan ID is not saved or reused. A real
  `sync` invocation performs new scans and builds a new plan; the user sees
  the grouped operation paths, sizes, IDs, total counts/bytes, phone serial,
  G: root/volume identity/free space, and excluded items before typing the
  exact plan ID and `APPLY TO REAL BACKUP`.
* Real `sync` creates and consumes one process-local signed authorization
  bound to the exact plan fingerprint, selected operation IDs/count/bytes,
  source serial, G: root, and measured volume identity. Copies execute before
  updates, then quarantines; the first failure stops later phases. Updates
  retain the previous file in quarantine. Quarantine moves files under
  `.playlistsync-quarantine/<session>/<original-path>` and never permanently
  deletes or auto-purges them. A read-only post-run inventory verifies the
  complete path/size/mtime delta, written hashes, retained quarantine, and
  staging state. JSON/CSV reports are validated under
  `%TEMP%\PlaylistSync\reports`.
* Synthetic tests cover mixed operation ordering, selection defaults,
  authorization scope/reuse, preflight failures, cancellation/failure
  behavior, baseline advancement, and post-run inventory/hash failures. The
  `sync` runner and its `--dry-run` have **not** been run against the real
  phone or G: in this implementation task. FAST metadata diffs cannot detect
  an unrelated content-only change when both size and mtime are preserved.

Not implemented: writing to the phone, a UI real-backup execution path,
permanent deletion or quarantine purge, and automatic replay of uncertain
recovery states. No `sync` command (including `--dry-run`) or `real-change`
command (including `--dry-run`) has been executed against G: or the phone by
this implementation task.
