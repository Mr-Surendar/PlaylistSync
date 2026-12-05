# Transport evaluation (measured on Windows)

## Result

ADB is the primary source transport. MTP is parked: the project does not
enumerate or transfer files over MTP, and no MTP adapter will be built unless
future evidence shows ADB cannot meet the requirements.

| Observation | ADB | MTP (Windows WPD) |
|---|---|---|
| Device | Redmi Note 11, serial `48da8768`, model `2201117TI` | “Redmi Note 11” detected |
| SD-card root | `/storage/F002-EAF4/My Playlist` confirmed with `ls /storage` | Not enumerated |
| Inventory | 1,355 files, 11 directories, `COMPLETE` | No file inventory implementation |
| File metadata | Every inventoried file had an mtime; device supports `find`, `stat`, `cat`, `sha256sum` | Not measured |
| Sample read | Streamed SHA-256 matched device `sha256sum` | Not implemented |
| Errors/warnings | None in the recorded source scan | WPD status reported `Unknown` |

The read-only HDD scan of `G:\My Playlist` found 2,283 files and 12 directories
with `COMPLETE` status and no errors or warnings. These are point-in-time scan
results; a later scan may differ.

## Milestone 2 re-scan note

A fresh read-only scan on the same Windows session recorded the phone again as
1,355 files / 11 directories, `COMPLETE`, and the backup as 1,352 files / 11
directories, `COMPLETE`. The backup volume still identified as
`F2B25641:MOVIES`. The metadata-only comparison found 15 source-only and 12
backup-only paths. This conflicts with the earlier backup count of 2,283; no
cause was established, and PlaylistSync did not modify either music root.
Keep this discrepancy visible rather than treating the earlier 928-file
difference as current.

### M2.1 protected-folder hypothesis

The SQLite `configuration` table had no rows; in particular, there was no
stored `protected_folders` value. The exact user-supplied hypothesis
`In the world of U1💙-Mp3` did not match a top-level directory on either side.
The nearest observed name on both sides was `In the world of U1💙` (no
`-Mp3` suffix), with U+1F499 for the heart.

That near-match contained 965 phone files / 42,669,092,542 bytes and 964
backup files / 42,363,355,691 bytes. Its backup count plus the current 1,352
is 2,316, not the old 2,283. Its bytes plus the current backup total are
93,651,766,236, not the old 59,317,432,924. The exact candidate contained
zero files and zero bytes. Thus the protected-folder hypothesis does not
reconcile either total. The earlier M1 report contains only aggregate totals;
no older per-file inventory exists in the app database, so the specific
contents removed/added since then cannot be established from saved evidence.

M2.1 TARGETED comparison hashed 16 source files on-device (1,174,973,581
bytes processed by `sha256sum`) and 13 backup files locally (502,031,048
bytes). There were zero cross-side size+SHA-256 matches among the unmatched
files; all 15 source-only files remain new. The one size-different update
candidate had different source and backup hashes. The resulting plan is
version 2 and remains entirely unapproved.

## ADB command

`scan-source` uses `adb devices -l`, read-only capability probes
(`command -v`), then `find` + `stat` to enumerate. Optional source hashing uses
`sha256sum`; optional streaming reads use `cat`. The adapter has no write API
and its command-set tests enforce this boundary.

```powershell
$env:PYTHONPATH = 'src'
python -m playlistsync.cli scan-source --serial 48da8768 --root '/storage/F002-EAF4/My Playlist'
```

MTP presence comes from `Get-PnpDevice -Class WPD`; this is **device detection
only** and proves nothing about listing or reading playlist files.
