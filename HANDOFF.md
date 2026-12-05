# PlaylistSync handoff

## What exists (Milestones 1-5, tested)
- ADB-based read-only phone scanning, read-only backup scanning, SQLite store
  (%APPDATA%\PlaylistSync), comparison engine, PySide6 review UI
  (Dashboard, Changes, Adoption review, Reports, Settings).
- Safe write engine: staged copy, hash verification, atomic promote, journal,
  quarantine (never permanent delete), recovery.
- `sync` command: one run does copies, then updates, then quarantines.
  Quarantine is opt-in; review/unverified items never run.
- Last known state: phone and G:\My Playlist fully in sync (1,354 files),
  and a one-song add + one-song delete test passed on the real devices.

## Commands (run from the project folder)
    $env:PYTHONPATH = 'src'
    .\.venv\Scripts\python.exe -m playlistsync.cli sync --dry-run
    .\.venv\Scripts\python.exe -m playlistsync.cli sync
Older commands real-copy and real-change still exist; sync is preferred.
Quarantine folder: G:\My Playlist\.playlistsync-quarantine

## Not done
- Milestone 6: PyInstaller PlaylistSync.exe (--onedir). It must NOT include sync,
  real-copy, real-change or RealBackupAuthorization. Needs an ADB path setting
  (adb is not bundled), BUILD.md, a short user guide, and tests of the exe itself.
  A clean-machine test (no Python) has not been done.
- Milestone 7 (phone-side change journal): optional.
- Known gaps: no one-click restore for the real backup (restore by hand),
  rename detection in FAST mode (a rename shows as new + removed), symlink and
  chmod tests are skipped on Windows.

## Rules to keep
- G:\My Playlist stays on the WritableDestination denylist; only the explicit
  one-run authorization may write to it.
- No real-write code in the packaged exe.
- Nothing runs against the real phone or G: during build and tests.
- Do not commit .venv, databases, logs or reports (they contain file names).