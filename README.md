# PlaylistSync

A safe, approval-based backup tool that keeps an external hard drive in sync with the music folder on an Android phone.

## Why this exists

Have you ever had a large music collection on your phone and worried about keeping a reliable backup without accidentally losing files? That was me.

For casual listening, a streaming app is fine. But what I love is lossless, high-resolution FLAC at high bitrates, and I'd rather own those files than rent them. Paying for a premium plan isn't the issue. Collecting music has been my hobby since I first got access to the internet, so this library is years of my own effort, not just files.

Today it's about 52 GB (1,300+ lossless FLAC and MP3 files) on my phone's SD card, backed up to an external hard drive on a Windows laptop. Every time, I backed up with copy-and-paste in File Explorer. It re-checked every existing file, took a long time, and never showed me what had actually changed. Losing even part of that collection isn't an option, so I asked myself:

- What happens when I add songs to my phone?
- How do I spot files that changed or disappeared?
- How do I avoid re-copying a library that mostly hasn't changed?
- Most importantly, how do I make sure a wrong sync never deletes or overwrites my backup?

That last question shaped the whole design. PlaylistSync compares the phone with the backup, shows exactly what is new, changed or removed, and applies only the changes I approve. Nothing is copied, replaced or removed without my explicit confirmation, and nothing is ever permanently deleted.

## What it does

- Scans the phone over USB with ADB and the backup folder on disk, read-only.
- Compares the two and classifies every file: new, updated, removed from the phone, unchanged, or needs review.
- Shows a plan first (a dry run writes nothing), then runs in one command: copies, then updates, then quarantines.
- Verifies every copied or updated file with SHA-256, computed on the phone and compared with the file written to the drive.
- Moves files removed from the phone into a quarantine folder on the drive instead of deleting them. A replaced file's old version is kept there too.
- Keeps a journal of every step so an interrupted run can be inspected safely.
- Includes a PySide6 review window for browsing saved scans and plans.

## Safety design

- Scanning and previewing never modify the phone or the backup.
- Every change needs a typed confirmation tied to the exact plan that was shown. Removals need a second, count-specific confirmation.
- An incomplete, cancelled, errored or empty scan is never treated as proof that files were deleted.
- Files are staged, verified and then moved into place atomically, so a half-copied file never appears under its final name.
- Plans go stale if either side changes, and stale plans are refused.
- The backup drive is on a denylist for the write engine. Only a one-run, signed authorization can write to it.
- The sync stops at the first failure, so a failed copy can never lead to a removal.

![Architecture](architecture.png)

## How it was built

I built it in milestones with Claude Code, reviewing the results of each one before starting the next:

1. **Transport evaluation and read-only diagnostics.** ADB was tested on the real phone and chosen over MTP, which is not demonstrated to work for this use.
2. **Inventory and comparison.** SQLite storage, a change-classification engine, and JSON/CSV preview reports.
3. **Review UI and approval workflow.** A PySide6 window with approvals bound to a specific plan version and stale-plan checks.
4. **Safe write engine.** Verified copies, safe replacement, quarantine, a recovery journal, tested only on synthetic folders.
5. **Real-device integration.** Staged, with a disposable test destination first, then the real backup under a one-run authorization, then the combined `sync` command.

Test data is always synthetic. The project was developed and tested on a Redmi Note 11 and a Windows 11 laptop.

## Tech stack and environment

- Python 3.12 (3.11 or newer)
- PySide6 for the desktop review window
- SQLite for scans, plans, approvals and the operation journal
- ADB (Android SDK Platform-Tools) for reading the phone
- pytest for the test suite
- Windows 11, with the backup on an external drive

## Project layout

```
src/playlistsync/
  models.py, paths.py, errors.py   shared data types and path safety
  source/                          phone transports (ADB) and a fake source for tests
  dest/, writable_fs.py            read-only and allowlist-only backup access
  store.py                         SQLite schema and migrations
  compare.py                       comparison and classification engine
  execution.py                     journaled, verified execution and recovery
  real_backup.py, real_sync.py     single-use authorization and the sync runner
  services.py, app.py              review UI and its background services
  cli.py, diagnostics.py           command-line entry points
tests/                             synthetic-data test suite
docs/                              architecture, safety notes, transport evaluation
```

## Setup

1. Install Python 3.12 and Android SDK Platform-Tools (for `adb`).
2. On the phone, enable USB debugging and approve the computer when prompted.
3. Create the environment and install the dependencies:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt -r requirements-dev.txt
$env:PYTHONPATH = 'src'
python -m pytest
```

`adb` needs to be on your `PATH`, or in the Android SDK platform-tools folder.

## Configuring for your own phone and drive

The phone's ADB serial, the phone music folder and the backup folder are fixed in the code on purpose, so a command-line mistake cannot point a write at the wrong place. To use PlaylistSync on your own setup, change those values in the source, then run the tests before the first real sync.

- Find your serial with `adb devices`.
- Find your SD card folder with `adb shell ls /storage`.

## Usage

Run from the project folder in PowerShell:

```powershell
$env:PYTHONPATH = 'src'

# Preview: scans both sides and prints the plan. Writes nothing.
python -m playlistsync.cli sync --dry-run

# Real run: shows a fresh plan, then asks for confirmations.
python -m playlistsync.cli sync
```

In a real run:

1. New and updated files are selected by default. You can deselect any of them by number.
2. Removed-from-phone files are not selected. Pick them by number, or type the exact phrase shown on screen to include them all.
3. Type the plan ID and `APPLY TO REAL BACKUP`. If you chose removals, also type the count-specific phrase shown.
4. The run finishes with PASS or FAIL after a read-only re-scan of the backup.

Other commands:

```powershell
python -m playlistsync.cli scan-source      # read-only phone scan
python -m playlistsync.cli scan-backup      # read-only backup scan
python -m playlistsync.cli compare          # build a plan without applying anything
python -m playlistsync.app --demo           # review window on a synthetic demo collection
python -m playlistsync.diagnostics --help   # ADB and drive diagnostics
```

## Where things are stored

- Database and logs: `%APPDATA%\PlaylistSync`
- Preview and execution reports (JSON and CSV): `%TEMP%\PlaylistSync\reports`
- Quarantine: `<backup folder>\.playlistsync-quarantine`. To restore a file, copy it back by hand. To free space, delete its contents yourself.

## Limitations

- Phone and backup locations are fixed in the code (see above).
- The default comparison uses file size and modification time. Hashes are used for files the tool writes and for ambiguous cases, not for every file on every run.
- A renamed song shows up as one new file and one removed file.
- There is no one-click restore from quarantine.
- It is not packaged as an `.exe` yet.
- Directory-symlink and POSIX permission tests are skipped on Windows.

## Documentation

See the `docs/` folder for the architecture, the safety guarantees and the transport evaluation.
