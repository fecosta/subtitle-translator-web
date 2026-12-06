# Hybrid Auto Sync: speech-recognition feasibility (research, 2026-12-05)

A bounded experiment: can local speech recognition (whisper.cpp) make Auto Sync
better at what v1.3.1 cannot see, a subtitle that is right almost everywhere but
wrong in one stretch? This is research only. Nothing in the application, the
library, the database or the deployment was changed, and nothing here is an
implementation plan for v1.4.

> **After the research (added for the repository, 2026-12-05).** The report
> below is the research as completed; its findings are unchanged. After the
> product-owner review, v1.4.0 implemented only the first stage: the VAD
> localized check (method B), with the research's rule and thresholds, as a
> separate localized assessment with review rules. Whisper, speech recognition
> and text matching were not implemented. How the implementation reproduces
> method B on the same cases, and what it does with each result, is in
> [docs/auto-sync.md](../auto-sync.md#localized-consistency-verification-v140).

## Executive summary

**Recommendation: CONDITIONAL GO**, staged:

1. **First, without speech recognition:** add a VAD-only localized check to the
   audio assessment (method B below). It reuses the speech the analysis
   already decoded, costs 0.02–0.14 s per analysis and no extra reads. It
   caught every 4 s end-of-media cut that v1.3.1 accepted (28 of 28 PT-BR,
   25 of 25 English), but it is not enough on its own: on the dense-dialogue
   sitcom of the calibration set it called all 9 correct alignments
   *ambiguous* (53 of 62 correct alignments kept, 85 %, under the 95 % target).
2. **Then, optionally, Whisper for same-language text verification only**
   (method E): six 30 s windows, transcribed with the base model in a separate
   bounded process, and their recognized words matched to the **English**
   subtitle's text. With English audio it kept every correct alignment
   (53 of 53), caught every end cut (22 of 22) and gives line-level evidence a
   person can read. It is the only method that confirmed correct timing that
   v1.3.1 rejects (an action film, below) and that independently backed
   v1.3.1's two ~1 s corrections still awaiting playback.

**Not recommended:** Whisper as a *timing* reference, whether replacing the VAD
for FFsubsync (it biased the correction 0.48 s late and lowered the contrast
the assessment depends on) or as sampled timing evidence (it caught fewer end
cuts than the VAD check: 21 of 28).

**Key findings**

- whisper.cpp v1.9.6 builds and runs on the application host (Apple M1, Fedora Asahi, ARM64,
  CPU only), offline, within 1 GiB and 2 CPUs. Base model: 8–13× real time
  (7–10× with word timestamps), 240–430 MiB.
- The known blind spot is wider than reported: v1.3.1 also accepts −4 s end
  cuts and most short (4 %) blocks moved by ±4 s when the moved lines do not
  overlap their neighbours. The earlier test cases made the lines overlap, which
  tripped the cross-check and hid this.
- 7 of the 8 PT-BR subtitles tested have the English subtitle's exact timing
  (they are translations of it). For those, verifying the English subtitle
  verifies the PT-BR timing, so the same-language case is the main one.
- English speech cannot be matched to PT-BR text: 1–6 of 44–82 lines matched,
  none exactly. Portuguese speech with a PT-BR subtitle (1 film) matched 19–20
  of 54 lines, none exactly, and flagged every correct alignment.

**Primary limitation:** sampled text verification only sees what falls in its
windows (short blocks: 14 of 35 caught), works for English audio only in this
evidence, and needs about 30 s and up to ~430 MiB per analysis outside the
current worker.

**Suggested next action:** product-owner review of this report, then (if
accepted) a scoped spec for the VAD localized check alone, with its own
calibration on more dense-dialogue media and the playback cases. Decide the
optional English text verification afterwards, as a separate step.

## Technical feasibility

| Item | Finding |
|---|---|
| whisper.cpp | v1.9.6, commit `96ec4d98`, MIT licence; built from source with CMake (installed into a project-local venv, no system packages), GCC 15.2, OpenMP, static ggml |
| CPU backend | `-mcpu=apple-m1+crc+aes+sha3+fp16+dotprod`, NEON, ARM FMA, FP16, dot product; no GPU used or configured (Metal is macOS-only; Asahi GPU not touched) |
| Binary | `whisper-cli`, 2.6 MiB; links only libgomp, libstdc++, libm, libgcc_s, libc |
| Models | `ggml-base.bin` (multilingual, F16, 147,951,465 B, SHA-1 `465707469ff3a37a2b9b8d8f89f2f99de7299dac`, SHA-256 `60ed5bc3…a2efe`) and `ggml-small-q5_1.bin` (multilingual, Q5_1, 190,085,487 B, SHA-256 `ae85e4a9…411bb`), from the `ggerganov/whisper.cpp` Hugging Face repository, revision `5359861c`. Base SHA-1 matches whisper.cpp's published table; both SHA-256 match the repository's LFS object IDs. Whisper weights: MIT (OpenAI) |
| ARM64 | VERIFIED (aarch64, Apple M1 Icestorm/Firestorm, 16 KiB pages) |
| Offline | VERIFIED: transcription ran in a user namespace without network (`unshare -rn`); network was unreachable inside it |
| Structured output | `-ojf` JSON: segments, tokens, token probabilities; DTW token timestamps (`--dtw base`) need flash attention off (`-nfa`), otherwise they are silently disabled; the JSON can contain invalid UTF-8 where a token splits a multi-byte character (seen once in 13 film chunks), so readers must decode tolerantly |
| Language | explicit `-l en`/`-l pt`; auto-detection worked on the test sample (English detected) |
| Cancellation | SIGTERM ends the process in 6 ms; no partial output and no temporary files (it writes only the requested outputs) |
| Temporary storage | input must be 16 kHz mono WAV: 0.94 MiB per 30 s window; outputs 20–40 KiB per window |
| OpenWhispr | used as a reference only (not installed): it bundles a whisper.cpp binary and runs local models offline, but has no Linux ARM64 build and documents no timestamp output |

### Speed and memory (2 threads, 1 GiB cgroup, no swap)

| Model | Audio | Load | Wall time | Real-time factor | Peak RSS | cgroup peak |
|---|---|---|---|---|---|---|
| base | 30 s | 0.1 s | 3.4–3.6 s | 0.12 | 237–238 MiB | 354–362 MiB |
| base | 60 s | 0.1 s | 5.4–5.8 s | 0.09–0.10 | 264–282 MiB | 298–300 MiB |
| base | 3 min | 0.1 s | 14.2–14.8 s | 0.08 | 350 MiB | 354 MiB |
| base + DTW | 3 min | 0.1 s | 18.0–18.9 s | 0.10–0.11 | 422–426 MiB | 466–482 MiB |
| small Q5_1 | 30 s | 0.1 s | 11.1–11.5 s | 0.37–0.38 | 349 MiB | 471–511 MiB |
| small Q5_1 | 3 min | 0.1 s | 45.0–46.3 s | 0.25–0.26 | 462–464 MiB | 466–561 MiB |
| small Q5_1 + DTW | 3 min | 0.1 s | 54.8–56.4 s | 0.30–0.31 | 565–571 MiB | 639–664 MiB |

Synthetic and real dialogue samples gave the same speed. Each 30 s window is
encoded in full whatever it contains, so cost follows the audio length, not the
amount of speech. CPU use was 192–198 % (the 2-CPU limit).

The 48 sampled windows (base, DTW): 2.4–6.5 s each (median 5.1 s), 316–419 MiB
RSS, cgroup peak at most 527 MiB, 236 s in total. Small Q5_1: 7.0–17.5 s
(median 14.8 s), at most 589 MiB RSS and 722 MiB cgroup, 691 s.

**Full-media transcription does not fit 1 GiB in one call.** whisper-cli holds
the whole input as 32-bit samples plus its spectrogram: a 22-minute episode
peaked at 621 MiB RSS (745 MiB cgroup), and a 2-hour film was killed by the
cgroup OOM limit while loading its audio. In 10-minute chunks the film fitted
(at most 502 MiB RSS and 627 MiB cgroup per chunk; 699 s for 7,295 s of audio).

### Timestamp accuracy (synthetic dialogue with exact timing, 37 utterances)

| Timing source | First-word start error | Speech timeline precision / recall |
|---|---|---|
| Token offsets (default) | median +68 to +93 ms, but a segment's first word snaps to the segment start: errors up to 4.97 s | 0.46–0.49 / 0.95–0.98 |
| DTW token timestamps | median +100 to +170 ms late, p90 0.26–0.34 s, max 0.56 s (base) / 0.37 s (small) | 0.66–0.68 / 0.88–0.95 |
| WebRTC VAD (current) | median +10 ms, p90 44 ms, max 237 ms (onsets) | 0.999 / 0.89 |

A copy of the 60 s sample with 2.5 s of silence prepended moved every DTW word
start by 2.5 s within 0–60 ms. Whisper's timestamps are consistent relative to
each other but late and coarse in absolute terms. Word spans also fill the
pauses between words, so as a speech/no-speech timeline they are much less
precise than the VAD. Whisper is not exact ground truth.

## Dataset and method

**Media** (8, read-only; anonymized keys): F1 drama with **Portuguese**
dialogue (DTS 5.1); F2 dialogue-heavy drama; F3 action film with long quiet
stretches; F4 music-heavy comedy; F5 drama (v1.3.1 playback case, −990 ms);
E1 sitcom episode; E2 drama/horror series episode; E3 sitcom episode (v1.3.1
playback case, +940 ms, 5.1). F2–F5, E1, E2 are stereo AAC. Each has an
external PT-BR and an English subtitle; E1–E3 also use a subtitle of another
episode of the same series.

**Split, fixed before any rule was chosen:** calibration F2, F4, E1;
evaluation F1, F3, F5, E2, E3. Every rule below was chosen on the
calibration media only and then run unchanged on the evaluation media.

**Cases per subtitle** (PT-BR and English separately, 31–32 each, 499 in all),
built from copies in memory with the v1.3.1 evaluation tool
(`tests/realmedia_eval.py`) plus:

- **Controlled positives (9):** unchanged, ±shifts, three frame-rate
  conversions, conversion plus shift. Scored against the unchanged subtitle's
  correction, whose own accuracy is **not known** without playback.
- **Negatives (6–7):** another title's subtitle, two long different cuts,
  an unsupported drift, a sparse and a forced-like subtitle, and (episodes)
  another episode's subtitle.
- **End cuts (4):** the last 10 % or 15 % of the lines moved +4 s (the
  v1.3.1 cases) or −4 s.
- **Short blocks (6):** 4 % of the lines near the beginning, middle or end
  moved ±4 s. For the new cases, unmoved lines that the moved ones would
  overlap are removed, as when a scene is added or removed, so the subtitle
  stays a plain sequence.
- **Other boundary cases (6–7):** the v1.3.1 ones (a third off by 0.5–1 s, a
  1.5 s drift, an overlapping 8 % block).

**Sampled windows** (6 per medium, 30 s): around 5, 25, 50, 75, 90 and 97 %
of the PT-BR subtitle's lines, choosing the start (within ±2 % of the lines)
with the most detected speech under subtitle time, at least 5 lines and 5 s of
speech. They were extracted by seeking (`ffmpeg -ss` before `-i`, the
analysis's audio stream), and each sample's own VAD was cross-correlated with
the full decode's: all 48 lay within 30 ms of their nominal start
(median 0). They read 2–40 MiB each from the NAS (whole-file analysis: the
entire file).

**Methods** (all applied after v1.3.1's correction, on its corrected copy):

| Key | Method | Evidence |
|---|---|---|
| A | v1.3.1 unchanged: FFsubsync, WebRTC VAD, audio assessment | whole media |
| B | A + VAD localized check: windows of 5 % of the lines (overlapping by half); a window *disagrees* when its fit near the correction keeps < 30 % of its best fit and its best fit is ≥ 2 s away; two consecutive disagreeing windows = *localized inconsistency*, isolated ones = *ambiguous* | VAD already decoded |
| C | Whisper speech timeline (DTW word spans) as FFsubsync's reference, v1.3.1 assessment unchanged | full transcription |
| D | A + sampled Whisper timing: the same fit, per 30 s window, against the recognized words' timeline (keeps < 10 %, ≥ 3 s away) | 6 windows |
| E | A + sampled same-language text: lines matched in order to recognized words (normalized, ≥ 60 % similarity, ±10 s); a window with ≥ 2 matched lines whose median timing differs ≥ 1.5 s from the whole subtitle's median = *localized inconsistency*; fewer than 6 matches or 2 usable windows = *insufficient* | 6 windows |
| B-sampled | B's fit on the same 6 windows (VAD) | 6 windows |
| B-ref | B with the English subtitle (accepted by A) as the timing reference for the PT-BR copy (Scenario A) | reference subtitle |

## Results

### Baseline A (v1.3.1)

| Set | Positives accepted | Negatives accepted | End cuts accepted | 4 % blocks accepted | Other boundary accepted |
|---|---|---|---|---|---|
| PT-BR, calibration | 27 / 27 | 0 / 19 | 12 / 12 | 17 / 18 | 4 / 18 |
| PT-BR, evaluation | 35 / 45 | 0 / 32 | 16 / 20 | 24 / 30 | 2 / 30 |
| English, calibration | 27 / 27 | 0 / 18 | 11 / 12 | 17 / 18 | 2 / 18 |
| English, evaluation | 35 / 45 | 0 / 30 | 14 / 20 | 24 / 30 | 2 / 30 |

- The known blind spot reproduces, for −4 s as well as +4 s. Outside F3
  (below), v1.3.1 accepted 28 of 28 PT-BR end cuts and 25 of 28 English ones;
  the 3 it rejected (*ambiguous*) are English −4 s cuts of the last 15 %. Of
  the 4 % blocks outside F3 it rejected one (the −4 s beginning block of E1,
  in both languages).
- **F3, a medium new to this evaluation:** every positive (9 of 9, PT-BR and
  English) is *low quality* (agreement 0.33 under 0.4). Text matching (E) on the
  same media found 51 of 54 English lines in the windows, all windows
  consistent, median timing +0.27 s: the subtitle very likely is synchronized
  and v1.3.1 rejects it. The tenth evaluation positive not accepted is the
  E3 −5 s copy, which cannot be made (as in v1.3.1).
- Every negative, including the three wrong-episode subtitles, was rejected.

### What each check adds (cases that A accepted)

Kept: correct alignments still accepted. Caught: localized errors that the check
reports as *localized inconsistency* (*ambiguous* shown separately).

| Check | Set | Positives kept | End cuts caught | 4 % blocks caught | Other boundary caught |
|---|---|---|---|---|---|
| B (VAD, all lines) | PT-BR cal. | 18 / 27 (9 ambiguous) | 12 / 12 | 5 / 17 (+5 ambiguous) | 2 / 4 |
| | PT-BR eval. | 35 / 35 | 16 / 16 | 3 / 24 (+17 ambiguous) | 1 / 2 |
| | English cal. | 18 / 27 (9 ambiguous) | 11 / 11 | 5 / 17 (+5 ambiguous) | 0 / 2 |
| | English eval. | 35 / 35 | 14 / 14 | 5 / 24 (+13 ambiguous) | 1 / 2 |
| D (Whisper timing, 6 windows) | PT-BR cal. | 27 / 27 | 8 / 12 | 0 / 17 | 0 / 4 |
| | PT-BR eval. | 35 / 35 | 13 / 16 | 3 / 24 | 0 / 2 |
| E (English text, 6 windows) | English cal. | 27 / 27 | 11 / 11 | 2 / 17 | 0 / 2 |
| | English eval. | 26 / 26 | 11 / 11 | 12 / 18 | 1 / 2 |
| E (Portuguese text, F1 only) | PT-BR eval. | 0 / 9 | 4 / 4 | 5 / 6 | 1 / 1 |
| B-sampled (VAD, 6 windows) | all | 0 / 124 | 53 / 53 | — | — |
| B-ref (English subtitle as reference) | PT-BR cal. | 27 / 27 | 12 / 12 | 2 / 17 (+8 ambiguous) | 2 / 4 |
| | PT-BR eval. | 35 / 35 | 16 / 16 | 0 / 24 (+20 ambiguous) | 1 / 2 |

No check made a negative acceptable (they can only reject more).

- **B** solves the end cut on every medium. Its weakness is dense dialogue: on
  E1 (detected speech 57 % of the running time) a window's fit barely changes
  with the offset (best minus typical fit 0.02–0.06), isolated windows
  disagree, and all 9 positives became *ambiguous*. The evaluation sitcom (E3,
  59 % speech) kept all its positives, so the margin is thin, not absent.
  Requiring a minimum fit contrast instead made two thirds of all windows
  *insufficient* and lost end cuts (calibration grid, `explore_b2.py`).
- **D** (Whisper as sampled timing evidence) keeps positives but catches only
  21 of 28 PT-BR end cuts and 3 of 41 blocks: recognized words cover most of
  each window (more than the VAD does), so the fit is flatter still.
- **E** is the only check that met both targets: 53 of 53 positives kept, 22 of
  22 end cuts caught (English). The window at 97 % of the lines always falls
  inside the moved last 10–15 %, which is what makes this certain; a short
  block is caught only when a window covers it (14 of 35).
- **B-sampled** fails: 30 s of VAD evidence flags every correct alignment.
- The small Q5_1 model gave the same case verdicts as base for E on every
  group (`e_cases_models.txt`), at three times the cost.

### Experiment 02: Whisper as FFsubsync's reference (method C)

E1 (22 min, full transcription, base + DTW): recognized words cover 88 % of
the running time (VAD 57 %); they contain 94 % of the VAD's speech, and 61 % of
them lie on it. 5 consecutive repeated segments; no recognized word lay more
than 3 s from detected speech (no sign of hallucinated text in silence).

| E1, PT-BR copy | VAD reference (A) | Whisper reference (C) |
|---|---|---|
| Positives accepted | 9 / 9 | 0 / 9 (all *ambiguous*: parts' edges 0.43–0.48 s apart, limit 0.4 s) |
| Positives' correction vs the unchanged subtitle's | ≤ 10 ms | ≤ 10 ms |
| Unchanged subtitle's correction | +80 ms | +560 ms |
| Agreement, unchanged subtitle | 0.67 | 0.66 |
| Sparse / forced-like negatives, agreement | 0.31 / 0.55 | 0.99 / 1.00 (still rejected, by the part checks) |
| End cuts and 4 % blocks | 9 of 10 accepted | 0 of 10 accepted (all *ambiguous*, like the positives) |

F3 (2-hour action film, transcribed in 13 chunks of 10 minutes): recognized
words cover 33 % of the running time (VAD 19 %); they contain 53 % of the VAD's
speech, and 30 % of them lie on it. Signs of hallucination: 268 consecutive
repeated segments and 183 words more than 3 s from any detected speech (music
and action scenes).

| F3, PT-BR copy | VAD reference (A) | Whisper reference (C) |
|---|---|---|
| Positives accepted | 0 / 9 (*low quality*, agreement 0.33) | 9 / 9 (agreement 0.69, parts' edges 0.03 s apart) |
| Positives' correction vs the unchanged subtitle's | ≤ 10 ms | ≤ 1 ms |
| Unchanged subtitle's correction | −10 ms | +480 ms |
| Negatives accepted | 0 / 6 | 0 / 6 (*low quality* or *ambiguous*) |
| End cuts and 4 % blocks | 0 of 10 accepted (the whole medium is low quality) | 10 of 10 accepted (blind spot unchanged) |

On F3 the Whisper reference made v1.3.1 accept the correct alignments it
rejects, but the correction it accepts is +0.48 s, applied to a subtitle that
text matching shows already has the usual lead (+0.27 s, 51 of 54 lines). It
would make a synchronized subtitle about half a second late. Whether a fixed
bias correction would remove this was not tested: it would be tuned on these
two media only.

On both media the Whisper timeline reproduces relative offsets as precisely
as the VAD (within 10 ms), but moves the correction about 0.5 s later
(+0.48 s and +0.49 s). The DTW starts are late (above) and
English text matching after the VAD correction gives the same subtitle lead
on all 7 English-audio media (+0.20 to +0.40 s against DTW word starts), so the
later correction is most likely worse, not better. On dense dialogue its
timeline covers so much of the running time that agreement no longer separates
related from unrelated subtitles (E1); on sparse dialogue it raises agreement
(F3) but brings hallucinated text and does not reveal localized errors.
**Temporal-reference improvement: not demonstrated** (2 media, opposite
acceptance outcomes, the same late bias).

### Same-language textual alignment (on the unchanged subtitles, 6 windows)

| Audio · subtitle | Lines in windows | Matched (base) | Exact (base / small) | Median timing, after A | Lines > 1.5 s from median |
|---|---|---|---|---|---|
| English · English (7 media) | 43–82 per medium | 38–80 (88–100 %) | 7–51 / 9–52 | +0.20 to +0.40 s | 0–5 per medium |
| Portuguese · PT-BR (F1) | 54 | 19 (35 %) / 20 small | 0 / 0 | +0.38 s (base) | 6 |
| English · PT-BR (cross-language control) | 44–82 | 1–6 | 0 | — | — |
| Portuguese · English (cross-language control) | 53 | 1–3 | 0 | — | — |

- Matching is approximate by design: subtitles condense dialogue, and 18–70 %
  of matched lines were exact (base; small 22–71 %). Unmatched lines were mostly short (fewer than 2
  words or 8 characters are not tried), condensed or overlapped by music.
- Matches far from the subtitle's median (0–5 per medium) were isolated; a
  localized error shows instead as a whole window off by about the error
  (−2.9 to −3.5 s or +4.5 s on the 4 s end cuts).
- **Before and after the correction:** the two v1.3.1 playback cases moved
  from −0.78 s (F5) and +1.18 s (E3) before the correction to +0.22 s and
  +0.25 s after it, the lead the other media show. That is independent
  evidence that both ~1 s corrections are right; it is not playback.
- Portuguese recognition of the one Portuguese film was poor with both models:
  too few matches, none exact, scattered timing. One film with strong slang and
  noisy scenes is not enough to judge Portuguese in general.
- Every negative was *insufficient* or *localized inconsistency* under E,
  never consistent: an unrelated or wrong-episode subtitle does not match the
  words spoken.

### Cross-language scenarios

- **A. English audio, English reference, PT-BR target.** In 7 of 8 media the
  PT-BR subtitle has the English one's timing exactly (every line start within
  20 ms; ST's own translations keep the source timing). Verifying the English
  subtitle with E verifies the PT-BR timing, and B-ref (the English subtitle
  as the reference) caught every end cut with no positive lost (62 of 62). The
  English reference must itself be checked first: a mistimed reference passes
  its error on.
- **B. Portuguese audio, PT-BR subtitle.** Not established: one film, poor
  recognition, every correct alignment flagged.
- **C. English audio, PT-BR subtitle, no English reference.** Only timing
  evidence is available (A, B). Whether a PT-BR line says what is spoken at
  that moment, whether it belongs to this episode or cut, and whether a
  condensed or reordered translation keeps its line order **cannot be
  verified**. Direct matching of PT-BR text to English recognition found 1–6
  of 44–82 lines.
- **Future semantic matching** (not tried): multilingual sentence embeddings
  (multilingual-e5, LaBSE) could score whether a PT-BR line means what the
  recognized English says, which would cover Scenario C and wrong-episode
  checks across languages. Costs to weigh: a second model of roughly
  0.5–2 GB on disk, an ONNX or PyTorch runtime the image does not have today,
  and calibration against condensed translations. Worth considering only if
  independently timed PT-BR subtitles turn out to matter in practice; with
  ST's own translations, Scenario A already applies.

## Comparison

| | A: v1.3.1 | B: + VAD localized | C: Whisper reference | D: + Whisper timing, sampled | E: + text, sampled (English) |
|---|---|---|---|---|---|
| End cuts caught (of those A accepted) | 0 / 53 | 53 / 53 | none (E1: all *ambiguous*, positives too; F3: all accepted) | 21 / 28 (PT-BR) | 22 / 22 |
| Positives kept (of those A accepted) | — | 106 / 124 (85 %) | E1: 0 / 9; F3: 9 / 9 (A: 0 / 9) | 62 / 62 | 53 / 53 |
| 4 % blocks caught (of those A accepted) | 0 / 82 | 18 / 82 (+40 ambiguous) | E1: 6 / 6 ambiguous (like positives); F3: 0 / 6 | 3 / 41 | 14 / 35 |
| Negatives accepted | 0 | 0 | 0 (E1, F3) | 0 | 0 |
| Correction accuracy | reference | unchanged | about +0.5 s late (E1, F3) | unchanged | unchanged |
| Interpretable evidence | thirds | per 5 % of the lines | thirds | per window | matched lines with times |
| Extra time per analysis | — | 0.02–0.14 s | full transcription: 154 s for 22 min, 699 s for 2 h | ~30 s | ~30 s |
| Extra memory | — | none measurable | 621 MiB RSS for 22 min; OOM at 1 GiB for 2 h in one call (≤ 502 MiB in 10-min chunks) | ≤ 430 MiB, separate process | ≤ 430 MiB, separate process |
| Extra NAS reads | — | none | whole file again | 6 × 2–40 MiB | 6 × 2–40 MiB |
| Languages | any | any | any | any | same language; English shown |

"Positives kept" for B counts the PT-BR and English copies (62 + 62). B and E
solve different problems: B checks timing everywhere, E checks the words in a
few places.

## Resource feasibility

- **Inside the current container:** not advisable. The analysis worker
  already peaks at 330–600 MiB; Whisper base needs up to ~430 MiB more (up to
  527 MiB cgroup), in the same 1 GiB.
- **Separate bounded subprocess:** feasible for sampled windows: 6 windows in
  ~30 s at 2 threads, run after the FFsubsync step (not alongside it), with
  its own memory limit, cancellable, 6 small seeks on the NAS. The models need
  148 MiB (base) on disk.
- **Full transcription:** only as an optional heavy analysis, chunked, about
  12 minutes per 2-hour film at 2 threads; not justified by these results.
- The host had 1.0–1.8 GiB available and swap mostly in use during the
  experiment; jobs ran one at a time, niced, with 1 GiB and 2-CPU limits.
  The only OOM kill was the single-call full-film transcription, inside its
  own 1 GiB scope; the production container and other services were not
  affected.

## Decision against the targets

| Target | B (VAD) | E (English text) |
|---|---|---|
| ≥ 90 % of end cuts detected | 53 / 53 | 22 / 22 |
| ≥ 95 % of valid positives kept | 106 / 124 (85 %): fails on one dense-dialogue episode | 53 / 53 |
| Unrelated subtitles never eligible | 0 accepted | 0 accepted |
| Offset and scale accuracy kept | yes (no change to the correction) | yes |
| Interpretable evidence | which 5 % of the lines disagree | which lines, by how much |
| Practical resources | yes | separate process, ~30 s, ≤ 430 MiB |
| No paid APIs | yes | yes |

Neither method alone covers everything: B is cheap and complete in coverage
but loses correct alignments in dense dialogue; E is precise and readable but
English-only here and sees only its windows. Hence the conditional, staged
recommendation above, with Whisper limited to optional same-language
verification.

## If implemented later (smallest step, for review only)

- VAD localized check first, recalibrated on more media (dense dialogue,
  music, playback-verified cases), reporting *ambiguous* windows for review
  rather than rejecting.
- Whisper only optional: English audio with an English (or ST-source)
  subtitle; base model; six 30 s windows chosen from the corrected subtitle;
  run after FFsubsync in a separate process with its own memory limit (about
  512 MiB), 2 threads, a time limit and cancellation; no full transcription.
- Unsupported: Portuguese audio (not established), PT-BR text against English
  speech, and any claim of semantic correspondence.

## Reproducibility

Workspace (local, not in Git): a private research directory with `src/` (whisper.cpp),
`models/`, `scripts/`, `results/` (aggregates), `work/` (VAD timelines and
window transcripts kept; audio deleted) and `private/` (the media list).

```sh
git clone --depth 1 --branch v1.9.6 https://github.com/ggml-org/whisper.cpp src/whisper.cpp
uv venv venv-tools && uv pip install --python venv-tools cmake
cmake -B build -DCMAKE_BUILD_TYPE=Release -DBUILD_SHARED_LIBS=OFF -DGGML_NATIVE=ON -DGGML_OPENMP=ON
cmake --build build -j 4 --target whisper-cli whisper-bench
curl -L -o models/ggml-base.bin https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-base.bin
curl -L -o models/ggml-small-q5_1.bin https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-small-q5_1.bin
# every inference: whisper-cli -m MODEL -f WAV -t 2 -l en -ojf -ng -bs 1 -bo 1 [--dtw base -nfa]
#   inside: systemd-run --user --scope -p MemoryMax=1G -p MemorySwapMax=0 -p CPUQuota=200% nice -n 10
python3 -I scripts/bench.py; python3 -I scripts/bench_dtw.py            # Exp 01
PY=<repo>/.venv/bin/python
$PY -I -B scripts/ts_accuracy.py _dtw                                    # timestamp accuracy
$PY -I -B scripts/vad_decode.py                                          # VAD timelines (worker code)
$PY -I -B scripts/eval_a.py pt; $PY -I -B scripts/eval_a.py en           # baseline A, all cases
$PY -I -B scripts/windows.py                                             # windows + timeline check
python3 -I scripts/transcribe_windows.py models/ggml-base.bin base       # and small-q5_1 small
$PY -I -B scripts/detect.py; $PY -I -B scripts/explore_b2.py; $PY -I -B scripts/explore_samp.py
$PY -I -B scripts/score.py; $PY -I -B scripts/summary.py                 # frozen rules, tables
$PY -I -B scripts/e_metrics.py base; $PY -I -B scripts/e_cases_model.py small-q5_1
$PY -I -B scripts/exp02.py transcribe E1; python3 -I scripts/chunked.py F3 600
$PY -I -B scripts/exp02.py align E1; $PY -I -B scripts/exp02.py align F3
```

`private/media.tsv` lists `key, video, PT-BR, English, other-episode subtitle`
per line; it names real media and stays out of Git. Inference used about 37
minutes in all (benchmarks 7.6 min, windows 15.4 min, full transcriptions
14.2 min), one job at a time.

The research scripts stay in that workspace, because they read the private
media list. Method B as implemented in v1.4.0 can be re-evaluated on any
media with the repository's `tests/realmedia_eval.py`
([docs/auto-sync.md](../auto-sync.md#repeating-the-evaluation-locally)).

## What is measured and what is not

- **Measured:** everything in the tables, on 8 media and the synthetic fixture,
  with rules frozen on 3 media and evaluated on 5. Positives of one medium
  share its audio and subtitle; they are not independent trials (8 media, not
  124 independent cases).
- **Interpretation:** that E's agreement with A means the corrections are
  right; that the Whisper-reference correction is the worse one; that ST's
  translations generally inherit English timing (seen in 7 of 8).
- **Unverified:** whether any unchanged subtitle is synchronized as watched;
  Portuguese recognition beyond one film; behaviour on other languages,
  commentary or description tracks; real different cuts (all errors here are
  synthetic, by line index, and the 90/97 % windows sit inside every end cut
  by construction).
- **Perceptual quality:** not assessed. Playback remains the acceptance test.
- **Open questions:** a VAD rule that holds on dense dialogue; window
  placement that catches short blocks without transcribing more; Portuguese
  with more media; semantic cross-language matching.

## Status

| Item | Status |
|---|---|
| whisper.cpp compatibility | VERIFIED |
| ARM64 execution | VERIFIED |
| Temporal-reference improvement | NOT DEMONSTRATED |
| Localized error detection | IMPROVED (VAD check and English text verification; Whisper timing alone weaker than the VAD check) |
| Same-language matching | FEASIBLE for English; LIMITED for Portuguese (1 film) |
| Cross-language matching | NOT ESTABLISHED (Scenario A works through the English reference's timing, not by matching languages) |
| Resource feasibility | CONDITIONAL (sampled, separate bounded process; not in the current container; no full transcription) |
| Product recommendation | CONDITIONAL GO (VAD localized check first; optional English text verification) |
| Production changes | NONE |
| Production media modifications | NONE |
| External inference expenditure | NONE |
| Deployment | NOT PERFORMED |
