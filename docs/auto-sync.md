# Auto Sync — automatic subtitle synchronization (v1.3)

Auto Sync corrects the timing of an external `.srt` subtitle that is
consistently early, late, or progressively drifting. It aligns the subtitle
to the video's own **audio**, or to another subtitle that is **already
correctly timed**. The engine is [FFsubsync](https://github.com/smacke/ffsubsync)
0.5.1. Everything runs on the server: no OpenAI requests, no OpenSubtitles
allowance, no internet access.

Auto Sync is optional. The application never synchronizes on its own, never
marks a subtitle as mistimed, and never changes coverage or recommendations
because of an analysis. After a download, extraction, translation or library
scan, nothing is synchronized automatically.

> FFsubsync matches **timing patterns**: when speech (or reference subtitles)
> starts and stops. It does not understand what is said. A subtitle for the
> wrong episode can align "well" with a similar rhythm. Results are evidence
> to review, not a guarantee.

## What it corrects

The correction is `new time = scale × old time + offset`, applied to every
timestamp. Text, numbering, formatting, line endings, BOM and encoding are kept
byte for byte, exactly as in the manual timing adjustment
([subtitle-timing.md](subtitle-timing.md)).

- **Constant offset**: the whole subtitle is early or late by the same
  amount. The search range is ±60 s by default (`ST_SYNC_MAX_OFFSET_SECONDS`,
  at most 600 s).
- **Progressive drift**: the subtitle was timed for another frame rate, so
  the error grows over the film. Only the standard conversions are accepted:
  23.976 ↔ 24, 23.976 ↔ 25 and 24 ↔ 25 fps (scale ×1.001001, ×1.042709,
  ×1.041667 and their inverses). The speed is reported in words, for example
  *Speed corrected ×1.042709 (subtitle timed for 25 fps, video 23.976 fps)*.

Auto Sync does **not** do piecewise or split alignment. A subtitle made for a
different cut (missing scenes, inserted recaps, ad breaks) needs several
different offsets. Auto Sync cannot fix that. It usually reports a low-quality
alignment instead.

## References

| Method | What the subtitle is aligned to | Notes |
|---|---|---|
| **Video audio** | Speech detected in one audio stream of the item's video (WebRTC voice activity detection) | The default when the video has one dialogue track |
| **External reference subtitle** | Another `.srt` of the same item that is already correct | Usually the most precise (0–1 ms on the fixtures) |
| **Embedded reference subtitle** | A text subtitle track inside the video (SubRip, ASS/SSA, WebVTT, mov_text) | Converted to SRT in application storage; the video is only read |

### Audio track selection

The dialog lists every audio stream with its language, codec, channel layout,
title and dispositions. Commentary and audio-description tracks are listed
but marked *not dialogue*. A track counts as one of these when:

- its disposition is commentary or visual impaired, or
- its title says so, in English, Portuguese, Spanish or German, with or
  without accents. Examples: *Director's Commentary*, *Comentários do
  diretor*, *Audiodescrição*, *English AD*.

*Director's Cut* alone does not count.

You choose the stream. The default selection is picked as follows:

1. Commentary and audio-description streams are never chosen automatically.
2. If one stream remains, it is used.
3. If several remain, the one with the *default* disposition is used, but
   only if exactly one has it.
4. Otherwise nothing is preselected. A batch reports the item as *Reference
   must be chosen individually* rather than guessing.

At analysis time, the chosen stream is re-identified by its index, codec,
channels and language. If it no longer matches, the analysis stops (*open
Auto Sync again*) rather than analyzing another track.

### Reference subtitle selection

Eligible: external `.srt` files of the same item, and embedded **text** tracks
of its video. Not eligible, with the reason shown: the subtitle being
synchronized, forced subtitles (they cover only part of the dialogue),
commentary tracks, and image-based tracks (PGS, VobSub). The reference's
language does not matter, because only its timing is used. A reference
subtitle is useful only if it is correctly timed for **this** video.

A reference that is a copy of the subtitle itself, even in another encoding
or with other line endings, proves nothing. The analysis reports it as
*unsupported* instead of *already synchronized*.

Before an embedded track is used, it is identified again in the video. Its
position, codec and language tag must still match and it must not be forced.
If the video was replaced and not rescanned yet, the analysis stops rather
than reading another track.

Embedded tracks appear after **Discover embedded** (or a coverage scan) has
inspected the item. The dialog says so when they have not been discovered
yet.

## Using it (one subtitle)

1. Library → open a movie or episode → **External subtitles** → **Auto
   Sync…** on an `.srt` row. When Auto Sync is disabled on the server, the
   button is hidden.
2. **Target**: the media item, the subtitle's language and variant, its entry
   count and size, the search range and the accepted speed corrections.
3. **Reference**: pick an audio stream or a reference subtitle, then
   **Analyze**. Analysis runs as a background job (*Auto Sync analysis*,
   category *Local processing*: CPU on this server, no API cost). The dialog
   shows progress (decoding position for audio) and a **Cancel analysis**
   button. Closing the dialog does not stop the job. It is listed under Jobs.
4. **Result** (see *Quality assessment*): the classification, offset, speed,
   overlap before → after, peak margin, the raw FFsubsync score, and the
   correction at the beginning, middle and end. *Evidence details* lists
   every measured value, the reference and the engine version.
5. **Preview**: original and synchronized timestamps with the subtitle text,
   for representative entries from the beginning, middle and end. The preview
   shows computed timestamps. It does not prove that the subtitles match the
   dialogue: play the video to confirm.
6. Actions:
   - **Download synchronized copy** saves the synchronized `.srt` to your
     computer. The library file is unchanged.
   - **Apply with backup…** opens an immutable plan to confirm (see *Safe
     replacement*).
   - **Discard result** deletes the stored synchronized copy.
   - **Analyze** again with another reference.
   - **Adjust manually…** opens the existing constant-offset timing tool.

Analysis never modifies the subtitle, the reference, the video, its embedded
tracks or backups. It writes only to application storage: a temporary working
directory (deleted after each analysis) and the synchronized copy of a
candidate result.

## Quality assessment

Every analysis gets exactly one classification. Only **candidate** results can
be downloaded or applied.

| Classification | Meaning |
|---|---|
| **Synchronization candidate available** | The evidence below is met and the correction moves some entry by more than 100 ms |
| **Already approximately synchronized** | The evidence is met but the largest correction is ≤ 100 ms. Nothing to apply |
| **Low-quality alignment** | The best alignment explains the subtitle poorly (likely wrong episode, cut or reference) |
| **Ambiguous alignment** | Other offsets fit almost as well as the chosen one |
| **Insufficient speech or reference data** | Too little speech, too few entries, or too little subtitle time to decide |
| **Unsupported input** | Speed change outside the accepted conversions, or timing that cannot be safely rewritten |
| **Reference must be chosen individually** | The audio stream could not be identified (batch) or changed |
| **Analysis failed** / **Cancelled** | The analysis did not finish (error, time limit, NAS, stop) |

The evidence is computed by the application from FFsubsync's result, not
taken on trust:

- **Overlap after**: share of the subtitle's display time that falls on
  detected speech (or reference subtitle time) after the correction. It must
  be at least 50 %.
- **Agreement**: overlap after correction, corrected for chance. 0 means
  "what unrelated timing overlaps by chance", given how much of the media is
  speech. 1 means complete overlap. It must be at least 0.4.
- **Peak margin**: how far the chosen alignment stands above the best
  alignment more than 2 s away, measured from the correlation FFsubsync
  maximizes. It must be at least 2.
- **Enough data**: at least 10 entries, 20 s of subtitle time and 30 s of
  detected speech or reference subtitle time.
- **Limits**: an offset at the edge of the search range is treated as low
  quality, because the true offset may lie outside it.
- **Cross-check**: FFsubsync's own output file must agree with the
  application's transformation within 2 ms. Otherwise the analysis is
  *failed*.

The **raw FFsubsync score** is shown as a raw number. It is a correlation
sum over 10 ms samples and grows with media length. It is not a probability,
a percentage or a confidence, and the interface never presents it as one.
The application shows no "match %".

Calibration on the synthetic fixtures:

| Fixture | Agreement | Peak margin |
|---|---|---|
| Correct alignments | 0.77–1.0 | 4.9–8.4 |
| Unrelated subtitles | 0.15–0.19 | 1.03–1.40, always rejected |

Real media will differ. That is why the thresholds are conservative and the
preview is required.

## Safe replacement

**Apply with backup…** reuses the v1.1 replacement transaction (see
[subtitle-timing.md](subtitle-timing.md#replacement-transaction)). Nothing is
replaced until you confirm an immutable plan. The plan records the analysis,
the subtitle's current SHA-256, the offset and scale, and the SHA-256 of the
synchronized result.

At plan time, and again inside the job right before writing, the application
refuses if:

- the analysis is not a candidate, has expired, was discarded or was already
  applied;
- the subtitle changed since it was analyzed (hash);
- the reference changed: an external reference subtitle by SHA-256, the
  video by size and modification time;
- the stored synchronized copy no longer matches its recorded hash;
- recomputing the transformation from the current file does not give exactly
  the reviewed result;
- another timing, restore or Auto Sync operation is in progress for the
  subtitle.

The job then backs up the current file, `fsync`s it and verifies it by
reading it back. If the backup cannot be verified, nothing is replaced. The
job then publishes the synchronized file atomically, using the same
NAS-safe path as manual timing. The backup reason reads, for example,
*before Auto Sync (-3210 ms, scale ×1.042709)*.

## Backup and restoration

Item → **History** lists the backup and the operation (*Auto Sync −3.210 s ·
×1.042709*, with its reference). **Restore…** works exactly as for manual
timing and itself backs up the current file first. Restoration is
byte-exact; the browser tests verify it by checksum.

## Batch synchronization

Library → select items (or *select all matching*, or a TV show/season scope)
→ **More → Auto Sync…**

1. Choose the subtitle to synchronize: language (PT-BR, English, generic
   Portuguese, unlabeled) and variant (regular, SDH, forced). Then choose the
   method:
   - **Video audio** uses the single dialogue track, or the single default
     one.
   - **Best reference subtitle** tries, in order: an external regular `.srt`,
     an external SDH, an embedded regular text track, an embedded SDH. A tie
     at the best level is not guessed.
2. **Preview plan**. The server re-checks the scope and lists every item:
   *Analyze*, *No subtitle*, or *Choose individually* (ambiguous target,
   ambiguous reference, or several possible audio tracks). Confirming starts
   one analysis job. It only reads files.
3. The job's **Review results** tab lists every analyzed subtitle with its
   classification, correction and overlap, and a **Review** link to the full
   result and preview. Only candidates can be selected; everything else is
   excluded with its reason.
4. **Apply selected with backup…** builds one apply plan. It shows the number
   of files to replace, each offset and speed, and the reference. Confirming
   it is the only step that replaces files, each with its own verified
   backup. A file that changed since its analysis is skipped. It is never
   replaced.

At most 200 subtitles per batch (`ST_SYNC_MAX_BATCH_ITEMS`). Batch analysis
runs one item at a time.

## Cancellation, failures and recovery

- **Cancel** (dialog or job page) stops the running analysis within about
  half a second. The analysis process and its ffmpeg child are killed as a
  process group, and the working directory is deleted. A cancelled batch
  analyzes nothing more. Use **Pause** instead to continue later: **Resume**
  re-runs the interrupted item and the remaining ones.
- **Time limit**: each analysis is killed after 15 minutes
  (`ST_SYNC_TIMEOUT_SECONDS`) and reported as failed.
- **NAS unavailable**: plans and analyses refuse to start, a running batch
  stops like other jobs do, and nothing is replaced.
- **Application restart**: an analysis that was running is recorded as
  cancelled. Its job is *interrupted* and resumes only when you press
  **Resume**. On start, the application deletes stale working directories
  and expired synchronized copies.
- Errors are shown without paths, credentials or command lines.

## Operational limits

| Setting | Default | Meaning |
|---|---|---|
| `ST_SYNC_ENABLED` | `true` | `false` hides Auto Sync and refuses its API |
| `ST_SYNC_TIMEOUT_SECONDS` | `900` | Per-analysis time limit (minimum 30) |
| `ST_SYNC_MAX_OFFSET_SECONDS` | `60` | Offset search range, ± (1–600) |
| `ST_SYNC_MAX_MEDIA_MINUTES` | `240` | Longest video analyzed |
| `ST_SYNC_MEMORY_MB` | `1024` | Address-space limit of the analysis process (minimum 256) |
| `ST_SYNC_MAX_TEMP_FILE_MB` | `64` | Largest file the analysis process may write |
| `ST_SYNC_RESULT_TTL_HOURS` | `72` | How long synchronized copies are kept for review |
| `ST_SYNC_MAX_BATCH_ITEMS` | `200` | Subtitles per batch plan |
| `ST_SYNC_NICE` | `10` | CPU priority of the analysis process (0–19) |

The analysis process is isolated:

- It runs as a separate Python process in its own process group, at `nice`
  10.
- Its limits are an address-space limit (`ST_SYNC_MEMORY_MB`), a file-size
  limit and no core dumps.
- Math libraries and ffmpeg are limited to one thread each.
- Its environment carries no secrets. `HOME` and `TMPDIR` point to its private
  working directory under `data/tmp/`.
- The video is opened by the application without following symlinks and
  passed as an already-open file descriptor. ffmpeg reads only that
  descriptor (`-protocol_whitelist fd,pipe`): no paths, URLs or network
  protocols.
- The browser never supplies paths, URLs or engine options. It sends item IDs
  and file names, which the server resolves against the library.

Leave 1024 MB unless analyses fail with memory errors: 768 MB was too little
for FFsubsync's correlation on a 2-hour film. The container limit (1 GiB in
the compose file) covers the application and one analysis.

If the container reports no duration, the length limit is applied while
decoding. Audio that reaches the limit is reported as *unsupported* and is
never analyzed truncated. On Linux the analysis process also ends if the
application process dies.

## Dependencies and licensing

v1.3 adds `ffsubsync==0.5.1` (MIT). `uv.lock` pins it and the ten packages it
brings in; `pysubs2`, `rich` (with `pygments`, `markdown-it-py`, `mdurl`) and
`typing-extensions` were already dependencies of v1.2. Licences below are from
the installed package metadata.

| Package (new in v1.3) | Declared licence | Notes |
|---|---|---|
| `ffsubsync` 0.5.1 | MIT | the engine |
| `webrtcvad-wheels` 2.0.14.post1 | MIT | voice detection; C extension built from Google's WebRTC VAD code (BSD-3-Clause upstream). The wheel ships only the MIT licence of the wrapper |
| `numpy` 2.5.5 | BSD-3-Clause AND 0BSD AND MIT AND Zlib AND CC0-1.0 | the aarch64 wheel bundles OpenBLAS (BSD-3-Clause) and libgfortran (GPL-3.0-or-later WITH GCC-exception-3.1); all listed in its `LICENSE.txt` |
| `srt` 3.5.3 | MIT | pure Python, installed from its source distribution |
| `ffmpeg-python` 0.2.0, `future` 1.0.0 | Apache-2.0; MIT | not used: the application decodes with its own argument list |
| `chardet` 7.7.0 | 0BSD | releases up to 6.x were LGPL-2.1. Whether the 7.x relicensing was allowed is publicly disputed |
| `charset-normalizer` 3.5.3 | MIT | |
| `faust-cchardet` 3.2.0 | MPL-1.1 OR GPL-2.0-or-later OR LGPL-2.1-or-later | C extension; the wheel ships no licence file |
| `auditok` 0.1.5 | **GPL-3.0** | pure Python, installed from its source distribution. Never imported (see below) |

`auditok` is a declared dependency of FFsubsync, which imports it only for its
`auditok` voice detector. The analysis worker always selects WebRTC, and a
test checks that loading the worker and FFsubsync does not import `auditok`.

The repository contains none of these packages, only their names, versions
and hashes in `uv.lock`, so its MIT licence is unaffected. The Docker image
does contain them, with the licence files listed above in `site-packages`.
The image also contains Debian's ffmpeg, a GPL build (`--enable-gpl`), as it
has since v1.0.

- **Private use** (the image is built on the Mac Mini and runs there): no
  obligations arise. The GPL-3.0 (§2) and the other licences set conditions
  only when copies are given to others.
- **If the image is ever distributed** (pushed to a registry or given to
  anyone):
  - Comply with GPL-3.0 for `auditok`: the licence text and the Python
    source are in the image, but a written offer of, or access to, the
    corresponding source is also required.
  - Comply with the GPL for ffmpeg and with the MPL for `tqdm` and
    `faust-cchardet` (source availability for the covered files).
  - Add notices that the wheels do not ship: the WebRTC BSD-3-Clause notice,
    and the MPL-1.1 text for `faust-cchardet`.
  - Since `auditok` is unused, leaving it out of the image
    (`uv sync --no-install-package auditok` in the Dockerfile) removes the
    GPL-3.0 code; ffmpeg's GPL obligations remain.

Not legal advice. Review this again before distributing the image.

No PyTorch, Whisper, TensorFlow, ALASS, GPU runtime or network service is
involved. The image already contained ffmpeg/ffprobe. Every native package
has prebuilt `cp312` wheels for `manylinux aarch64` (`auditok` and `srt` are
pure Python), so the image builds without a compiler.

## ARM64

Developed and measured on the deployment host class: Apple M1, Fedora Asahi,
Linux aarch64, Python 3.12. FFsubsync, WebRTC VAD and numpy run natively from
prebuilt wheels; the image build needs no compiler.

The linux/arm64 candidate image was run with the production compose limits:

- **Limits:** 1 GiB memory, 2 CPUs, 256 pids, read-only root, 64 MiB `/tmp`,
  no capabilities, uid 1000.
- **Test media:** the synthetic media above.
- **Results:**
  - Audio sync and reference sync with a frame-rate correction both worked,
    as did apply, backup and a byte-exact restore.
  - An unrelated subtitle was rejected.
  - The 2-hour AC-3 film synchronized in about 25 s.
  - Cancelling stopped the worker and ffmpeg within a second and removed the
    working directory.
  - Stopping the container mid-analysis marked the job *interrupted*. After a
    restart it resumed to the same result.
- **Peak use:** container memory peaked at 565 and 608 MiB in two runs,
  including page cache from reading the 2-hour file. At most 21 processes
  ran, and the 64 MiB `/tmp` was not used.
- **Image size:** 25 MB larger compressed than v1.2 (245 MB against 221 MB)
  and 109 MB larger unpacked.

## Benchmark results

Measured with the final worker on aarch64 (Apple M1, 8 cores; the analysis
uses about 1.5 cores). The media is synthetic: a 3-minute dialogue spoken by
the Flite CMU voices (see `tests/fixtures/speech/README.md`). The 2-hour file
repeats it twelve times as AC-3 5.1 at 256 kb/s. *Residual* is the largest
error over **all** entries after the correction, compared with the true
timing.

| Media | Method | Expected offset / scale | Detected | Max residual | Time (CPU) | Peak memory | Temp |
|---|---|---|---|---|---|---|---|
| 3 min MKV, FLAC | audio | −1.800 s / 1 | −1.810 s / 1 | 10 ms | 0.9 s (1.5 s) | 69 MB | 8 KB |
| 3 min MKV, FLAC | audio | −3.200 s / ×1.042709 | −3.210 s / ×1.042709 | 10 ms | 0.7 s (1.4 s) | 68 MB | 8 KB |
| 3 min MKV, FLAC | audio | +2.500 s / ×0.999 | +2.490 s / ×0.999 | 10 ms | 0.7 s (1.4 s) | 69 MB | 8 KB |
| 3 min MP4, speech + tones | audio | +4.000 s / 1 | +3.990 s / 1 | 10 ms | 0.8 s (1.8 s) | 71 MB | 8 KB |
| 3 min MKV, audio stream delayed 2 s | audio | +2.000 s / 1 | +1.980 s / 1 | 20 ms | 0.7 s (1.5 s) | 68 MB | 8 KB |
| 3 min | external reference subtitle | −3.200 s / ×1.042709 | −3.200 s / ×1.042709 | 1 ms | 0.2 s (0.2 s) | 56 MB | 9 KB |
| 3 min MKV | embedded reference subtitle | +1.500 s / 1 | +1.500 s / 1 | 0 ms | 0.3 s (1.1 s) | 70 MB | 9 KB |
| 2 h MKV, AC-3 5.1 | audio | −3.200 s / ×1.042709 | −3.200 s / ×1.042709 | 1 ms | 24.3 s (36.9 s) | 335 MB | 219 KB |

Peak memory is the largest resident set of the analysis process or its
ffmpeg child. The application process is not included. 1 ms residuals are
millisecond rounding. The documented targets are 100 ms for a reference
subtitle and 250 ms for clean audio. Real films with music, effects,
overlapping dialogue and loose subtitle timing will be less precise than
these clean fixtures.

## Known limitations: when synchronization is unreliable

- **Wrong episode or film**: similar dialogue rhythm can still align. Check
  the preview text against the video.
- **Different cut** (extended edition, missing or added scenes, recaps, ad
  breaks): the timing differs piecewise, and one offset cannot fix it.
- **Sparse dialogue** (long silent or action stretches) gives little evidence.
  This usually results in *insufficient* or *ambiguous*.
- **Music-heavy scenes, loud effects or singing** can be detected as speech,
  or hide it.
- **Wrong audio track** (another language with different pauses,
  commentary, description).
- **Wrong reference subtitle**: a reference that is itself mistimed, or made
  for another release, transfers its error.
- **Forced-only or commentary subtitles** are never used as references,
  because they do not follow the dialogue.
- **Nonlinear timing differences** (drift that is not a standard frame-rate
  conversion, or several drifts) are outside what Auto Sync corrects.
- A subtitle shown slightly before or after the speech by convention (most
  professional subtitles) moves by tens of milliseconds at most. That is
  below what is visible.
- **Very long cues** (lyrics, narration, SDH notes over 10 s) count as at
  most 10 s of speech when FFsubsync aligns. The synchronized file keeps
  their real end times.
- **Embedded references** are extracted by reading the whole video. On a
  large remux over the NAS this takes longer than an audio analysis and is
  bounded by `ST_SYNC_TIMEOUT_SECONDS`.
