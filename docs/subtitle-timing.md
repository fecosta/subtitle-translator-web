# Subtitle timing adjustment, backups and restore

Since v1.1 the application can shift every timestamp of an external `.srt`
file by a constant offset, and restore earlier versions from backups. Since
v1.3, **Auto Sync** can find the offset (and a standard frame-rate drift)
automatically. See [auto-sync.md](auto-sync.md). Auto Sync applies its result
through the same replacement transaction, backups and restore described here.
These are the **only** operations that replace an existing subtitle file.
Translation, extraction and provider downloads still never overwrite
anything.

## Using it

1. Library → open an item → **External subtitles** tab → **Adjust timing…**
   (shown for `.srt` files associated with the video). The row menu (⋯) in the
   library table opens the same tabs directly.
2. Enter an offset in milliseconds or use the quick buttons (−1 s, −500 ms,
   −100 ms, +100 ms, +500 ms, +1 s). **Reset** returns to zero. The line under
   the input states the direction in words: positive = subtitles appear
   *later* (use when they show before the speech), negative = *earlier*.
3. The preview is read-only. It shows the first entries and every boundary case
   side by side (original and adjusted), with warnings. Nothing is written.
4. Optional: **Download adjusted copy** returns the shifted file to the browser
   without changing the library.
5. **Replace subtitle…** creates an immutable plan. Confirming it starts a
   *Timing adjustment* job (category *Local files*: no OpenAI requests, no
   provider allowance).

Offsets:

| Offset | Effect | Example: `00:01:10,000 --> 00:01:12,500` becomes |
|---|---|---|
| `+1500` | Subtitles appear **later** (delay) | `00:01:11,500 --> 00:01:14,000` |
| `-750` | Subtitles appear **earlier** (advance) | `00:01:09,250 --> 00:01:11,750` |
| `0` | Nothing to do: the plan cannot be confirmed | — |

The offset is limited to ±10 minutes (±600 000 ms) and files to 10 MiB.

## Timestamp rules

- Only the timing lines change. Text, formatting tags, numbering, blank lines,
  line endings (LF/CRLF), the BOM and the encoding are kept byte for byte.
  Timestamps keep millisecond precision.
- A timestamp never becomes negative.
- An entry that **starts** before `00:00:00,000` but ends after it is clamped:
  it starts at zero and keeps its end time. The preview counts and marks
  clamped entries.
- An offset that would move any entry **entirely** before zero (or leave an
  entry with no duration) is refused. Entries are never deleted.
- Files whose timing lines are not standard SRT (`HH:MM:SS,mmm --> …`), whose
  entry count does not match the CLI parser, or whose result does not re-parse
  are refused rather than guessed at.

## Replacement transaction

The plan records the subtitle (media-relative path, never a browser-supplied
path), its SHA-256 and the SHA-256 of the adjusted result. Auto Sync plans
also record the analysis, the scale factor and the reference. They refuse a
result whose stored copy, reference or video changed
([auto-sync.md](auto-sync.md#safe-replacement)). The job then:

1. re-reads the subtitle and refuses if its hash differs from the plan
   ("changed since the preview": make a new preview);
2. recomputes the adjustment and refuses unless it is byte-identical to the
   approved preview;
3. writes a backup of the current file to application storage, `fsync`s it,
   reads it back and checks its hash. **If the backup cannot be verified, the
   subtitle is not touched**;
4. writes the new version to a temporary file **in the same folder**
   (`.<name>.stweb-<id>.tmp`), `fsync`s and re-reads it;
5. re-checks the destination folder identity (no symlink swap), then checks
   the subtitle once more (inode, size, mtime and hash) immediately before
   the rename;
6. renames the temporary file over the subtitle (`rename`/`os.replace`);
7. reads the result back and compares it with the intended bytes;
8. records the operation and refreshes the item's inventory.

Only one active operation per subtitle is allowed; a second one is refused.
Every step is recorded in `subtitle_operations` (`pending → backing_up →
publishing → completed | failed | cancelled | recovery_needed`).

### Guarantees on the CIFS NAS

The temporary file and the subtitle are in the same directory on the same
share. The rename is a single SMB rename-with-replace request, so other
clients (Jellyfin) see either the old file or the new one, never a partial
file. Limits that differ from a local filesystem:

- Atomicity and durability depend on the NAS (Samba and its underlying
  filesystem). `fsync` asks the server to flush; the directory `fsync` is best
  effort on CIFS.
- The NAS may refuse the rename, for example while another client holds the
  file open without delete sharing. The job then fails with "the original is
  unchanged", the temporary file is removed and the backup is kept.
- An error before the rename (a full disk while writing the temporary file, a
  folder that no longer passes the identity check) is checked against the
  current file. If it still holds the original, the operation is simply
  `failed` and a new adjustment can be made later. Only a file that is neither
  the original nor the intended result is marked `recovery_needed`.
- There is a sub-second window between the last check (step 5) and the rename.
  A change made by another program in that window would be replaced. The
  backup holds the version that was verified before the change.
- If the application stops between the rename and the bookkeeping, the next
  resume compares hashes. If the new version is in place, the operation is
  marked completed. If the file holds something else, it is marked
  `recovery_needed` and never modified again.

When safe replacement is not possible (storage unavailable, file changed,
rename refused), the operation fails closed. **Download adjusted copy** still
works, because it never touches the library.

## Backups

- Location: `<ST_DATA_DIR>/subtitle-backups/<backup-id>.srt` (the
  `data/` volume of the stack). This is outside the media roots, so Jellyfin
  never sees backups as extra subtitles.
- Metadata (`subtitle_backups` table): backup id, media-relative subtitle
  path, file name, size, SHA-256, reason (for example "before timing
  adjustment (+1500 ms)" or "before Auto Sync (-3210 ms, scale ×1.042709)"),
  the operation that created it and the time. Operations record the original
  hash, the result hash, the offset and the status. Auto Sync operations also
  record the scale, method and reference (shown in the history).
- **Retention: backups are never deleted automatically.** Each adjustment,
  restore or deletion adds one backup of the version being replaced or removed,
  so the full history (including deleted subtitles) stays recoverable. SRT
  files are small (typically 30–150 KiB). Settings → *Subtitle backups* shows
  the count and total size.
- Backups are part of the application data backup (runbook §15). A
  data-volume backup taken before an upgrade therefore includes them.

## Restore

Library → item → **History** tab (or **History** from the external subtitle
row, or the row menu) lists backups and operations. Each backup can be downloaded or restored:

- **Restore…** builds a plan. It checks the backup's stored hash, reads the
  current subtitle (or notes that it is missing) and refuses when the content
  is already identical.
- Confirmation starts a *Subtitle restore* job that follows the same
  transaction. The current version is backed up and verified first, then
  replaced only if it still matches the plan.
- Backups are addressed only by their 32-hex id. The browser can never supply
  a backup path.

Manual recovery (for example after `recovery_needed`): download the wanted
backup from the history, or copy it from `data/subtitle-backups/` on the host,
and compare it with the file on the NAS before replacing anything.

## Not supported

Manual adjustment is a constant offset only. Automatic alignment to the audio
or to a reference subtitle, and standard frame-rate drift correction, are
provided by [Auto Sync](auto-sync.md).

Not supported by either: speech recognition, piecewise (per-scene)
alignment, non-standard drift, text editing, merging or splitting entries,
other subtitle formats, and any change to the videos or embedded tracks.

Deletion also uses the verified-backup transaction described here; backups are not limited to timing operations. See [effective coverage](effective-coverage.md) for language verification and deletion policy.
