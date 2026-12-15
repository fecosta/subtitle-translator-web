# Auto Sync — automatic subtitle synchronization (v1.3, audio assessment v1.3.1, localized verification v1.4.0, speech verification v1.4.1)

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

## Status and supported workflows

**Production: v1.5.0**, with Auto Sync unchanged since v1.4.1, which the
product owner accepted on 2026-12-07 (12/12), with Advanced Speech Verification **enabled**. The Auto Sync
development cycle is complete; the project is in operations and maintenance
([release record](implementation-checklist.md#operations-and-maintenance)).
Not every subtitle can be synchronized correctly: see
[Known limitations](#known-limitations-when-synchronization-is-unreliable).

| Workflow | Where | Decides |
| --- | --- | --- |
| Synchronize one external SRT to the video's audio | Auto Sync dialog → result → **Apply** | global assessment, then the localized consistency check; results needing individual review require the acknowledgment |
| Synchronize to a correctly timed reference subtitle (external, or embedded text) | same | global assessment |
| Batch analysis of a selection, season or show | Library → **More → Auto Sync…** | only ordinary candidates can be approved together; the others are reviewed one by one |
| Keep the corrected copy without replacing | result → **Download** | available while the result and its synchronized copy are stored (not expired), including a blocked one |
| Undo a replacement | History → backup → **Restore** | the backup taken before the replacement |
| Advanced speech verification (optional, started by hand) | result → **Run advanced verification** | English subtitle with English-tagged audio, or PT-BR through an English subtitle with the same timing; it can only **block** a replacement, never allow one |

Out of scope, deferred without a plan: piecewise synchronization and
correction between different cuts, ALASS, cross-language semantic
alignment, full-media transcription, other speech-recognition models,
automatic speech verification. The findings behind these decisions are in
the [Hybrid Auto Sync research](research/hybrid-auto-sync-feasibility.md).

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
different offsets. Auto Sync cannot fix that. Against a reference subtitle it
usually reports a low-quality alignment; against the video's audio, an
ambiguous one when a third or more of the subtitle is affected. A difference
confined to a short stretch, such as the last tenth of the subtitle, passes
the global assessment; since v1.4.0 the audio method's localized check
reports it as a *potential localized mismatch* and does not offer the
replacement (see *Localized consistency verification*).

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
   the raw FFsubsync score, and the correction at the beginning, middle and
   end. A reference-subtitle result shows the overlap before → after and the
   peak margin; an audio result shows its agreement and whether the
   beginning, middle and end agree. *Evidence details* lists every measured
   value, the reference and the engine version.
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

The dialog works with the keyboard alone (tested in Chromium):
- Tab moves through the controls, and the arrow keys choose the reference.
- Focus stays on **Analyze** while the analysis runs, and the timing preview
  scrolls once it has focus.
- Escape closes the confirmation and then the dialog, returning focus to the
  control that opened each one.

Analysis never modifies the subtitle, the reference, the video, its embedded
tracks or backups. It writes only to application storage: a temporary working
directory (deleted after each analysis) and the synchronized copy of a
candidate result.

## Quality assessment

Every analysis gets exactly one classification. Only **candidate** results can
be downloaded or applied. Audio candidates also get a separate localized
result (v1.4.0) that decides whether, and how, they can be applied (see
*Localized consistency verification*).

| Classification | Meaning |
|---|---|
| **Synchronization candidate available** | The evidence below is met and the correction moves some entry by more than 100 ms |
| **Already approximately synchronized** | The evidence is met but the largest correction is ≤ 100 ms. Nothing to apply |
| **Low-quality alignment** | The best alignment explains the subtitle poorly (likely wrong episode, cut or reference) |
| **Ambiguous alignment** | Other offsets fit almost as well as the chosen one (reference subtitles), or part of the subtitle fits clearly better at another offset (audio) |
| **Insufficient speech or reference data** | Too little speech, too few entries, or too little subtitle time to decide |
| **Unsupported input** | Speed change outside the accepted conversions, or timing that cannot be safely rewritten |
| **Reference must be chosen individually** | The audio stream could not be identified (batch) or changed |
| **Analysis failed** / **Cancelled** | The analysis did not finish (error, time limit, NAS, stop) |

The evidence is computed by the application from FFsubsync's result, not
taken on trust. Both methods share these checks:

- **Enough data**: at least 10 entries, 20 s of subtitle time and 30 s of
  detected speech or reference subtitle time.
- **Limits**: an offset at the edge of the search range is treated as low
  quality, because the true offset may lie outside it.
- **Engine result**: FFsubsync must report a successful alignment with a
  positive score, and the offset it reports must be its strongest alignment.
- **Cross-check**: FFsubsync's own output file must agree with the
  application's transformation within 2 ms. Otherwise the analysis is
  *failed*.

**Reference subtitles** (external or embedded) are judged as in v1.3.0:

- **Overlap after**: share of the subtitle's display time that falls on
  reference subtitle time after the correction. It must be at least 50 %.
- **Agreement**: overlap after correction, corrected for chance:
  `(overlap − density) / (1 − density)`. 0 means "what unrelated timing
  overlaps by chance", given how much of the reference is subtitle time, and
  1 means complete overlap. It must be at least 0.4.
- **Peak margin**: how far the chosen alignment stands above the best
  alignment more than 2 s away, measured from the correlation FFsubsync
  maximizes. It must be at least 2.

**Video audio** is judged differently since v1.3.1, because voice activity
detection finds only part of a film's dialogue and real subtitles stay on
screen after the speech ends (see *Real-media audio assessment correction*):

- **Overlap**: the detected speech under the corrected subtitles, as a share
  of the *shorter* of the two, detected speech or subtitle time. It must be
  at least 50 %. On a film the detector typically recognizes speech in a
  tenth to a quarter of the running time, less than the subtitles' display
  time, so even a perfect alignment cannot put every subtitle second on
  detected speech.
- **Agreement**: the same chance correction, measured against the largest
  overlap the two allow: `(overlap − expected) / (shorter − expected)`, where
  `expected` is what unrelated timing overlaps by chance. It must be at least
  0.4. When the detected speech is at least as long as the subtitle time and
  the whole subtitle lies within the video, this equals the v1.3.0 formula.
  Subtitle time past the end of the video is left out.
- **Beginning · middle · end**: the subtitle's display time is split into
  three equal parts and each is aligned on its own against the detected
  speech, over the whole search range. Two conditions apply:
  - *Each part keeps its best fit.* Within 0.3 s of the proposed
    correction, each part must keep at least 90 % of the best fit it finds
    anywhere, measured above its baseline (the median over all offsets: what
    the part overlaps at unrelated offsets). A part that fits clearly better
    elsewhere, for example 4 s earlier after a cut, makes the result
    *ambiguous*.
  - *The parts line up together.* Because subtitles stay on screen after the
    speech, a part's best fit is a plateau up to a second wide, and the first
    condition alone accepts a part that is off by less than that. So the
    latest offset at which each part still keeps 90 % of its best fit (where
    its subtitles start to lose the beginning of the speech) is compared:
    the three must lie within 0.4 s of each other, or the result is
    *ambiguous*.

  A part whose fit is no better at any offset than at unrelated ones makes
  the result *low quality*. A part with no detected speech at any offset
  makes it *insufficient*. The part checks reuse the speech already
  detected: the video is not read again.
- **Peak margin** is shown for information only. Subtitles that stay on
  screen after the speech make every offset within that extra time fit
  almost equally well, so the runner-up 2 s away comes close to the best fit
  even when the correction is right. The part checks are required instead.
  They test whether one correction fits the beginning, middle and end
  alike. They do not prove that no other offset fits as well, and they miss
  misfits smaller than about 0.5 s or confined to a short stretch (see
  *Known limitations*).

Audio analyses recorded by v1.3.0 keep the classification they were given.

The **raw FFsubsync score** is shown as a raw number. It is a correlation
sum over 10 ms samples and grows with media length. It is not a probability,
a percentage or a confidence, and the interface never presents it as one.
The application shows no "match %".

Calibration on the synthetic fixtures (v1.3.0; clean speech timed exactly):

| Fixture | Agreement | Peak margin |
|---|---|---|
| Correct alignments | 0.77–1.0 | 4.9–8.4 |
| Unrelated subtitles | 0.15–0.19 | 1.03–1.40, always rejected |

The thresholds 0.4 and 50 % were kept in v1.3.1. What changed for the audio
method is what they are measured against, plus the part checks (90 % within
0.3 s; edges within 0.4 s). Their calibration and evaluation on real media
are in *Real-media audio assessment correction*.
No result is ever a probability of being right, and a candidate still needs
the preview and, for a real replacement, a playback check.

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
   classification, correction and overlap (audio: agreement and the
   beginning/middle/end check), the localized result and what it allows
   (v1.4.0), and a **Review** link to the full result and preview. Only
   candidates eligible for batch approval can be selected; everything else
   is excluded with its reason. A result that needs individual review is
   applied on its own from its **Review** window.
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

## Real-media evaluation of v1.3.0 (2026-12-02)

The candidate image was run against real films from the library, which was
mounted read-only over the NAS (CIFS). It ran with the compose limits (1 GiB,
2 CPUs). Nothing was applied to library files. The playback of the results
was **not** checked: timing differences below are what the analysis
measured, not what a viewer sees.

| Film (duration, audio) | Target | Reference | Classification | Correction found | Agreement / peak margin |
|---|---|---|---|---|---|
| Action, 136 min, AAC 5.1 | PT-BR translated from the release's English | audio | low quality | +110 ms | 0.12 / 1.91 |
| same | same | English external subtitle | already synchronized | 0 ms | 1.00 / 2.56 |
| Drama, 130 min, DTS 5.1, 6.5 GiB | PT-BR | embedded English subtitle | already synchronized | 0 ms | 1.00 / 2.38 |
| same | same | audio (Portuguese dialogue) | low quality | +70 ms | 0.10 / 1.88 |
| Animation, 101 min, AAC stereo | PT-BR | audio | low quality | −40 ms | 0.17 / 1.85 |
| same | same | English external subtitle | already synchronized | 0 ms | 1.00 / 2.19 |
| Comedy, 101 min, AAC 5.1, music | PT-BR | audio | low quality | −50 ms | 0.16 / 2.26 |
| Comedy, 99 min, AAC stereo | PT-BR | audio | low quality | +40 ms | 0.13 / 1.83 |
| Drama, 139 min, AAC stereo | PT-BR | audio | low quality | +200 ms | 0.17 / 1.84 |
| Western, 110 min, AAC stereo | PT-BR | English external subtitle | already synchronized | +60 ms | 0.91 / 2.82 |

A real 130-minute soundtrack was also copied unchanged into a disposable
folder on the NAS. Its PT-BR subtitle was placed there in three versions:
unchanged, shifted by a known +2.5 s, and converted to 25 fps timing.

| Subtitle | Reference | Classification | Correction found | Expected |
|---|---|---|---|---|
| unchanged | audio | low quality | −990 ms | unknown |
| shifted +2.5 s | audio | low quality | −3490 ms | −990 − 2500 = −3490 ms |
| 25 fps version (+1.5 s) | audio | low quality | ×1.042709, −2540 ms | ×1.042709, −2554 ms |
| shifted +2.5 s | English external subtitle | **candidate** | −2500 ms | −2500 ms |

In v1.3.0 every audio result on these films was *low quality*, although the
audio method reproduced the known shift and the 25 fps conversion relative to
the unchanged subtitle within 14 ms. Reference subtitles classified correctly
(agreement 0.91–1.00). v1.3.1 corrects the audio assessment; see the next
section.

Resources on real media, inside the container (CPU limit 2):

| Analysis | Wall time | Container memory (anon / with page cache) | Analysis process RSS | CPU |
|---|---|---|---|---|
| Audio, 99–139 min films | 20.8–73.7 s | 337–394 / 543–831 MiB | 322–354 MiB (ffmpeg 59–62 MiB) | 1.2–1.6 cores |
| Embedded reference, 130 min, 6.5 GiB over CIFS | 62.6 s | 352 / 537 MiB | 343 MiB | 0.13 cores (reading) |
| External reference | 2.1–2.3 s | 334–383 / 522–733 MiB | 323–343 MiB | 0.9 cores |

- **Limits:** at most 22 processes. No run came near the 900 s time limit,
  and the container was never OOM-killed.
- **Temp folder:** at most 366 KiB.
- **Page cache:** the "with page cache" figure includes the reclaimable cache
  of the video just read.
- **Other requests during analyses:** median 11–26 ms, 86 ms at most.

## Real-media audio assessment correction (v1.3.1)

### Root cause

The audio method's offsets were consistent and reproducible; the quality
assessment that judged them failed on real media. Measured on 14 real media
(8 films, 6 episodes):

- **Detected speech is shorter than the subtitles' display time.**
  FFsubsync's WebRTC detector (mode 3, built for low false alarms) marks
  8–59 % of the running time as speech, while subtitles are on screen for
  34–82 % of it (they stay up after the speech ends, and the detector misses
  speech under music and effects). On every medium the detected speech was
  24–74 % of the subtitle time.
- **v1.3.0 compared the overlap with the wrong maximum.** Its agreement,
  `(overlap − density) / (1 − density)`, reaches 1 only when every subtitle
  second lies on detected speech. With less speech than subtitle time, even a
  perfect alignment can reach at most 0.14–0.42 on these media, under the
  0.4 required on 13 of 14. Measured against the speech the detector did
  find, 77–93 % of it fell under the corrected subtitles.
- **The peak margin was flattened by display time.** A subtitle that stays on
  screen after the speech fits almost as well a little later or earlier, so
  the runner-up 2 s away is close to the best fit. Films scored 1.83–2.71
  against the 2 required.
- **The offsets were consistent.** Controlled shifts and frame-rate
  conversions of each medium's own subtitle were recovered within 10 ms of
  the correction found for the unchanged subtitle, on all 14 media. Whether
  that correction is right for the unchanged subtitle only playback can tell.

**Alternatives compared** (same media, unchanged subtitles and controls):

| Audio and detector setting | Speech detected | Agreement (v1.3.1 formula) | Offsets vs current |
|---|---|---|---|
| Mono downmix, mode 3 (current) | 8–59 % (median 22 %) | 0.54–0.80 (median 0.67) | — |
| Mono downmix, mode 2 | 36–80 % (61 %) | 0.23–0.51 (0.38) | within 60 ms |
| Mono downmix, mode 1 | 51–87 % (72 %) | 0.26–0.55 (0.42) | within 60 ms |
| Centre channel only, mode 3 (9 media with 5.1 audio) | 16–68 % (30 %) | 0.52–0.71 (0.63) | within 20 ms |
| Centre channel only, mode 2 | 49–83 % (63 %) | 0.39–0.55 (0.43) | within 60 ms |

The less strict modes detect more "speech", so more of the subtitles overlap
it and v1.3.0's rules would have accepted 9 of 14 unchanged subtitles in
mode 1. But most of the extra detections are music and effects: agreement
over chance falls, so the evidence is weaker, and the offsets do not change.
The centre channel gave no consistent gain and needs a second decode or a
different downmix. **The audio processing was not changed.**

### What changed

Only the audio method's assessment (see *Quality assessment*). The overlap
and the agreement are measured against the shorter of speech and subtitle
time, with the same thresholds (50 % and 0.4). The peak margin, which display
time flattens, is no longer required. Instead, each third of the subtitle is
aligned on its own: it must keep its best fit at the correction, and the
three must line up with the start of the speech within 0.4 s of each other.
This rejects a correction that does not fit the whole subtitle when a third
or more is off by about 0.5 s or more; smaller or shorter misfits can pass.
The reference-subtitle method, the thresholds of both methods, the 100 ms
*already synchronized* limit, the publication safeguards and the audio
extraction are unchanged. An audio candidate whose correction is at most
300 ms carries a warning to check it in playback (see *Known limitations*).

### Review and remediation

The first version of the part check (each part keeps 90 % of its best fit,
above the film-wide speech density) was reviewed independently. The review
measured, on the committed fixtures and in simulation, that it accepted
misfits under about a second: a third moved by 0.8 s, a drift of about 1 s
over the running time, a short cut near the end. Subtitles shown after the
speech make each part's best fit a plateau about a second wide, so a part
off by less than that still keeps its fit. It also found that the film-wide
density is the wrong chance level for a part with denser or sparser speech
than the film, and that a part with no distinct fit was reported as having
too little speech.

One remediation pass followed:

- **Onset edges.** Each part reports the latest offset that keeps 90 % of
  its best fit, where its subtitles start to lose the beginning of the
  speech, and the three edges must lie within 0.4 s. The limit was chosen
  on the calibration set only: correct alignments measured 0.02–0.23 s, the
  boundary cases below 0.31–1.06 s. On the evaluation set, correct
  alignments then measured up to 0.32 s (the sitcom episode), which a
  0.3 s limit would have rejected.
- **Baseline.** Each part's fit is measured above the median over all
  offsets, what that part overlaps at unrelated offsets, instead of the
  film-wide density.
- **No distinct fit** is *low quality*; *insufficient* is kept for a part
  with no detected speech at any offset.
- The part correlation is padded so a search range longer than the media
  cannot alias far offsets onto the correction.

The review's boundary cases were added to the evaluation (below) and to
`tests/realmedia_eval.py`.

### Evaluation

The media were split before any rule was chosen. The rules, including the
0.4 s edge limit added after the review, were developed on a **calibration
set**: 5 films (action, drama with Portuguese dialogue, animation, two
comedies) and one sitcom episode. They were then run unchanged on an
**evaluation set**: 3 films (two dramas, a western) and 5 episodes of three
series (sitcom, drama, crime; two with E-AC-3 audio).

Each medium's speech was decoded once with the analysis worker's own code
(in the production image for E-AC-3), and every case ran the worker's
FFsubsync step, the evidence and the assessment on an application-owned copy
of the PT-BR subtitle. Library files were only read, and the videos' sizes and
modification times were checked unchanged.

- **Positive controls** (9 per medium): the unchanged subtitle, shifts of
  +1.5, −2, +5 and −5 s, the 25→23.976, 25→24 and 24→23.976 frame-rate
  conversions, and 25→23.976 with +1.2 s. A positive is right when it is
  accepted (*candidate* or *already synchronized*) with a correction that
  matches the unchanged subtitle's. (Two −5 s copies could not be made:
  those episodes' first line starts before 5 s.)
- **Negative controls** (6 per medium): the subtitle of another title or
  episode, two different cuts (+8 s from the middle, +4 s for the last
  30 %), an unsupported 0.4 % drift, a sparse 12-entry subtitle and a
  forced-like stretch of 3 % of the entries. A negative is right when it is
  not accepted.
- **Boundary cases** (8 per medium, from the review): misfits that one
  correction cannot fix but that are smaller or shorter than the negatives.
  A third of the entries 0.8 s earlier, 0.5 s later or 1 s off, a drift of
  1.5 s over the running time, +4 s for the last 10 % or 15 % of the
  entries, and an 8 % block mid-way moved by +4 s. They measure where
  detection stops.

| Set | Positives accepted, v1.3.0 → v1.3.1 | Negatives rejected, v1.3.0 → v1.3.1 | Difference from the unchanged subtitle's correction |
|---|---|---|---|
| Calibration (6 media) | 0 / 54 → **54 / 54** | 36 / 36 → **36 / 36** | at most 10 ms |
| Evaluation (8 media) | 0 / 70 → **70 / 70** | 48 / 48 → **48 / 48** | at most 10 ms |

The positives of one medium share its audio and subtitle, so they are not
independent trials: what the table shows is that on each of the 14 media all
of its positives were accepted (9 of 9, or 8 of 8 on the two episodes whose
−5 s copy could not be made). v1.3.0 accepted none.

How the negatives were rejected in the evaluation set: the other title's
subtitle as *low quality* (8); the different cuts as *ambiguous* (14, the
part after the cut fits better elsewhere) or *low quality* (2); the drift as
ambiguous (4) or low quality (4); the sparse subtitle as low quality (8);
the forced-like one as low quality (6) or ambiguous (2). Agreement alone
does not separate the cases (negatives reached 0.66, positives went down to
0.54). Every positive kept 100 % of each part's best fit at the proposed
correction, with the parts' edges within 0.32 s. No negative kept more than
68 % in its worst part, and their edges were at least 2.8 s apart.

Boundary cases rejected (not *candidate* or *already synchronized*), first
version of the part check → final:

| Boundary case | Calibration (6 media) | Evaluation (8 media) |
|---|---|---|
| A third 0.8 s earlier or 1 s off (3 cases) | 12 / 18 → **18 / 18** | 18 / 24 → **24 / 24** |
| Last third 0.5 s later | 0 / 6 → **5 / 6** | 0 / 8 → **6 / 8** |
| Drift of 1.5 s over the running time | 3 / 6 → **5 / 6** | 0 / 8 → **8 / 8** |
| Last 10 % or 15 % of the entries +4 s (2 cases) | 8 / 12 → **0 / 12** | 2 / 16 → **0 / 16** |
| 8 % block mid-way +4 s | 4 / 6 → **4 / 6** | 6 / 8 → **6 / 8** |

- A misfit spread over a third of the subtitle or more is now rejected down
  to about 0.5 s.
- **A short cut near the end is not detected.** The first version's
  rejections of these came from the film-wide chance level, not from
  detecting the cut: with fewer of its lines matching, the end third's best
  fit fell under the film's average speech density, and it was reported as
  having too little speech. With the corrected baseline the end third still
  fits best at the correction, and the result is *candidate* or *already
  synchronized* although the last 10–15 % of the lines are 4 s late.
- The 8 % blocks were stopped by the cross-check (*failed*), not by the
  assessment. The moved block overlaps the lines after it, so FFsubsync's
  output does not match the application's, line by line.
- The edge limit did not change the outcome of any positive or negative
  control.

**Reference subtitles (regression):** 60 reference-subtitle cases on 12 of
the media (the PT-BR subtitle against the English one: unchanged, +2.5 s,
25 fps; the other title's English subtitle; a forced-like English
reference) gave the same classification, reasons and agreement as v1.3.0,
before and after the remediation. The positives were accepted with exact
corrections, and every negative was low quality.

**Consistency check:** the English subtitles of the same 12 releases,
aligned to the audio, were all accepted (v1.3.0: all low quality) with the
same corrections as the PT-BR subtitles, within 10 ms once the 0–60 ms
difference the reference method found between the two subtitles is taken
into account. Most PT-BR subtitles here share the English timing, so this
confirms that the method is consistent, not that the timing is right.

**Unchanged subtitles** (measured, not verified in playback):

| Medium | Set | Speech / subtitle time | v1.3.0 | v1.3.1 | Correction | Edges apart |
|---|---|---|---|---|---|---|
| Action film, 5.1 | calibration | 8 % / 34 % | low quality (0.12) | candidate (0.66) | +110 ms | 0.06 s |
| Drama, 5.1, Portuguese dialogue | calibration | 18 % / 55 % | low quality (0.10) | already synchronized | +70 ms | 0.03 s |
| Animation, stereo | calibration | 14 % / 39 % | low quality (0.17) | already synchronized | −40 ms | 0.02 s |
| Comedy, 5.1, music | calibration | 20 % / 54 % | low quality (0.16) | already synchronized | −50 ms | 0.03 s |
| Comedy, stereo | calibration | 23 % / 55 % | low quality (0.13) | already synchronized | +40 ms | 0.02 s |
| Sitcom episode, 5.1 | calibration | 51 % / 82 % | low quality (0.13) | candidate (0.60) | +280 ms | 0.23 s |
| Drama, stereo | evaluation | 25 % / 58 % | low quality (0.17) | candidate (0.71) | +200 ms | 0.06 s |
| Drama, stereo | evaluation | 13 % / 51 % | low quality (0.09) | candidate (0.66) | −990 ms | 0.05 s |
| Western, stereo | evaluation | 31 % / 52 % | low quality (0.32) | already synchronized | +90 ms | 0.05 s |
| Sitcom episode, 5.1 | evaluation | 59 % / 81 % | low quality (0.20) | candidate (0.57) | +940 ms | 0.32 s |
| Drama series episode, 5.1 | evaluation | 12 % / 39 % | low quality (0.14) | candidate (0.67) | −190 ms | 0.12 s |
| Drama series episode, 5.1 | evaluation | 22 % / 54 % | low quality (0.17) | candidate (0.70) | −230 ms | 0.13 s |
| Crime series episode, 5.1 | evaluation | 28 % / 54 % | low quality (0.26) | candidate (0.78) | +700 ms | 0.06 s |
| Crime series episode, 5.1 | evaluation | 26 % / 51 % | low quality (0.28) | candidate (0.80) | +800 ms | 0.01 s |

The figures in brackets are the agreement; *edges apart* is the spread of
the three parts' onset edges (at most 0.4 s). Whether the subtitles of the
releases with corrections of 0.7–1 s really are that far off is **not
known**: only playback can tell. Corrections up to 0.3 s can be a deliberate
lead-in rather than an error (see *Known limitations*).

**Synthetic fixtures** (committed tests, `tests/sync_fixtures.py`): the
recorded dialogue is spread over 7 minutes, with a music bed and noise
between and under it. On one fixture the dialogue is only in the centre
channel of 5.1 audio; on the other a music bed runs under it in one channel.
Its subtitles stay on screen 1.2 s after each line (at least 2.5 s). v1.3.0
rejects the correct alignment of the surround fixture (low agreement), and
of the music fixture only narrowly (peak margin 1.99 against the 2
required). v1.3.1 classifies the fixture as already synchronized, finds a
2.5 s delay and a 25 fps conversion within 130 ms of the true timing, and
rejects an unrelated subtitle (*low quality*), a different cut, a third of
the subtitle moved by 0.8–1 s and a ×1.004 drift (*ambiguous*).

### Resources

The v1.3.0 image and the v1.3.1 candidate were run one after the other on the
same cases, in disposable containers with the compose limits (1 GiB, 2 CPUs,
256 pids, read-only root). Real library folders were bound read-only from the
NAS; the controlled cases used an application-owned copy of a film's
soundtrack on local disk. Each analysis read the video once (the NAS bytes
read equalled the file size in both versions); nothing was applied.

| Analyses (v1.3.0 → v1.3.1) | Wall time | CPU time | Worker peak RSS | Container memory, anonymous |
|---|---|---|---|---|
| Audio, 3 films of 110–136 min (NAS) | 22–34 s → 23–34 s | 32–53 s → 33–54 s | 330–342 → 330–342 MiB | 357–376 → 368–381 MiB |
| Audio, 3 episodes of 21–59 min (NAS) | 7–20 s → 7–20 s | 10–26 s → 10–26 s | 87–202 → 66–202 MiB | 130–206 → 132–228 MiB |
| External reference subtitle | 2.2 s → 2.2 s | 2 s → 2 s | 342 → 340 MiB | 364 → 376 MiB |
| Audio, 3 controlled copies, 130 min (local) | 26 s → 24–26 s | 40 s → 38–40 s | 342–353 → 340–350 MiB | 380–391 → 338–380 MiB |
| Audio, synthetic 183 min | 36 s → 38 s | 56 s → 60 s | 570 → 568 MiB | 600 → 600 MiB |
| Audio, synthetic 237 min (the default limit is 240) | 40 s → 43 s | 66 s → 70 s | 602 → 599 MiB | 642 → 614 MiB |

- The beginning · middle · end check reuses the detected speech; it took
  0.02–0.4 s per analysis of a film and about 0.6 s at 4 hours. The engine
  time of the two versions differed by −1.8 to +2.9 s per case, which is the
  run-to-run variation here.
- Unchanged: processes (at most 22), temp folder (at most 458 KiB), ffmpeg
  (56–63 MiB), the sequential job model, and response times of other
  requests during analyses (median 11–23 ms).
- With page cache, container memory peaked at 847 MiB (the 237-minute case)
  and was never OOM-killed. No container logged an error, and every
  subtitle and video was unchanged afterwards.

**Final candidate** (after the remediation, the same 12 cases and limits):

- Every case gave the same classification and correction as the first
  v1.3.1 build, except the other film's subtitle, now *low quality* instead
  of *insufficient*. The synchronized copies were byte-identical.
- Films 20–34 s with the worker at 330–342 MiB; episodes 6–20 s; the
  external reference 2.7 s. Each analysis read the video once.
- The 237-minute file took 52.5 s, worker 601 MiB, container 615–642 MiB
  anonymous and at most 828 MiB with page cache. Run back to back on it,
  v1.3.0, the first and the final v1.3.1 took 53.1, 52.7 and 52.5 s. All
  three were slower than in the first comparison (40–43 s), so the
  difference is the host, not the version.
- The part checks take 0.15 s at 4 hours, half the first version's time:
  the padding fix also makes the transform shorter.
- Both long synthetic files are assembled from looped audio and drift
  slightly against their subtitles. Their parts' edges are 0.26 s and
  0.35 s apart, matching the change in each part's best offset from
  beginning to end, and both remain candidates.

### Repeating the evaluation locally

`tests/realmedia_eval.py` runs the controls above on your own media, with
the application's code and without writing to the library:

```sh
# media.tsv, outside the repository: key<TAB>video<TAB>subtitle[<TAB>other episode's subtitle], one per line
uv run python -m tests.realmedia_eval ~/eval/media.tsv ~/eval/results.jsonl 2>/dev/null
```

Each medium is decoded once (about 10–100 s on an M1 for 20–140 minutes),
then each case takes 1–2 s. Since v1.4.0 each row also has the localized
result (`localized`, one letter per section in `localized_sections`), the
review tier of a candidate and `new_overlaps` (overlapping entries the copy
has beyond its original: the localized cases must have none). Positives and negatives are counted as expected
or WRONG; the boundary cases are counted as accepted or rejected, since some
are accepted by design. Keep the list, the results and any copies out of
Git: they name your media. Use separate lists for media used to adjust
anything and media used to judge it. The tool cannot show whether the
unchanged subtitles are right; for that, play the video (see *Playback
acceptance*).

### Playback acceptance

A classification is evidence, not proof that the subtitles match the
dialogue. Before a real replacement:

1. Download the synchronized copy from the result (**Download synchronized
   copy**). The library file is not changed.
2. Play the video with the **original** subtitle at the three preview
   entries (beginning, middle, end). Note whether the text appears early,
   on time or late against the voice.
3. Load the downloaded copy as an external subtitle in the player and check
   the same three moments. Check a dialogue-heavy scene as well.
4. Apply only if the copy is clearly better at all three moments.

**Product-owner playback acceptance of v1.3.1 (2026-12-05).** The product
owner compared the original subtitles with the v1.3.1 synchronized copies
of three media from the evaluation, in playback, outside the library:

| Medium | Correction | Beginning | Middle | End | Final minutes |
|---|---|---|---|---|---|
| Feature film | −990 ms | better | better | better | better |
| Sitcom episode | +940 ms | better | better | better | better |
| Drama-series episode | +700 ms | better | better | better | better |

Twelve of twelve checkpoints improved; none was worse or inconclusive, and
there were no other observations. This accepts the perceptual quality of
these three corrections. It does not show that every audio candidate is
right, and no library subtitle was replaced for it.

## Localized consistency verification (v1.4.0)

The global assessment above decides whether **one** offset and one speed fit
the subtitle as a whole. It cannot see a stretch of a few percent of the
entries that needs another correction: in the hybrid-sync research, v1.3.1
accepted 53 of 53 end cuts (the last 10–15 % of the lines 4 s early or late)
on the media where it accepted the subtitle at all, and most short blocks
moved by 4 s ([research report](research/hybrid-auto-sync-feasibility.md)).
v1.4.0 adds a **separate localized assessment** to the audio method. It does
not change the correction, the global classification or any threshold of
the global assessment. It never makes a rejected result applicable.

It reuses the speech the analysis has already detected: no second decode, no
extra NAS read, no model, no new process or service. Whisper, speech
recognition and text matching are not part of v1.4.0.

### How sections are built

1. The subtitle is corrected (offset and speed) exactly as the synchronized
   copy would be, so every entry has its time **on the video**.
2. **Windows** of 5 % of the entries (at least 8), overlapping by half, each
   aligned on its own against the detected speech over ±8 s. Each window
   reports its best fit, the median fit over all shifts (what unrelated
   offsets give), the shift of the best fit, and how much of its best
   above-median fit it keeps within 0.3 s of the correction.
3. A window **disagrees** with the correction when it keeps less than 30 % of
   its best fit there **and** that best fit lies at least 2 s away. A window
   with less than 3 s of subtitle time, or mostly outside the video, is not
   measured. A window that fits no offset better than unrelated ones (no
   speech nearby, or speech everywhere) is not measured either.
4. The **sections** shown are consecutive runs of about 5 % of the entries
   (about 20 per subtitle; at least 8 entries each). Their start and end are
   the corrected times of their first and last entries, so a section is as
   long on the video as its dialogue, not a fixed share of the running time.
   A window covers a section when they share at least half a window step.

The rule, the 5 % windows and both thresholds are the research's method B,
chosen on calibration media only (two films and a dense sitcom) and
evaluated unchanged on five other media. Nothing was tuned for v1.4.0.

### Classifications

| Localized result | Meaning | Globally accepted candidate |
|---|---|---|
| **Locally consistent** | Every measured window keeps its fit at the correction. Not a guarantee of perfect timing | Preview, download, confirmed replacement; eligible for batch approval |
| **Potential localized mismatch** | Two consecutive (overlapping) windows disagree: that part fits the speech clearly better at another offset | Preview and download only. Replacement is not offered, and no acknowledgment overrides it. Inspect it in playback, try another reference, or adjust manually |
| **Ambiguous localized evidence** | Only isolated windows disagree. Dense dialogue does this: a window fits many offsets almost equally | Preview and download; replacement only after an individual review and an explicit acknowledgment; never in a batch |
| **Insufficient localized evidence** | Fewer than half of the windows could be measured, or a section has no measured window at all (no detected speech near it, or past the end of the media). Missing evidence is not a successful check | As *ambiguous* |
| **Localized verification not performed** | Recorded before v1.4.0, under another policy version, or the measurement failed | Preview and download only; analyze again before replacing |

Two departures from the research rule, both conservative:

- A mismatch wins even when fewer than half of the windows could be
  measured. The research reported *insufficient* first; v1.4.0 never hides
  measured disagreement behind missing evidence elsewhere. On the evaluation
  below this changed 2 of 487 cases, both unrelated subtitles that the
  global assessment rejects anyway.
- A section without any measured window makes the result *insufficient*,
  even when more than half of the windows were measured. The research rule
  would call it consistent, so a stretch without detected speech at the end,
  or entries past the end of the media, could hide an end cut. This was
  added after the independent review (below); it changed none of the 499
  evaluation cases, none of which had such a section among the accepted ones.

Silence alone is never a mismatch: a window without speech near it is "not
measured".

Reference-subtitle analyses (external or embedded) are **not** checked
locally and keep their v1.3 behaviour. Results that the global assessment
rejects show "not used: alignment rejected": the localized result does not
explain a rejected alignment.

### Review and batch rules

All of these are enforced by the server. Disabled buttons only mirror them.

- **One result** (Auto Sync dialog): *Apply with backup…* for a consistent
  result. For an ambiguous or insufficient one the button reads *Review and
  apply with backup…*. Its plan states the localized result, and confirming
  requires an extra checkbox acknowledging that localized synchronization
  could not be verified. The server refuses the confirmation without it
  (`review_acknowledged`, HTTP 409). The acknowledgment is recorded in the
  job's parameters and log.
- **Batch review**: a *Localized* column shows each result and what it
  allows: *Eligible for batch approval*, *Individual review required*,
  *Replacement not offered*, *Analyze again* or *Not applicable*. Only
  eligible results can be selected. An apply plan with several analyses
  skips every result that needs individual review ("open this result and
  apply it on its own"), so a batch confirmation cannot acknowledge one.
  Each is opened with **Review** and applied on its own from there.
- **Right before replacing**, the apply job checks the stored result again.
  A result that needs individual review is replaced only by a job whose
  confirmation acknowledged that very analysis; a mismatch or an older
  analysis is never replaced. Everything else (backup, hashes, reference and
  video identity, expiry, idempotency, restoration) is unchanged.
- The browser never sends a classification: plans and confirmations name an
  analysis, and the server reads its stored result.

### Reading the result

The result shows the **global alignment** (classification, offset, speed,
agreement, the three parts) and, separately, the **localized consistency**: a
summary, a timeline of the sections on the video's running time, and the
details of a section. "Fits 4.0 s later" means that the section's lines fit
the speech best 4 s after where the correction puts them: they appear about
4 s too early in the synchronized copy ("earlier": too late). Each section
is a button (Tab, then Enter or Space)
and has its own pattern and label, not only a colour: solid for consistent,
diagonal stripes for a potential mismatch, vertical stripes for ambiguous,
fine hatching for insufficient. Grey gaps are stretches without subtitle
entries. The details give the section's entries and video time, the
localized result and its reason, how far away the section fits best, the
detected speech under its subtitle time and, for sections to check, a
**playback checkpoint**.

To inspect a suspicious part: download the synchronized copy, play the
video from the checkpoint with that copy loaded, then with the original.
A potential mismatch typically shows as lines consistently early or late by
about the deviation shown, from a scene change onwards. If only that part is
off, the subtitle is probably for another cut: look for one that matches the
release, or adjust it manually (Auto Sync does not correct parts separately).

### Evaluation of the implementation (2026-12-05)

The production code (worker measurement, application classification and
the unchanged global assessment) was run on every case of the research:
8 media, PT-BR and English subtitles, 499 cases, built by
`tests/realmedia_eval.py` from in-memory copies. It reused the speech that
the worker's own extraction had decoded once per medium. Calibration media
F2, F4, E1; evaluation media F1, F3, F5, E2, E3 (the research's split). Every
localized case is **structurally valid**: 0 of 160 has more overlapping
entries than its original, 0 failed the cross-check, and none was rejected
as *failed*. Detection therefore comes from the localized check, not from a
structural safeguard.

| Cases the global assessment accepted | Consistent | Ambiguous | Insufficient | Potential mismatch |
|---|---|---|---|---|
| Correct alignments (124 of 144; 2 cannot be built, 18 rejected on one sparse film) | 106 | 18 | 0 | **0** |
| End cuts, last 10 % or 15 % moved ±4 s (53 of 64) | 0 | 0 | 0 | **53 (100 %)** |
| Short blocks, 4 % of the lines moved ±4 s (82 of 96) | 24 | 40 | 0 | 18 |
| Other boundary cases (10 of 96) | 2 | 4 | 0 | 4 |
| Negatives: other title, other episode, other cut, drift, sparse, forced-like (0 of 99) | — | — | — | — |

- **End cuts**: 12 of 12 and 11 of 11 on the calibration media (PT-BR,
  English), 16 of 16 and 14 of 14 on the evaluation media. Counting the
  cuts the global assessment rejected too, 62 of 64 are localized
  mismatches.
- **Correct alignments**: no false mismatch. All 18 ambiguous ones are the
  dense-dialogue sitcom (E1, calibration; speech in 57 % of its running
  time), whose 9 positives per language are all ambiguous. The other
  sitcom (E3, evaluation) kept all of its. Of the 117 positives that are
  *candidates*, **101 are eligible for ordinary (batch) approval** and
  **16 only for individual review** (7 more are *already synchronized*).
  As in the research, this is 85 % (106 of 124) locally consistent, under
  the 95 % target. Individual review is not acceptance.
- **Short blocks**: 18 of 82 caught, 40 ambiguous (individual review), 24
  not detected.
- **Negatives**: none globally accepted, so none applicable; localized
  results cannot change that.
- **Fidelity to the research**: the same classification as method B in 485
  of 487 cases. The 2 differences are the precedence rule above. The global
  outcome, offset and speed were identical in every case. The independent
  review also compared the worker's window measurements with the research
  functions on 1,156 synthetic windows: identical.
- **After the remediation** (unmeasured sections, fail-closed status
  checks), the whole evaluation was run again: all 499 classifications,
  corrections and review tiers were identical.
- **Reference subtitles (regression)**: 40 reference-subtitle cases on the
  8 media (PT-BR against English: unchanged, +2.5 s, 25 fps; another
  title's English subtitle; a forced-like reference) gave identical
  classifications, reasons, warnings, agreement, offset and speed with the
  v1.3.1 and v1.4.0 code, and no localized result.

Positives of one medium share its audio and subtitle, so these are 8 media,
not 124 independent trials. The true timing of the unchanged subtitles is
not known without playback.

### Resources

- Localized measurement: 0.001–0.158 s per case (median 0.093 s) on the 497
  analyzed cases; 0.47 s and 20 MiB of allocations on a synthetic
  4.4-hour timeline with 3,600 entries.
- A real analysis of a 2-hour film (890 entries) through the production
  worker: 46.5 s in all, of which 0.11 s localized; the video was read once
  (NAS bytes read: 0.994 of the file size); largest process 327 MiB (v1.3.1:
  330–342 MiB for films); localized allocations at most 14 MiB, after the
  FFsubsync step. A 22-minute episode: 8.4 s, 0.03 s localized.
- No dependency, schema, configuration, container limit, process or
  service changed. Results are stored in the existing analysis record.

**Production envelope (2026-12-06).** The arm64 release candidate ran in
disposable containers with the production compose limits (1 GiB memory,
2 CPUs, 256 pids, read-only root, 64 MiB `/tmp`), each with its own data:

| Analysis (audio) | Wall time | CPU (of 2) | Container memory, with page cache | Anonymous | Localized | Temp files | Video read |
|---|---|---|---|---|---|---|---|
| 130-min film, library read-only from the NAS, v1.4.0 (3 runs) | 25.8–27.1 s | 0.73–0.77 | 528–1017 MiB | 362–382 MiB | 0.12 s | < 0.3 MiB | 1.00× the file |
| Same, v1.3.1 (3 runs) | 25.9–26.1 s | 0.75–0.77 | 710–884 MiB | 340–382 MiB | — | < 0.3 MiB | 1.00× |
| 2-hour film, NAS read-only, v1.4.0 (2 runs) | 31.2–31.4 s | 0.64 | 699–1024 MiB | 341–359 MiB | 0.11 s | 0.15 MiB | 1.008× |
| Same, v1.3.1 | 30.4 s | 0.61 | 867 MiB | 371 MiB | — | 0.15 MiB | 1.008× |
| 130-min film, local copies (consistent, end cut, muted stretch) | 20.6–21.6 s | 0.78–0.81 | 771–865 MiB | 347–380 MiB | 0.13–0.14 s | < 0.3 MiB | local |
| Sitcom episodes, local copies | 5.3–6.3 s | 0.62–0.65 | 615–743 MiB | 129–147 MiB | 0.03 s | < 0.1 MiB | local |

- No analysis was OOM-killed or failed. The memory the application holds
  (anonymous) is the same in both versions. The page cache of reading a
  1 GB video varies from run to run. In the first v1.4.0 container, right
  after its first library scan, it filled the container to the 1 GiB limit
  and the kernel reclaimed cache (memory events `max` 250 and 316, no
  `oom`). The results were unchanged, and three later v1.4.0 runs stayed
  at 528–699 MiB.
- The classifications matched the evaluation: the accepted film consistent
  (−990 ms, 40 of 40 windows), its end-cut copy a potential mismatch in the
  last 3 sections, the copy with 12 % of the audio muted *insufficient* (1
  section unmeasured), a dense sitcom episode moved by 1.5 s ambiguous, the
  other episode consistent. The 2-hour film is *low quality* in both
  versions (its global result is unchanged).
- Cancelling a running analysis left no process or temporary file.

### Independent review

The implementation had one review, by another model from the same vendor.
That model did not have the implementation's conversation. It is not a human
or a different organization, so its independence is limited. It reproduced
the research measurements exactly and found the server enforcement sound.
Its findings and what was done:

- A stored localized status the policy did not know was treated as
  applicable at plan time while shown as blocked: now every check fails
  closed (*not evaluated*). Not reachable without editing the database.
- An unmeasured tail (no detected speech, or entries past the end of the
  media) could hide an end cut: such sections now make the result
  *insufficient* (see the departures above).
- A mismatch section could show the deviation of a nearby isolated window:
  it now shows the deviation of the consecutive run.
- The global badge of a blocked result looked like a recommendation: the
  result now labels *Global* and *Localized* visibly and drops the offset
  highlight when replacement is not offered.
- Smaller items: the measurement error no longer carries file paths;
  timeline buttons always report their pressed state; the evaluation tool's
  overlap count includes entries nested in a long one; a test over-stated
  what synthetic dense dialogue shows; rollback notes (below and in the
  runbook).
- Not changed: a 4 % block is often missed (documented above); section
  "entries" are positions in time order, which equal the cue numbers of an
  ordered SRT.

### Compatibility

- The localized result is stored with each analysis (`result_json`,
  policy version 1); no database migration.
- **Audio analyses recorded by v1.3.x** show *Localized verification not
  performed* and cannot be applied: analyze again. Their downloads and
  history are unchanged, and nothing about earlier replacements is
  re-judged. Backups and restoration are unchanged.
- Reference-subtitle analyses of any version behave as before.
- **Rolling back to v1.3.x**: v1.3.x ignores the localized result. Run
  `subtitle-web prepare-rollback` with the application stopped first: it
  discards the audio candidates v1.4.0 restricts and expires unconfirmed
  apply plans ([deployment.md §14f](deployment.md#14f-update-to-v140-localized-sync-verification)).

### Known false positives and false negatives

- **Dense dialogue** is reported *ambiguous* rather than consistent (E1:
  every correct alignment). It needs an individual review.
- **Short stretches** (a 4 % block) are often only ambiguous or missed; the
  check needs two consecutive windows to disagree.
- **Short subtitles** (under about 160 entries) have windows of 8 entries,
  more than 5 %: on the 37-entry test clip, the last 15 % moved by 4 s was
  ambiguous or not detected.
- **Deviations under 2 s** are not reported; the global assessment still
  judges them as before. Deviations of more than 8 s fall outside a
  window's search (only 4 s was evaluated).
- **Sparse speech** (few detected lines) gives *insufficient* or
  *ambiguous* results; a window with one heard line can fit it to another.
- **Parts without detected speech** (a long silent or music-only stretch, or
  subtitle entries past the end of the media) are *insufficient*, never
  consistent, so they need individual review even when the rest agrees.
- **Music, singing and effects** detected as speech can make a window fit
  elsewhere; isolated ones give *ambiguous*.
- All localized errors evaluated are synthetic (moved by line index). Real
  different cuts may behave differently. A consistent result does not
  guarantee perfect playback.

## Advanced Speech Verification (v1.4.1)

An **optional, user-initiated** third check of an audio result, next to the
global alignment and the localized consistency. It listens to what is said:
[whisper.cpp](https://github.com/ggml-org/whisper.cpp) recognizes the English
dialogue in **six 30-second samples** of the analyzed audio stream, and the
recognized words are matched to the subtitle's lines in the same samples. If
matched lines in one sample start at a clearly different time than in the
others, part of the subtitle does not follow the correction.

It is the method the [Hybrid Auto Sync research](research/hybrid-auto-sync-feasibility.md)
called **E** (sampled text verification), with its rule and thresholds
unchanged. It never changes the correction: no offset, no speed, no
threshold of the global or localized assessment.

### When it is available

| Subtitle | Audio | Result |
| --- | --- | --- |
| English | English (stream tagged `eng`/`en`) | verified directly |
| PT-BR | English | verified **through an English subtitle** of the same media whose timing is the candidate's, cue for cue (below) |
| PT-BR | English, no such English subtitle | *needs a reference*: not verified |
| any | not English, or untagged | *unsupported*: Portuguese speech recognition was not validated |
| Generic Portuguese, other languages | — | *unsupported* |

Only a **globally accepted candidate** of the audio method can be verified,
while it is stored (not expired, discarded or applied), and only from an
analysis made by v1.4.1 or later (it keeps the detected-speech timeline the
samples are chosen from; older analyses: analyze again). A rejected
alignment is never offered: speech verification never recovers it.
Reference-subtitle analyses are unchanged.

The feature is off unless the server enables it and runs the separate
speech worker ([deployment.md §14g](deployment.md#14g-advanced-speech-verification-v141-optional)).
The result section then reads *Not enabled on this server* or
*Unavailable* with the reason (worker not running, model missing or not the
pinned one).

### PT-BR through an English reference

A PT-BR subtitle cannot be compared with English speech. Translations
usually keep their source's timing, cue for cue (7 of 8 PT-BR subtitles in
the research). The verification therefore reads the **English text at the
PT-BR candidate's timestamps**, but only when an English subtitle of the
same media has that timing:

* same number of cues, both in time order;
* one offset and one of Auto Sync's speeds map **every** English start and
  end onto the candidate's within **20 ms**: the English file has the PT-BR
  file's original timing (the analysis's correction maps it), already has
  the corrected timing, or another single transformation fits every cue.

Missing or additional cues, a stretch timed differently, another cut or
another episode: no relationship, nothing is transferred, and the reason
names the first differing cue. File names, durations, language codes, cue
counts or a few matching timestamps are never enough. Forced English
subtitles are not used. When several English files qualify, the one this
application translated the PT-BR subtitle from (same file and content) is
preselected. This verifies **timestamps**, never translation accuracy. If
the English reference changes after a verification, the result is shown as
no longer describing the inputs.

### How it works

1. **Sampling.** Six targets at 5, 25, 50, 75, 90 and 97 % of the
   candidate's lines. Near each (±2 % of the lines; −6 % … +3 % if nothing
   qualifies) the 30-second window starting 2 s before a line with the
   most detected speech × subtitle time is chosen (at least 5 lines and 5 s
   of speech). Windows past the end of the media are left out (the
   3-minute test clip has five). The speech timeline comes from the
   analysis itself (stored compressed: 25 KB for a 2.3-hour film, 6 KB for a 22-minute episode), so nothing is
   decoded again.
2. **Cutting.** The application cuts each sample from the analyzed audio
   stream: one ffmpeg run that seeks to it and decodes 30 s of that stream
   only, to 16 kHz mono WAV (≤ 2 MiB each), through the same safe file
   access as the analysis (no symlinks, a descriptor) and the same
   resampling, so sample time is video time.
3. **Recognition.** The speech worker, a separate container without
   network, runs `whisper-cli` per sample: model `ggml-base.bin`, English,
   greedy decoding, CPU only, 2 threads, DTW token timestamps
   (`-l en -ojf -ng -bs 1 -bo 1 --dtw base -nfa`).
4. **Matching** (`speech/matching.py`). Each subtitle line in the sample
   (normalized; at least 2 words and 8 characters; markup, SDH notes and
   speaker labels removed) is compared, in order, with runs of recognized
   words starting within 10 s of it; the most similar run counts when its
   character similarity is at least 0.6. A match's difference is its first
   word's DTW time minus the line's start.
5. **Rule.** A sample with at least 2 matches is *usable*; its median
   difference is compared with the median of all matches.

| Result | When |
| --- | --- |
| **Potential textual timing mismatch** | a usable sample's median is **≥ 1.5 s** from the overall median; or (product addition, below) the overall median itself is ≥ 1.5 s from zero |
| **Supported by sampled dialogue** | no mismatch, at least **4** usable samples |
| **Insufficient evidence** | fewer than 6 matches or 2 usable samples; or no mismatch with fewer than 4 usable samples |
| **Unsupported** | the inputs are outside the supported scenarios (above) |
| **Not evaluated** | never run, or the earlier result no longer describes the inputs |
| **Verification failed / cancelled** | did not finish; changes nothing |

Every count is shown as counted (samples, usable samples, matched lines,
medians); there is no confidence percentage.

Three narrow departures from the research code, each a product correctness
requirement, all evaluated below: a recognized word is evidence for one line
only (the research let overlapping runs share words); a leading upper-case
speaker label (`JOHN: …`) is removed like SDH notes; and, because the rule
compares samples with each other, a subtitle off by the same amount in every
sample would look consistent, so an overall median of 1.5 s or more is also a
mismatch (correct alignments had overall medians of +0.2 to +0.4 s: DTW
timestamps are slightly late).

### What it allows

| Speech result | Effect |
| --- | --- |
| Potential textual timing mismatch | **blocks replacement** and batch approval of this synchronized version; preview and download stay |
| Supported, insufficient, unsupported, not evaluated, failed, cancelled | **none**: the global and localized assessments decide, exactly as without it |

A supportive result never makes a result applicable, never restores batch
eligibility, never removes an individual review and never overrides a
localized mismatch or a global rejection. Results that need individual
review can be verified for information; they still need it.

**Persistence.** A mismatch belongs to the synchronized version it was found
in: the library, the subtitle's analyzed content and the synchronized
content (both by SHA-256). Every analysis of that version is blocked, by any
method, including later analyses of the same subtitle against the audio,
another stream or a reference subtitle (they are created *blocked*), and the
record survives retries, cancellations, discarding, expiry and restarts.
Renaming the subtitle, or touching, renaming or re-copying the video, does
not change the version. **A fresh analysis is one that proposes a different
version**: the subtitle's content changed, or the analysis finds another
correction. A replaced video that yields exactly the same correction stays
blocked (on purpose). There is no override; adjust the timing manually or
replace the subtitle. Failed or cancelled verifications never remove a
mismatch.

Blocked analyses have the stored status `blocked`, so releases before
v1.4.1, which offer replacement only for `finished` analyses, refuse them as
well. The apply job checks again right before the backup and replacement.

### Running it

In the Auto Sync dialog (or **Review** in a batch result), the section
*Advanced speech verification* shows availability, the scenario, for PT-BR
the English references with the reason each one qualifies or not, and
**Run advanced verification**. It runs as a job (`Advanced speech
verification: <file>`, *Local processing*) with progress *Cutting audio
sample i of 6* then *Analyzing audio sample i of 6*, and can be cancelled
from the section or the Jobs page. It takes about half a minute on the Mac Mini (32–34 s for a 130-minute film and a 22-minute episode).

Ordering with the rest of the application: jobs run one at a time, so a
verification never runs beside an analysis, an apply job or a translation.
Only one verification can be queued or running; one cannot start while an
apply job for the same result is unfinished, and an apply plan for a result
cannot be confirmed while its verification is queued or running (both
checked in the transaction that creates the job). Repeating a finished
verification with the same inputs is refused.

The result shows the counts, a timeline of the samples on the video
(colour, pattern and text per sample), a table of the samples (video time,
result, matched lines, median), up to six matched lines per sample (subtitle
text, what was heard, difference), and how it was decided (rule, model and
its SHA-256, whisper.cpp version and commit, timings).

### What is stored

One record per attempt (`speech_verifications`): status, result, counts,
per-sample medians, the inputs' identities (analysis, subtitle and candidate
hashes, video identity, stream, reference file and hash, relationship),
algorithm version, model and runtime. Never audio or full transcripts. Up to
six matched lines per sample are kept as evidence while the analysis is
stored, then removed; the verdict and counts (no dialogue) are kept, so a
mismatch keeps blocking. Audio samples and recognizer output exist only in
the spool during the job and are deleted afterwards (and at startup).

### Evaluation (2026-12-06)

**Algorithm level: the research reproduced with the product code.** The
product's matching, rule and sampling (`subtitle_web.speech`) were run on the
research's frozen artifacts: the 48 sample windows, their base-model
transcripts and every English case the research scored (the cases were
regenerated with the research script from the stored speech timelines; every
global outcome came out as recorded).

| | Research (stored) | Product code, research rules | Product code, product rules |
| --- | --- | --- | --- |
| Positives kept (accepted by the global check) | 27 / 27 + 26 / 26 = **53 / 53** | 53 / 53 | 53 / 53 |
| End cuts caught | 11 / 11 + 11 / 11 = **22 / 22** | 22 / 22 | 22 / 22 |
| 4 % blocks caught | 2 / 17 + 12 / 18 = **14 / 35** | 14 / 35 | 14 / 35 |
| Other boundary cases caught | 0 / 2 + 1 / 2 | 1 / 4 | 1 / 4 |

(calibration + evaluation media). The product code in research mode gave the
research's verdict on every one of the 114 cases, and the three product
departures changed none. Transcript reading gave the same words in 48 of 48
windows; window selection matched the research's selection code in 48 of 48
on the same input. Only English media are counted (F1 has Portuguese audio,
which is unsupported). Nothing was tuned: the thresholds are the research's.

**Product level, synthetic clip** (real ffmpeg sample cutting, real worker
container with the pinned model and whisper.cpp build, no network; the
3-minute clip gives 5 samples):

| Case | Global / localized | Speech verification |
| --- | --- | --- |
| English subtitle, 3.2 s early | candidate / consistent | supported: 30 lines in 5 of 5 usable samples, overall median +0.17 s; replacement offered as before |
| PT-BR subtitle (25 fps, 3.2 s early) through its English source | candidate / consistent | relation *same as original* (every cue within 20 ms); supported, 30 lines |
| English, last part 2.5 s later (accepted globally) | candidate | **mismatch**: sample 5 −2.42 s from the others; blocked, download kept |
| English, last third 4 s later / last part 2 s later | rejected globally | not offered |

**Product level, real media on the Mac Mini** (controlled, mistimed copies
of the subtitles in a scratch library; media copied locally, the NAS
untouched; the last four rows ran the release-candidate application and
worker containers under the compose limits):

| Medium | Global / localized | Speech verification |
| --- | --- | --- |
| 22-minute dense episode (57 % speech) | candidate / ambiguous (individual review) | supported: 78 of 82 lines in 6 of 6 usable samples; **still individual review** |
| 130-minute film | candidate / consistent | supported: 46 of 51 lines in 6 of 6 usable samples |
| 139-minute film with an untagged audio stream | candidate / consistent | **unsupported**: the stream's language is not recorded |
| Same 22-minute episode, PT-BR subtitle 2.5 s early, English subtitle as reference | candidate / ambiguous (individual review) | relation *transformed* (one 80 ms offset maps all 573 cues); supported: 78 lines in 6 of 6 samples; **still individual review** |
| Same 130-minute film, PT-BR subtitle 2.5 s early, English subtitle as reference | candidate / consistent | relation *same as candidate* (1,657 cues); supported: 46 lines in 6 of 6 samples |
| Same film, English copy 2.5 s early with one 60-second block 3 s later at mid-film | candidate / **consistent** (ordinary, batch-eligible) | **mismatch**: sample 3 −2.96 s from the others; blocked server-side (a plan made earlier is refused at confirmation), download kept; analyzing again stays blocked; a cancelled and an interrupted (restart) verification changed nothing |
| Same block in the PT-BR copy, through the English copy | candidate / consistent | relation *transformed*; **mismatch**: sample 3 −2.94 s; blocked |

### Resources (ARM64, Mac Mini, 2026-12-06)

Worker container under its compose limits (2 CPUs, 768 MiB, no swap), two
threads:

| | 22-min episode | 130-min film |
| --- | --- | --- |
| Total time (cut + recognize) | 34.2 s | 32.5 s |
| Cutting six samples | 1.3 s | 1.3 s |
| Recognition | 31.7 s (5.0–6.2 s per sample) | 29.9 s (4.8–5.2 s per sample) |
| Worker CPU time | 59.9 s | 57.2 s |
| Worker memory peak (cgroup) | 421 MiB | 412 MiB |
| NAS read to cut the samples (separate run on the NAS file) | 67 MiB of 0.23 GiB | 62 MiB of 0.96 GiB |
| Cancellation during sample 3 | 0.54 s to *cancelled*, recognizer gone | 0.41 s |

The idle worker uses about 23 MiB (the model is loaded per sample, by the
recognizer, and released after it). The application's own limits are
unchanged (1 GiB); it only runs six short ffmpeg cuts. Jobs are sequential,
so recognition never overlaps an FFsubsync analysis. During these runs the
production application on the same host stayed healthy (no restart, no OOM
kill).

### In production (2026-12-06/07)

Enabled on the Mac Mini with the procedure of
[deployment.md §14g](deployment.md#14g-advanced-speech-verification-v141-optional),
release images `c7d7bbc`. Activation check: a fresh analysis and
verification of a 22-minute episode and of a 130-minute film from the
library (read-only), both PT-BR through an English reference, both
*supported* (72 and 46 matched lines, 6 of 6 samples usable); the episode
stays in individual review. Worker peak 379 MiB anonymous memory (768 MiB
limit), no memory pressure on the host. The product owner's signed-in
acceptance (12/12, 2026-12-07) included a new manual verification, the
six-sample progress, cancellation and the warnings for unsupported
languages and incompatible references; the product owner kept the feature
enabled.

### Known limitations

- **Six samples, not the whole film.** A part between samples (or the
  last 3 %) is not heard. In the research, 4 % blocks were found 14 of 35
  times; end cuts that the global check accepts were all found (22 of 22).
- **Synthetic errors.** Mismatches evaluated are subtitles moved by line
  index, not real different cuts.
- **English dialogue only**; Portuguese recognition was not validated.
  Music, singing and crosstalk reduce matches (more *insufficient*).
- **PT-BR needs an English subtitle with identical timing.** Re-timed
  translations (1 of 8 in the research) are not verified.
- **Supported ≠ perfect.** It means the sampled lines follow the timing; it
  is not proof that every line is in sync, and playback remains the
  acceptance test.
- **Deviations under 1.5 s are not reported**, as before.

## Known limitations: when synchronization is unreliable

- **The audio method's evidence is a timing pattern, measured on 14 media.**
  Its v1.3.1 assessment was calibrated on 6 real media and checked on 8
  others (see *Real-media audio assessment correction*). That is a small
  sample. A candidate does not prove that the subtitle matches the dialogue:
  check it in playback before a real replacement. When a correctly timed
  reference subtitle exists, prefer it.
- **Small audio corrections (up to about 0.3 s)** may not fix anything.
  Subtitles are often shown slightly before the speech on purpose, and the
  audio method moves them onto the start of the speech: on the clean
  fixture a lead-in of 0.1, 0.2 and 0.3 s gave corrections of +70, +190 and
  +290 ms. Display time after the speech does not move them (+10 ms with
  0.5–2 s added). Such candidates carry a warning to check playback first.
- **Precision of the audio method**: on real films, offsets within about
  −0.16 to +0.09 s of the reported one fit almost equally well. On the
  sparse synthetic fixture the correction was up to 0.13 s from the true
  timing. A subtitle off by less than that cannot be told apart.
- **Misfits the part checks cannot see** (audio). One correction is accepted
  when each third of the subtitle keeps its best fit at it and the thirds
  line up within 0.4 s. On the 14 media, a third off by 0.8–1 s was always
  rejected (42 of 42), a 1.5 s drift in 13 of 14 and a third 0.5 s off in
  11 of 14. **A different cut affecting only the last 10–15 % of the lines
  was never detected** (0 of 28), and a short block moved by 4 s was stopped
  only by the cross-check (10 of 14). *v1.4.0: the localized check reports
  such end cuts as potential mismatches (53 of 53 that the global
  assessment accepts) and catches some short blocks (18 of 82, 40 more
  ambiguous); see* Localized consistency verification. A drift under about 1 s over the
  running time that is not a standard frame-rate conversion can also pass.
  Check the end of the video in playback. The result says so next to the
  preview of every accepted alignment.
- **Subtitles whose parts are timed slightly differently** (a third
  consistently about 0.4 s earlier or later against the speech than the
  rest) are reported as *ambiguous*, even when one correction would still
  improve them. Correct alignments of the two sitcom episodes measured
  0.22–0.32 s between their parts, close to that limit.
- **A part of the subtitle with no detected speech** at any offset (long
  music, action or silent stretches) cannot confirm the correction: the
  result is *insufficient*, even if the correction is right. A part whose
  fit is no better at any offset than at unrelated ones (speech detected
  everywhere, or nowhere distinct) makes it *low quality*.

- **Wrong episode or film**: similar dialogue rhythm can still align. Check
  the preview text against the video.
- **Different cut** (extended edition, missing or added scenes, recaps, ad
  breaks): the timing differs piecewise, and one offset cannot fix it. With
  the audio method, a cut affecting a third or more of the subtitle is
  reported as *ambiguous*; a short one is not detected (see above).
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
- With a **reference subtitle**, a subtitle shown slightly before or after
  the speech by convention moves by tens of milliseconds at most, because
  both subtitles follow the same convention.
- **Very long cues** (lyrics, narration, SDH notes over 10 s) count as at
  most 10 s of speech when FFsubsync aligns. The synchronized file keeps
  their real end times.
- **Embedded references** are extracted by reading the whole video. On a
  large remux over the NAS this takes longer than an audio analysis and is
  bounded by `ST_SYNC_TIMEOUT_SECONDS`.
