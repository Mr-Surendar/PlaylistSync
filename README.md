# PlaylistSync

PlaylistSync is an approval-based Android music backup tool. The phone source
is read-only. Normal scans, comparison, and the desktop UI do not write to the
real backup. Milestone 5C provides fixed-root, narrowly scoped real-backup
commands; `sync` is the combined command, while `real-copy` and `real-change`
remain separate compatibility workflows. Each real run requires fresh
preflight and exact typed confirmations. The general destination denylist
remains active.

## Windows setup

From PowerShell in this repository:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt -r requirements-dev.txt
$env:PYTHONPATH = 'src'
python -m pytest -ra
```

If `.venv` already exists, skip the first command. The project requires Python
3.11 or newer. ADB Platform-Tools must be installed separately and the phone
must already be authorized; PlaylistSync does not enable debugging or change
phone settings.

## Milestone 2 CLI

The defaults use the measured roots:

* Source: `/storage/F002-EAF4/My Playlist` on ADB serial `48da8768`
* Backup: `G:\My Playlist`
* SQLite: `%APPDATA%\PlaylistSync\playlistsync.sqlite3`
* Default JSON/CSV preview outputs: `%TEMP%\PlaylistSync\reports\`

Set the source package path once in each PowerShell window:

```powershell
$env:PYTHONPATH = 'src'
```

Commands:

```powershell
python -m playlistsync.cli scan-source
python -m playlistsync.cli scan-backup
python -m playlistsync.cli compare
python -m playlistsync.cli show-plan
python -m playlistsync.cli review-adoption --group 'Album' --decision hold
python -m playlistsync.cli analyze
python -m playlistsync.cli analyze --count-protected --folder-name 'Folder name'
```

Use `python -m playlistsync.cli <command> --help` to see options. `compare`
defaults to FAST metadata comparison. `--hash-mode TARGETED` or `FULL` must be
requested explicitly; both warn before content reads. `analyze` reports
aggregate metadata counts without hashing or printing full filename lists.
An explicit `analyze --count-protected --folder-name NAME` tests a top-level
folder hypothesis without persisting it as configuration. Configured protected
folders appear in JSON and CSV reports with excluded counts and remaining
non-protected totals.
All JSON/CSV outputs are checked against the source and backup roots before
they are written.

No Milestone 2 command copies, renames, moves, overwrites, deletes, or
quarantines music files. Every plan operation remains unapproved.

See `docs/` for the [architecture](docs/ARCHITECTURE.md),
[safety guarantees](docs/SAFETY.md), implementation plan, and measured
[transport evaluation](docs/TRANSPORT_EVALUATION.md).

## Milestone 3 desktop review UI

After installing the requirements, open a saved proposal (the accepted M2.1
plan is shown as an example):

```powershell
$env:PYTHONPATH = 'src'
python -m playlistsync.app --plan-id '38d5ea8e-6799-5bb8-baeb-d5cd466dd8a2'
```

The UI provides Dashboard, Changes, Adoption review, Reports, and Settings
screens. It checks plan freshness and the connected device/backup volume on
open and again before recording approval. Scans, comparison, and hashing run
in cancellable background work. Reports are checked against the selected media
roots and the app-data directory before writing.

The Changes screen lets you select proposals and review an exact count/byte
summary. Deletions require an additional explicit confirmation. Both steps
write only approval metadata to `%APPDATA%\PlaylistSync\playlistsync.sqlite3`;
they do not execute operations. Logs rotate under
`%APPDATA%\PlaylistSync\logs`. A disconnected phone or missing/changed drive
blocks approval; it is never interpreted as an empty inventory.

## Milestone 4 synthetic execution demo

The only UI execution path is an explicit demo that creates a temporary
synthetic source, destination, database, and approved `COPY_NEW` plan:

```powershell
$env:PYTHONPATH = 'src'
python -m playlistsync.app --demo
```

The **Execution (demo only)** screen is disabled in normal UI mode. It shows
file/byte progress, the current synthetic path, failures, cancellation, and a
recovery summary; it does not display time estimates. Closing the demo removes
its temporary collection. The CLI has no apply/execute command. The new
`WritableDestination` is separate from the unchanged `ReadOnlyDestination`,
requires an explicit allowlist, and rejects the real backup path/volume,
drive roots, and app-data/report/database locations. It is not used by normal
scans or approvals.

The execution engine accepts only the operation IDs in an approval bound to
the exact plan ID and version. It journals every stage, verifies staged copy
content, retains replaced/deleted files in quarantine, and advances the
successful baseline only after every approved operation is content-verified.
Uncertain crash states are inspected, never replayed automatically. Milestone
4 has been tested only on synthetic `tmp_path` data; no real phone or backup
was written.

## Milestone 5C single-process real-copy runner

The real-copy runner uses the fixed phone serial/root and fixed destination
`G:\My Playlist`; there are no command-line options to change the device,
destination, volume identity, or action scope. Install the project in editable
mode if the `playlistsync` console command is not already available:

```powershell
python -m pip install -e .
```

First, preview the preflight without approval or authorization:

```powershell
playlistsync real-copy --plan '<plan-id>' --dry-run
```

When ready, the real command is:

```powershell
playlistsync real-copy --plan '<plan-id>'
```

Before any prompt, it performs fresh, read-only COMPLETE scans of the fixed
phone and G: roots. It stops before approval if the phone is unavailable or
unauthorized, either inventory is incomplete or differs from the saved plan,
the plan is not adoption-mode/fresh, the G: volume identity differs, a target
already exists, staging leftovers remain, there are no `COPY_NEW` proposals,
the plan exceeds 50 copy operations or 10 GB total, or free space is below the
copy total plus 2 GiB.

The screen then displays plan ID/version, phone serial, G: root and volume
identity, free space, every selected relative path with byte size and
operation ID, the full authorized operation-ID list, the exact operation
count and total bytes, excluded action/classification counts, excluded update
paths, held backup-only count, and zero deletions. The copy scope is derived
from the named plan's complete `COPY_NEW` set, bounded at 50 operations and
10 GB; updates, held items, and every other proposal type are excluded.

Real mode then requires both exact inputs:

```text
Type the exact plan ID to authorize (<plan-id>):
Type exactly 'APPLY TO REAL BACKUP':
```

The signed authorization binds the exact plan fingerprint, complete operation
ID list, operation count, and total bytes, and is created and consumed in that
same process. Any plan-operation change after the summary invalidates it. Files
are streamed through the verified-copy engine, staged and SHA-256 checked
against device-side `sha256sum` before atomic promotion. Byte progress is
shown per file. Ctrl+C requests a clean cancellation; completed copies remain,
while the active staged file is discarded and journalled as cancelled.
Execution stops on the first failure.

Afterward, the command rescans G: read-only, checks the complete metadata
inventory delta, hashes each newly copied local file against its recorded
device hash, checks for staging/quarantine folders, and checks that
authorization events reached CREATED/USED/EXPIRED. It writes JSON and CSV
execution reports under `%TEMP%\PlaylistSync\reports` and prints PASS or FAIL
with reasons. The user reported that the 16-file real-copy run passed and
accepted it. Automated runner tests use only synthetic roots, fake volume
identities, and fake phone data under pytest temporary directories. The
real-change command described next has not been run against G:.

The separate Aarariraro `UPDATE_FILE` remains unapproved. The user's decision
is to keep the phone version; any later separately authorized update must
retain the old backup version in quarantine, never permanently delete it.

## Separate real-change runner (updates and quarantine only)

`real-change` is a separate command from `real-copy`; it is not a switch that
widens the copy runner. Both commands keep the phone serial/root and
`G:\My Playlist` fixed. The only options are the plan ID and optional
`--dry-run`:

```powershell
playlistsync real-change --plan '<fresh-plan-id>' --dry-run
playlistsync real-change --plan '<fresh-plan-id>'
```

Preflight makes fresh read-only COMPLETE scans of the fixed phone and G:
roots, requires both inventories to match the named saved plan, confirms the
phone serial and G: volume identity, rejects incomplete/stale plans and
leftover `.playlistsync-tmp`, and verifies each candidate's path and metadata.
For every update, the screen also displays the old G: size/SHA-256 and the
phone size/device-side SHA-256. No update, quarantine, copy, rename, or move is
preselected.

The summary numbers every `UPDATE_FILE` and `QUARANTINE_DELETE` candidate and
lists its path, size, and operation ID. It lists counts for excluded actions
and classifications. Enter only the item numbers to include, separated by
commas; pressing Enter selects nothing. The literal word `all` is not
accepted. The selected count, total bytes, and exact operation IDs are shown
again before confirmation. Real mode then asks for the exact plan ID and
`APPLY TO REAL BACKUP`. If one or more quarantine items were selected, it
also requires the exact second phrase `QUARANTINE <count> FILES` (for example,
`QUARANTINE 2 FILES`). Any mismatch aborts before approval or file writes.

The signed, in-memory, single-use authorization is scoped to the exact plan
ID/version/fingerprint, selected operation IDs/count/bytes, phone serial,
G: root, and measured volume identity; it expires after one execution or
30 minutes. `real-change` can execute only selected `UPDATE_FILE` and
`QUARANTINE_DELETE` operations, with a 50-item and 10-GB cap. It stops on the
first failure. Updates are streamed to staging, verified against the device
SHA-256, then promoted while the old backup version is retained under
`.playlistsync-quarantine/previous/<operation-id>/...`. Quarantine operations
move files to `.playlistsync-quarantine/<session>/<original-path>` and are
never permanent deletion; there is no auto-purge. Update operations require
the selected update size plus a 2-GiB free-space margin; quarantine-only runs
do not require extra copy space.

After execution, a fresh read-only G: inventory checks the complete
path/size/mtime delta against only the selected operations, checks selected
update hashes against device hashes, verifies retained/quarantined hashes,
and rejects unexpected quarantine or staging changes. A JSON and CSV
execution report is written under `%TEMP%\PlaylistSync\reports`.

The engine's `restore_quarantine(operation_id)` API is covered by a synthetic
round-trip test. This stage does **not** add a real-backup restore CLI; restoring
a real G: quarantine will need a separate, explicitly authorized workflow.
This runner, its update/quarantine actions, the authorization migration, and
restore behavior have been tested only with temporary synthetic roots and
fake phone/volume identities. It has not been run against the phone or G:.

## Combined sync command (preferred)

`sync` performs fresh COMPLETE, read-only scans of the fixed phone and
`G:\My Playlist`, builds a new FAST plan, and groups its summary into NEW,
UPDATED, REMOVED-FROM-PHONE, and excluded/review items. It has no flags for
changing the phone, destination, volume, or action scope:

```powershell
playlistsync sync --dry-run
playlistsync sync
```

The dry run prints the fresh plan summary and stops. It does not write to the
phone, G:, reports, or the local database. Its plan is in-memory only, so a
later `sync` run makes new scans and builds a new plan ID.

In real mode, NEW (`COPY_NEW`) and UPDATED (`UPDATE_FILE`) items are selected
by default; the screen asks for numbers to deselect. REMOVED-FROM-PHONE
(`QUARANTINE_DELETE`) items are not selected by default: enter individual
numbers or the exact count-specific phrase shown on screen to include all
quarantine candidates. Review, held, unverified, rename, move, and other
excluded items cannot be selected. The screen prints the fresh plan ID and
version, phone serial, G: root and measured volume identity, free space,
grouped paths/sizes/operation IDs, counts and bytes, and excluded items before
asking for the exact plan ID and `APPLY TO REAL BACKUP`. If quarantines were
selected, a second exact `QUARANTINE <count> FILES` confirmation is required.

One process-local, single-use authorization is bound to the exact plan
fingerprint, selected operation IDs/count/bytes, phone serial, G: root, and
volume identity. The runner executes copies, then updates, then quarantines,
stopping at the first failure. New and updated files are staged and verified
against the phone's device-side SHA-256 before promotion; an update retains
the old backup version in quarantine. Removed files are moved to
`.playlistsync-quarantine/<session>/<original-path>` and are never permanently
deleted or auto-purged. A read-only post-run inventory checks the full
path/size/mtime delta, written-file hashes, quarantine contents, and staging
state. JSON/CSV execution reports are written under
`%TEMP%\PlaylistSync\reports`.

A non-dry invocation stores its fresh inventories and plan in the local
PlaylistSync database before displaying the summary. Cancelling selection or
failing a typed confirmation still makes no media changes; execution and its
report happen only after authorization.

The combined runner and its success/failure paths are tested only with
synthetic phone data, temporary destinations, and fake volume identities.
This project session did not run `sync` or `sync --dry-run` against the real
phone or G:. Metadata-only post-run diffs cannot detect unrelated content
changes that preserve both file size and modification time. The existing
`WritableDestination` denylist has not been weakened.
