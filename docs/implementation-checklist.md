# Implementation checklist (recovery aid)

v1.0 branch: `feat/subtitle-translator-web-full` (based on `feat/subtitle-translator-web-mvp`).
CLI reference: `fecosta/subtitle-translator-cli@18e61a64f468a139c04a34f884b76705509e5737` (295/295 upstream tests pass).

Status legend: `[x]` done · `[~]` in progress · `[ ]` pending

## Production release record

**Running in production: v1.5.0** (`f508e50`), deployed 2026-12-15
([record](#v150-release-2026-12-15)), with Advanced Speech Verification
**enabled** (the unchanged v1.4.1 `speech-worker` container).
**v1.5.0 operational acceptance: PENDING** (product owner).
**v1.4.1 operational acceptance: PASSED — 12/12** (product owner, signed in,
2026-12-07; [checklist](#v141-release-and-operational-acceptance-2026-12-0607)).
The product owner decided to keep speech verification enabled.

**Auto Sync development cycle: COMPLETE. Project phase: OPERATIONS AND
MAINTENANCE** (see [Operations and maintenance](#operations-and-maintenance)).

Images are `subtitle-translator-web:<tag>` (and, for the worker,
`subtitle-translator-speech:<tag>`) in `~/subtitle-translator-stack`.

| Release | PR | Merge commit | Deployed | Image tag (ID) | Product-owner acceptance |
|---|---|---|---|---|---|
| **v1.5.0** — language verification and safe deletion | [#13](https://github.com/fecosta/subtitle-translator-web/pull/13) | `f508e50` | 2026-12-15 | `:local` = `:v1.5.0` = `:f508e50` (`7b851932eeee`); worker unchanged (`eed84eb1eea6`) | Pending |
| v1.4.1 — Advanced Speech Verification | [#11](https://github.com/fecosta/subtitle-translator-web/pull/11) | `c7d7bbc` | 2026-12-06 | `:previous` = `:v1.4.1` = `:c7d7bbc` (`b5ceb12e9ef9`), the v1.5.0 rollback image; worker `subtitle-translator-speech:local` = `:v1.4.1` = `:c7d7bbc` (`eed84eb1eea6`) | Operational acceptance passed 2026-12-07 (12 / 12) |
| v1.4.0 — localized sync verification | [#9](https://github.com/fecosta/subtitle-translator-web/pull/9) | `91d8745` | 2026-12-06 | `:v1.4.0` = `:91d8745` (`066ecb0fa4b4`), the v1.4.1 rollback image | Operational acceptance passed 2026-12-06 (13 / 13) |
| v1.3.1 — audio assessment correction | [#8](https://github.com/fecosta/subtitle-translator-web/pull/8) | `3a23cfd` | 2026-12-06 | `:v1.3.1` = `:3a23cfd` (`f82f6cbd0983`), the v1.4.0 rollback image | Playback quality accepted 2026-12-05 (12 / 12 checkpoints) |
| v1.3.0 — Auto Sync | [#7](https://github.com/fecosta/subtitle-translator-web/pull/7) | `0f9891b` | 2026-12-02 | `:v1.3.0` = `:0f9891b` (`8ff5da2e8988`), the v1.3.1 rollback image | not recorded here |
| **v1.2.0** — interface redesign | [#5](https://github.com/fecosta/subtitle-translator-web/pull/5) | `51e6801` | 2026-11-30 | `:v1.2.0` = `:51e6801` (`d32e93f2fd71`) | **Accepted 2026-11-30** |
| v1.1.0 — season scope, timing, OpenSubtitles | [#4](https://github.com/fecosta/subtitle-translator-web/pull/4) | `459466c` | 2026-11-30 | `:459466c` (`77b6760358b8`), the v1.2 rollback image | not recorded here |
| v1.0.0 — effective coverage fix | [#3](https://github.com/fecosta/subtitle-translator-web/pull/3) | `298e780` | 2026-11-29 | `:298e780` (`c6b82b5d04b2`) | not recorded here |
| v1.0.0 | [#1](https://github.com/fecosta/subtitle-translator-web/pull/1) | `f9f0e4f` | 2026-11-29 | `:8dd690c` (`b095499377e3`), same tree as `f9f0e4f` | not recorded here |

v1.2 details, validation, backup and rollback references are in
[v1.2 Unfold-inspired interface](#v12-unfold-inspired-interface-2026-11-30-pr-5) below.

Release sections below: [v1.3 Auto Sync](#v13-auto-sync-2026-12-0102),
[v1.3.1](#v131-real-media-audio-assessment-correction-2026-12-02),
[v1.3.1 and v1.4.0 release](#v131-and-v140-release-2026-12-06),
[v1.4.0](#v140-localized-sync-verification-2026-12-0506),
[v1.4.1](#v141-advanced-speech-verification-2026-12-06-pr-11) and its
[release and acceptance](#v141-release-and-operational-acceptance-2026-12-0607),
[v1.5.0](#v150-subtitle-language-verification-and-safe-deletion-2026-12-15-pr-13) and its
[release](#v150-release-2026-12-15).

## Operations and maintenance

Since 2026-12-07 the project is in operations and maintenance. Auto Sync is
complete as designed: conventional synchronization (audio or reference
subtitle), the localized consistency check and the optional, user-started
speech verification. Supported workflows and known limitations are in
[auto-sync.md](auto-sync.md#status-and-supported-workflows); operating
procedures are in [deployment.md](deployment.md).

Not every subtitle can be synchronized correctly: results are evidence to
review, and playback stays the acceptance test. Known limitations are not
defects requiring remediation by themselves.

Deferred, with no implementation task (the
[Hybrid Auto Sync research](research/hybrid-auto-sync-feasibility.md) keeps
the findings): ALASS integration, piecewise synchronization, cross-language
semantic alignment, full-media transcription, additional speech-recognition
models, automatic speech verification, correction between different media
cuts. Further development follows an actual operational problem or an
explicit product-owner request.

## Stages

- [x] 1. Repository and host investigation (read-only)
- [x] 2. Architecture and CLI integration (pinned git dependency, adapter)
- [x] 3. Backend and persistence (config, SQLite schema, auth, sessions)
- [x] 4. Library discovery, coverage, embedded probe, extraction
- [x] 5. Translation, planning, cost, background jobs, recovery
- [x] 6. Frontend (dashboard, library, translate, jobs, settings) — browser-checked 2026-11-28
- [x] 7. Security and filesystem safeguards — implemented and covered by tests
- [x] 8. Docker and deployment preparation — Dockerfile, compose, `.env.example`,
      `docs/deployment.md` (runbook, Glance snippets, acceptance checklist)
- [x] 9. Automated validation — 80 tests (`pytest -q`) + browser e2e (`pytest -m e2e`),
      ruff clean, image built on the Mac Mini (arm64), container smoke test on fixtures,
      read-only NAS identity check from a throwaway container
- [x] 10. Consolidated review and remediation — independent review, 8 findings fixed
      with regression tests (98 tests + e2e), image rebuilt, container smoke test repeated

## Effective subtitle coverage fix (2026-11-29, branch `fix/effective-subtitle-coverage`)

Root cause (verified against a private copy of the production DB, not committed):
single-translation planning had no coverage check, batch planning and pre-request
revalidation used external-only CLI decisions, and a `por` track titled
"Português (Brasil)" normalized to generic Portuguese.

- [x] `engine/coverage.py`: track normalization (tag + title + dispositions), per-video
      effective coverage, blockers, evidence keys for overrides
- [x] Web ffprobe adds dispositions (incl. `comment`); legacy cache entries upgraded on
      Discover embedded; startup backfill of inventory rows (no rescan, no probing)
- [x] Policy in single and batch plans (`PLAN_VERSION` 2, bounded probing), confirmation
      gate for v1 paid plans and overrides, fresh-probe revalidation before paid work
- [x] PT-BR extraction (`.pt-BR[.sdh|.forced].srt`), no OpenAI calls
- [x] UI: dashboard, library filters/columns/details, plan coverage, override flow,
      paid vs no-cost jobs
- [x] Tests: `tests/test_effective_coverage.py` (spec §14 table, real ffmpeg where practical),
      e2e browser workflow extended; 161 tests + e2e pass; ruff clean
- [x] Container smoke (isolated `docker run`, loopback, synthetic fixtures, no OpenAI key):
      previous image reproduced the bug (TRANSLATE), new image on the same DB
      backfilled 24 items → PT_BR/SKIP without rescan, PT-BR extraction validated,
      videos unchanged; previous image ran fine on the upgraded DB (rollback)
- [x] Final independent review: no critical/high findings; fixed negated forced/commentary
      titles ("Non-Forced" hid a PT-BR track), "pt_BR"/"PT BR" titles flagged as conflicts,
      blank plan evidence, discovery-incomplete filter, PT-BR split counts, every PT-BR
      target spelling, per-video probe budget, "Hi-Res" treated as SDH (`RULES_VERSION` 2)
- [x] Paused, retried and pre-upgrade jobs revalidated (tests); repeatable migration keeps
      every existing record (test + private production DB copy)
- [x] Deploy — authorized in the final review request; merged as `298e780`
      ([#3](https://github.com/fecosta/subtitle-translator-web/pull/3)) and deployed
      on 2026-11-29 (see the release record above)

## v1.2 Unfold-inspired interface (2026-11-30, PR #5)

Specification: v1.2 UI/UX redesign, §1–§36 (provided with the task; not stored in
the repository). Branch `feat/v1.2-unfold-inspired-ui` (`eb00713` … `f79d2b3`, kept).
The change is frontend-only, plus one display-only `error_kind` field in the
stored OpenSubtitles search view. Design reference: [design-system.md](design-system.md).

Implementation (spec §6–§21, §30):

- [x] Design system, tokens and components; Light / Dark / System themes
- [x] Shell: grouped sidebar, remembered icon rail, mobile drawer, breadcrumbs,
      NAS status, theme menu
- [x] Redesigned Dashboard, Library, Media details, OpenSubtitles, Timing,
      Translate, Jobs, Settings and Login pages
- [x] Responsive layouts (1440, 1280, 1024, 768, 390 px); keyboard operation,
      visible focus and reduced motion; loading, empty and error states
- [x] Functional invariants unchanged: API contracts, routes, deep links, URL
      filter state, database schema, settings, environment, compose file,
      coverage counting, season scope, provider client, quotas, ceilings, plan →
      confirm payloads and CSRF
- [x] Documentation: [design-system.md](design-system.md), README, feature
      guides and runbook [§14c](deployment.md#14c-update-to-v12-interface-redesign)

Validation:

- [x] `uv run pytest -q`: 319 passed. `uv run pytest -m e2e -q`: 3 passed on
      repeated runs, including a v1.2 scenario (navigation, rail and theme
      persistence, settings tabs, job filters, mobile drawer, no provider calls).
      `ruff check`, `ruff format --check` and `node --check` on every JS file are
      clean; `docker compose config --quiet` is OK.
- [x] Visual check: light and dark screenshots at desktop, laptop, tablet and
      mobile widths (`tests.screenshots`, disposable fixtures, fake providers;
      not committed), inspected by eye. No horizontal page overflow at 1440,
      1280, 1024, 960, 768 or 390 px. The library row menu stays on screen
      from 901 to 1280 px with both the full sidebar and the rail.
- [x] Docker candidate: isolated `docker run` on loopback with synthetic media.
      The image has no database, `.env` or secrets. It was healthy; sign-in and
      scans worked, and every page loaded in light desktop and dark mobile with
      no console errors. CSP is enforced and static files are served `no-cache`.
- [x] Independent reviews: the first pass found 4 medium and 8 low issues, all
      fixed in `4f0669e`. The final release review of the complete diff found no
      blockers; its findings and two visual regressions are fixed in `f79d2b3`.
      No critical or high findings remain.

Release:

- [x] Merged as `51e6801` (merge commit, branch kept); tree identical to the
      reviewed `f79d2b3`
- [x] Deployed 2026-11-30 per runbook §14c (authorized). No job was active at
      the restart (28 jobs, all completed).
  - Data backup: `backups/subtitle-translator-data-20261130-142701.tar.gz`
    (database integrity ok, 28 jobs; checkpoints, outputs, uploads, subtitle
    backups)
  - Secrets copy: `backups/secrets.20261130-112701-pre-v1.2`
  - Rollback image: `:previous` = `:459466c` (v1.1.0, `77b6760358b8`)
  - Running image: `:local` = `:51e6801` (`d32e93f2fd71`)
- [x] Post-deploy checks: container healthy, `/healthz` ok, no warnings or
      errors in the logs. The image source is byte-identical to `51e6801`,
      version 1.2.0. `check-storage` ok. The database is unchanged
      (`quick_check` ok, 21 tables, 28 jobs). CSP and `no-cache` headers are
      present, and the login page renders in light and dark with no console
      errors.
- [x] Product-owner acceptance, 2026-11-30: all six §14c browser checks passed
      on the MacBook; release v1.2.0 approved.

Rollback, if ever needed (runbook [§18](deployment.md#18-roll-back-a-failed-update);
no data restore):

```bash
cd ~/subtitle-translator-stack && ST_IMAGE_TAG=previous docker compose up -d --no-build
```

Non-blocking follow-ups (known limitations and untested scenarios; **not verified**):

- [ ] Job detail polling has no sequence guard for out-of-order responses
      (cosmetic; present since v1.1)
- [ ] Unsaved Settings changes are guarded on browser unload only, not on
      in-app navigation
- [ ] The automated, visual and candidate checks ran in Chromium only; Safari
      and Firefox were not covered
- [ ] Runbook §14b step 4 names the secrets copy by date only, so a second
      update on the same day copies into the existing folder
      (`secrets.<date>/secrets`). The v1.2 deployment used a timestamped name.
- [ ] Carried over from v1.1, not verified in production by the delivery work:
      a real OpenSubtitles download, and a timing apply / restore on a real NAS
      subtitle

## v1.3 Auto Sync (2026-12-01/02)

Specification: v1.3 Automatic Subtitle Synchronization, §1–§35 (provided with
the task; not stored in the repository). Branch `feat/v1.3-auto-sync` from
`main` (`d54ad65`). Engine: FFsubsync 0.5.1 only, with WebRTC VAD.
User guide: [auto-sync.md](auto-sync.md). Runbook: [§14d](deployment.md#14d-update-to-v13-auto-sync).

Implementation:

- [x] Feasibility proof of concept on aarch64. Audio, external reference and
      embedded reference sync work; a PAL frame-rate scale is detected;
      unrelated subtitles are rejected. A 2 h AC-3 film runs in 24 s at
      335 MB peak.
- [x] Isolated analysis worker: argument arrays and no shell; no browser
      paths or flags; local files only. Memory, file-size, CPU-priority and
      time limits; its own process group; scrubbed environment.
- [x] Classification thresholds. The raw score is shown as raw and never as
      a probability; nothing weak is applicable.
- [x] SRT transform: scale, then offset; text, order, encoding, BOM and
      line endings preserved.
- [x] `sync_analyze` and `sync_apply` jobs with immutable plans. The video
      and the reference are re-checked before apply; backups are verified;
      restore uses the existing history.
- [x] Batch analysis with scope enforcement, individual review and approved
      apply only.
- [x] Cancellation, pause/resume and restart recovery, with temp cleanup.
- [x] Interface: individual dialog, batch dialog, Review results tab,
      history labels, Settings card and the *Local processing* job category.
- [x] Docs: auto-sync.md, subtitle-timing.md, deployment.md §14d and §18,
      README, `.env.example` (`ST_SYNC_*`). Version 1.3.0.

Validation:

- [x] `uv run pytest -q`: 406 passed. `uv run pytest -m e2e`: 9 passed
      (Auto Sync scenarios A–E, the keyboard-only workflow, and 3 existing).
      The Auto Sync tests run the real engine on synthetic speech media.
      `ruff check`, `ruff format --check` and `node --check` are clean.
- [x] Visual check: Auto Sync states (14 shots) and the existing pages in
      light and dark at desktop, tablet and mobile (`tests.screenshots`,
      not committed), inspected by eye.
- [x] Docker candidate `subtitle-translator-web:v1.3-candidate`: linux/arm64,
      245 MB compressed (+25 MB versus v1.2), built from `5dc497f`. It ran on
      loopback with the production compose limits and synthetic media. Sync,
      apply, exact restore, cancel and restart recovery all worked; container
      memory peaked at 565 and 608 MiB in two runs.
- [x] Database compatibility with the real images: v1.2 data → v1.3
      (upgrade, analysis, apply) → v1.2 (rollback: starts, lists the Auto
      Sync jobs and the backup, rescans).
- [x] Independent review by Claude Sonnet 5.5 with a fresh context, read-only.
      No other model family was available, so a different model from the same
      vendor was used.
      - Findings: no critical or high; 2 medium, 2 low-medium and 10 low.
      - Fixed in `9de58b5` with regression tests that fail without the
        fixes: all medium and low-medium findings, and 6 of the low ones.
        - The apply job re-checks the analysis, the stored copy and the
          reference.
        - Cues longer than 10 s no longer fail the cross-check.
        - A reference that is a copy of the target is reported as unsupported.
        - Commentary track titles are matched without accents, and
          "Director's Cut" no longer counts.
        - Embedded reference tracks are identified again before use.
        - Audio is never analyzed truncated.
        - Internal paths are redacted from messages.
        - The worker ends if the application dies.
        - The before-zero message is worded for Auto Sync.
        - Weak results are labelled *not recommended*.
      - Documented as a limitation: embedded references read the whole video.
      - Accepted as low: an unused planned hash; the status refresh starts
        a process on each call (admin session only). Idempotency replays
        were accepted too, then fixed in the final verification.
- [x] Interface fixes from my own visual check (`38a3837`, `5dc497f`): the
      batch review fits on tablets; on phones, *Select all applicable* is
      visible and the preview and plan tables stack as cards.

Final verification (2026-12-02):

- [x] Targeted review of the remediation commits (`9de58b5`, `5dc497f`):
      - The apply job re-checks state, the stored copy, the reference and
        the target hash before backing up.
      - Recovery of an interrupted replacement still compares hashes.
      - No new findings.
- [x] Idempotency (`e191feb`): an analysis key stands for its exact request.
      - Repeating the request returns the same job; any other subtitle,
        reference, stream or video is refused (422).
      - An analysis key never confirms an apply.
      - Repeated or reused apply confirmations give one replacement and one
        backup.
      - Tests fail without the fix.
- [x] Keyboard-only workflow (`8e7fd86`): busy buttons dropped focus to the
      page, and the confirmation returned focus to nothing.
      - Fixed with `aria-disabled` and an in-place progress update.
      - The preview is a focusable region.
      - A browser test covers the whole flow and fails without the fix.
- [x] Licences from the installed metadata (`231e14f`, [auto-sync.md](auto-sync.md#dependencies-and-licensing)):
      - `auditok` 0.1.5 is GPL-3.0 and never imported.
      - Private use carries no obligation; distributing the image would.
- [x] Candidate rebuilt from `231e14f` (`6951710f835e`). Real media, read-only,
      and a disposable folder on the real CIFS share are both covered in
      [auto-sync.md](auto-sync.md#real-media-evaluation-of-v130-2026-12-02) and the
      runbook [§14d](deployment.md#14d-update-to-v13-auto-sync).
      - Reference subtitles classify real films correctly.
      - The audio method is classified *low quality* on every real film, even
        where its correction matches a known shift. This is documented, and
        the thresholds were not changed.
      - On CIFS, apply with backup and an exact restore, stale-target and
        stale-reference rejection, cancel, restart recovery and identity
        mismatch all behave as designed.

Not verified: perceptual quality in playback, MacBook acceptance over LAN and
Tailscale (after deployment), Safari and Firefox, and an x86-64 image.

## v1.3.1 Real-media audio assessment correction (2026-12-02)

Branch `fix/v1.3.1-audio-sync-quality`, from `0f9891b`. Details and figures:
[auto-sync.md](auto-sync.md#real-media-audio-assessment-correction-v131).

- [x] Root cause measured on 14 real media, read-only. v1.3.0's audio
      assessment compared the overlap with a maximum that detected speech
      cannot reach: speech was 24–74 % of subtitle time, so even a perfect
      alignment scored at most 0.14–0.42 agreement. The peak margin was
      flattened by display time (1.83–2.71). The offsets were consistent
      within 10 ms across controlled shifts and frame-rate conversions.
- [x] Audio preprocessing compared (VAD modes 1–3, centre channel) and left
      unchanged.
- [x] Assessment (`c17584c`): overlap and agreement against the shorter of
      speech and subtitle time (thresholds unchanged); the beginning ·
      middle · end check; peak margin for information only; a warning on
      audio corrections of at most 300 ms. Reference subtitles and v1.3.0
      audio evidence keep the v1.3.0 rules.
- [x] Interface (`3c4d308`), local evaluation tool `tests/realmedia_eval.py`
      (`f5c5e1d`), version 1.3.1 (`0713b33`).
- [x] One independent review (read-only). Findings:
      - The part check missed misfits under about a second (display-time
        plateau): a third moved by 0.8 s, a small drift, a short cut. The
        docs overstated it.
      - The film-wide density was the wrong chance level for a part.
      - A part with no distinct fit was reported as having too little speech.
      - The part correlation could alias on media shorter than the search
        range.
      - Interface condition and labels, missing tests, doc wording and a
        light fingerprint in the media table.
- [x] One remediation pass (`6729fc4`):
      - Onset edges: the three parts must line up within 0.4 s, a limit
        chosen on the calibration set only.
      - Median baseline per part.
      - No distinct fit is *low quality*.
      - Correlation padding.
      - Interface: section names, the new rule, and the same evidence
        condition as the assessment.
      - Eight boundary cases in the tool, and tests for each finding.
- [x] Offline evaluation (calibration 6 media, evaluation 8):
      - Positives accepted: 0 / 124 → 124 / 124 (all of each medium's).
      - Negatives rejected: 84 / 84.
      - Boundary cases: a third off by 0.8–1 s 42 / 42, 1.5 s drift 13 / 14,
        a third 0.5 s off 11 / 14. A cut on the last 10–15 % is never
        detected (0 / 28), and is documented as a limitation.
      - Reference-subtitle regression: 60 / 60 identical to v1.3.0.
      - English subtitles against the audio: 12 / 12 accepted.
- [x] Container comparison with the compose limits, library bound
      read-only from the NAS, 12 cases. v1.3.0 classified every audio case
      *low quality*. v1.3.1 gives candidates or *already synchronized* on
      real media, and rejects the controlled other-film and different-cut
      cases. Resources are equal, every file was unchanged, and no
      container logged an error.
- [x] Tests: 438 passed, browser tests passed, ruff and `node --check` clean.
- [x] Playback package for the product owner: 3 media, original and
      candidate, outside the library and outside Git.
- [x] Product-owner playback acceptance (2026-12-05): a feature film
      (−990 ms), a sitcom episode (+940 ms) and a drama-series episode
      (+700 ms); beginning, middle, end and final minutes better in all
      three (12 / 12), none worse or inconclusive
      ([auto-sync.md](auto-sync.md#playback-acceptance)). No library
      subtitle was replaced.
- [x] Release check: the accepted result notes that one correction applies
      to the whole subtitle and that a part needing another one can pass
      (check the last minutes in playback).

Not claimed: synchronization accuracy beyond the evaluated media.

## v1.3.1 and v1.4.0 release (2026-12-06)

Released one after the other, with a verification gate between them; no
library subtitle or video was changed, and no OpenAI or OpenSubtitles
request was made (usage and provider records unchanged).

- [x] **v1.3.1**: final check of the branch; the accepted result now notes
      that a part needing another correction can pass. 438 tests and 9
      browser tests passed on the final tree. [#8](https://github.com/fecosta/subtitle-translator-web/pull/8)
      merged as `3a23cfd`.
- [x] **v1.3.1 deployment** (runbook §14e): no active job; backup
      `backups/subtitle-translator-data-20261206-030004.tar.gz` verified
      (database integrity, 9 subtitle backups); `:v1.3.0` kept. Healthy,
      version 1.3.1, all row counts unchanged, NAS identity verified, engine
      available, API refuses unauthenticated requests. A read-only analysis
      of the accepted feature film in the production container gave the
      accepted correction (−990 ms, *candidate*; v1.3.0: *low quality*),
      reading the video once.
- [x] **v1.4.0 integration**: rebased on the merged v1.3.1 (the branch was
      unpublished); `prepare-rollback` added for a safe return to v1.3.x.
      471 tests and 15 browser tests passed; the 499-case evaluation
      reproduced identically. Production-envelope and rollback rehearsal:
      see the v1.4.0 record below. [#9](https://github.com/fecosta/subtitle-translator-web/pull/9)
      merged as `91d8745`.
- [x] **v1.4.0 deployment** (runbook §14f): no active job, no open apply
      plan, no audio candidate; backup
      `backups/subtitle-translator-data-20261206-033153.tar.gz` verified;
      `:previous` = `:v1.3.1` kept. Healthy, version 1.4.0, all row counts
      unchanged, database integrity ok, NAS identity verified, compose,
      `.env` and secrets unchanged, the 9 subtitle backups present. A
      read-only analysis of the same film: *candidate* −990 ms, locally
      consistent in 20 of 20 sections (0.12 s), the video read once.

**Rollback**: from v1.4.0 to v1.3.1, stop the service, run `subtitle-web
prepare-rollback` from the v1.4.0 image, then start `:v1.3.1`
([deployment.md §14f](deployment.md#14f-update-to-v140-localized-sync-verification)).
From v1.3.1 to v1.3.0: `ST_IMAGE_TAG=v1.3.0` (§14e). No data restore is
needed for either.

**v1.4.0 operational acceptance: PASSED — 13/13.** The product owner
completed the signed-in operational acceptance on 2026-12-06; every
criterion passed and no problem or further observation was reported:

- [x] 1. LAN access and authentication.
- [x] 2. Tailscale access.
- [x] 3. Separate global and localized assessment results.
- [x] 4. The timeline shows actual media timestamps.
- [x] 5. Keyboard navigation of the timeline sections.
- [x] 6. Dense-dialogue individual-review workflow.
- [x] 7. Explicit acknowledgment checkbox.
- [x] 8. Ambiguous candidates excluded from ordinary batch approval.
- [x] 9. Older analyses require a fresh analysis.
- [x] 10. Replacement blocked for a potential mismatch.
- [x] 11. Download of synchronized subtitle copies.
- [x] 12. Reference-subtitle synchronization.
- [x] 13. Backup history and access to restoration.

Criterion 13 covers the history and the availability of the restore action;
no production subtitle was actually restored during the acceptance.

## v1.4.0 Localized sync verification (2026-12-05/06)

Details and figures: [auto-sync.md](auto-sync.md#localized-consistency-verification-v140);
research: [research/hybrid-auto-sync-feasibility.md](research/hybrid-auto-sync-feasibility.md).

- [x] Research (read-only, 8 media, calibration and evaluation kept apart):
      v1.3.1 accepted every 4 s end cut it could align; a VAD-only check in
      5 % windows (method B) caught them. Whisper was studied and not
      implemented.
- [x] Localized assessment (method B, thresholds unchanged): about 20
      sections, consistent / potential mismatch / ambiguous / insufficient /
      not evaluated, stored with the analysis (policy version 1). Two
      conservative departures: a mismatch wins over missing evidence, and a
      section without measured evidence is insufficient.
- [x] Review policy, enforced by the server at plan time and again right
      before replacing: consistent → ordinary workflow and batch;
      ambiguous / insufficient → individual review with a recorded
      acknowledgment, never in a batch; potential mismatch, older or
      unrecognized results → preview and download only. Global rejection
      is never overridden; reference-subtitle methods unchanged.
- [x] Interface: global and localized results apart, a keyboard timeline
      with patterns and labels, section details with playback checkpoints,
      the acknowledgment checkbox, a batch eligibility column.
- [x] Evaluation on the research's 499 cases, structurally valid: 53 / 53
      end cuts the global assessment accepts are potential mismatches; 0
      correct alignments are; 106 / 124 consistent and 18 ambiguous (one
      dense sitcom), so 101 of 117 positive candidates are batch-eligible
      and 16 need individual review; 4 % blocks 18 / 82 caught and 40 / 82
      ambiguous; 0 / 99 negatives applicable; 40 / 40 reference-subtitle
      cases identical to v1.3.1. Re-run on the integrated tree: identical.
- [x] One independent review (another model from the same vendor; limited
      independence) and one remediation pass.
- [x] Rollback safety: `subtitle-web prepare-rollback` discards the results
      v1.3.x would not restrict and expires open apply plans; rehearsed on
      a copy of the production data (see deployment.md §14f).
- [x] Production envelope: the arm64 candidate under the compose limits,
      real films read-only from the NAS: same time and anonymous memory as
      v1.3.1, the video read once, no OOM.
- [x] Tests: 471 passed, 15 browser tests passed, ruff and `node --check`
      clean.

Not claimed: localized accuracy beyond the evaluated (synthetic) errors.
Operational acceptance: passed 13/13 on 2026-12-06 (above).

## v1.4.1 Advanced Speech Verification (2026-12-06, PR #11)

Details and figures: [auto-sync.md](auto-sync.md#advanced-speech-verification-v141);
deployment: [deployment.md §14g](deployment.md#14g-advanced-speech-verification-v141-optional).

- [x] Stage 0: v1.4.0 acceptance recorded (13/13); independent review of
      `prepare-rollback` (another model from the same vendor): no blocker;
      one material defect fixed separately (v1.3.x-recorded candidates were
      kept and could be offered again after a rollback), plus two hardening
      fixes (unreadable records, refusal while an analysis is working).
- [x] Optional, user-started check of an audio candidate: six 30 s samples
      cut by the application, recognized by whisper.cpp v1.9.6 (base model,
      pinned SHA-256, MIT) in a separate container with no network, no
      secrets and no media; research method E, thresholds unchanged.
- [x] Scenarios: English subtitle and English-tagged audio (direct);
      PT-BR through an English subtitle with cue-for-cue identical timing
      (indirect); everything else unsupported. Untagged audio is
      unsupported.
- [x] Policy: a potential textual mismatch blocks replacement and batch
      approval (status `blocked`, which v1.4.0 already refuses), preview and
      download stay; it is sticky for the same subtitle, video and
      candidate. Supported or any other result grants nothing.
- [x] One speech job at a time, through the sequential job worker (never
      next to FFsubsync or an apply of the same analysis); cancellation and
      restart recovery; additive persistence, bounded evidence.
- [x] Evaluation: research reproduced with the product code (53/53
      positives, 22/22 end cuts, 14/35 blocks, every case identical);
      synthetic clip and three real media on the Mac Mini.
- [x] Resources (ARM64, compose limits): about 33 s, 412–421 MiB peak in
      the worker (768 MiB limit), about 65 MiB read from the NAS; the
      application's 1 GiB limit unchanged; production stayed healthy.
- [x] Rollback: v1.4.0 on unprepared v1.4.1 data cannot apply a
      speech-blocked candidate; `prepare-rollback` (v1.4.1) also discards
      results with a recorded mismatch and keeps the records, so a
      roll-forward blocks the same candidate again (rehearsed on copies,
      deployment.md §14g). A new analysis made under v1.4.0 is not blocked
      by it.
- [x] One independent feature review (another model from the same vendor;
      limited independence): no blocker. Remediated: the application reaches
      the shared spool only through descriptors that never follow symlinks
      and prepares samples where the worker cannot see them; the blocking
      key is the content (renaming or touching files, or another analysis
      method, cannot reopen a mismatch); a resumed verification re-checks
      its guards; malformed worker output is harmless; the worker stops
      orphaned requests and re-verifies a changed model; the time limit
      covers the whole verification; paused or interrupted verifications
      are shown as such.
- [x] Tests: 502 passed, 19 browser tests passed (4 for this feature,
      screenshots light/dark, desktop/phone), ruff and `node --check`
      clean; the real worker container re-checked after the remediation.

- [x] Release verification: the reported job-control race (control
      cleared between the stop check and the re-check) cannot occur. A
      running job's `control` is only ever set (`request_control`) and is
      cleared only by a transition out of *running*, made by the runner
      after the verification returned or by start-up recovery in a new
      process; the shutdown event is never cleared. Even then it would only
      label a cancelled job *failed*: the request is already cancelled and
      removed, no mismatch is recorded, nothing is published. The result
      dialog opened from a job review now withdraws *Apply* after a
      mismatch (browser regression test).
- [x] Release verification on real media with the release-candidate
      containers (isolated data, local media copies, controlled subtitle
      copies): PT-BR through an English reference supported on a 22-minute
      episode and a 130-minute film (2/2; the episode stays in individual
      review); a 60-second block 3 s late at mid-film, *consistent* for the
      localized check, was a speech mismatch for the English copy and for
      the PT-BR copy (2/2), blocked server-side with download kept, and
      survived re-analysis, cancellation and a restart. Rollback rehearsal
      repeated on a copy of the production data (deployment.md §14g). Host
      preflight: no memory pressure (PSI below 0.2 %), no swap-out activity.

Not claimed: detection of errors smaller than the research measured
(4 % blocks 14/35), translation accuracy, any non-English audio.

## v1.4.1 release and operational acceptance (2026-12-06/07)

No library subtitle or video was changed by the release, and no OpenAI or
OpenSubtitles request was made.

- [x] **Final tests** on the release tree: 502 passed, 20 browser tests
      passed, ruff and `node --check` clean. The pull request diff was
      checked for private titles, paths, addresses, credentials and binaries.
      [#11](https://github.com/fecosta/subtitle-translator-web/pull/11)
      merged as `c7d7bbc`.
- [x] **Deployment, speech disabled** (runbook §14g): no active job; backup
      `backups/subtitle-translator-data-20261206-161912.tar.gz` verified
      (database integrity, 21 subtitle backups, rows and files);
      `:previous` = `:v1.4.0` kept. Healthy, version 1.4.1, only
      `speech_verifications` added, all row counts unchanged, NAS identity
      verified, unauthenticated API requests refused, compose limits,
      `.env` and secrets unchanged.
- [x] **Controlled activation** (§14g): no memory pressure on the host
      before or after (PSI below 0.2 %, no swap-out); model provisioned with
      the documented script (SHA-256 verified); `.env` backed up, then
      `ST_SPEECH_ENABLED` and `ST_SPEECH_MODELS_HOST_PATH` added; worker
      healthy with no network, read-only root, no capabilities, no secrets,
      768 MiB without swap, 2 CPUs. A fresh analysis and verification of an
      episode and of a film (read-only): both *supported* (PT-BR through an
      English reference; the episode stays in individual review), worker
      peak 379 MiB anonymous, the application's 1 GiB limit unchanged, no
      OOM, restart or error.

**Rollback**: from v1.4.1 to v1.4.0, stop the worker and the application,
run `subtitle-web prepare-rollback` from the v1.4.1 image, then start
`:v1.4.0` ([deployment.md §14g](deployment.md#14g-advanced-speech-verification-v141-optional)).
No data restore is needed.

**v1.4.1 operational acceptance: PASSED — 12/12.** The product owner
completed the signed-in operational acceptance on 2026-12-07; every
criterion passed and no problem or further observation was reported. The
product owner decided to keep Advanced Speech Verification enabled.

- [x] 1. Settings displays version 1.4.1.
- [x] 2. Advanced Speech Verification is available.
- [x] 3. Conventional Auto Sync remains functional.
- [x] 4. Previous history and backups remain available.
- [x] 5. Prepared results display *Supported by sampled dialogue*.
- [x] 6. The English reference for indirect PT-BR verification is identified.
- [x] 7. Ambiguous episodes continue to require individual review.
- [x] 8. Whisper does not improperly change Apply eligibility.
- [x] 9. A new manual verification completed successfully.
- [x] 10. Progress across six samples is displayed correctly.
- [x] 11. Cancellation interrupts verification.
- [x] 12. Unsupported languages or incompatible references display
      appropriate warnings.

## Consolidated review (2026-11-28/29)

Independent reviewer (separate agent, read-only) over file safety, metering and
budget, duplicate prevention, recovery, auth and CLI parity: no critical or high
findings. All findings were confirmed (the medium ones by reproduction) and fixed;
`tests/test_review_regressions.py` and the real-SDK parity test cover them. On the
pre-fix source 15 of these tests fail. Four pass there too: two parity cases that need
no SDK retries, and the pause-during-backoff and checkpoint-reuse tests, which check
behaviour the old code already had.

1. Medium: a directory swapped for a symlink after planning redirected writes
   outside the library root. Paths are re-validated at execution, and outputs are
   published through a no-follow directory fd that is re-verified before the rename.
2. Medium: overlapping storage checks made one report "unresponsive" and
   interrupted jobs. Uncached checks are serialized; a check started after the
   request is reused.
3. Medium: with a ceiling, a paused or partly translated file could never
   resume. The file-level guard counts only what is still to be paid.
4. Low: responses without usage counted as $0. They now count at their estimate,
   and a ceilinged batch stops after such a file (CLI parity).
5. Low: startup temp cleanup could delete the new process's temp files. The
   private tmp dir is cleared before the worker starts; journal cleanup only
   handles entries created before startup.
6. Low: no SDK-level retries or Retry-After, and a 120 s timeout. The meter now
   applies the SDK's retry policy per metered attempt, and the timeout is 600 s.
   HTTP request count and content match the CLI with the real SDK.
7. Low: parallel logins could bypass the rate limit. Attempts are reserved
   atomically before verifying the password.
8. Low: items stayed "running" after a generic job failure; a resumed
   extraction reported "skipped" for its own published output. Running items are
   failed on error; the extraction output is reconciled by byte comparison.

Rebuilt image smoke-tested (2026-11-29): healthy, scans, extraction published via
`renameat2` on the dir fd, no temp leftovers, no secrets in logs, timeout 600 s.

## Container validation (2026-11-28)

- `docker build` OK (arm64, 220 MB, uid 1000, ffmpeg 7.1, CLI 18e61a6, no secrets in env).
- `docker compose config` OK. Smoke stack (project `st-smoke`, 127.0.0.1:18095, fixtures,
  expected identity set to the scratch tmpfs): healthy; login, scan, coverage with real
  ffprobe, extraction write, dry-run plan; data survives restart; backup → restore →
  rollback-by-tag commands from the runbook all worked; torn down afterwards.
- Real NAS, read-only bind, `subtitle-web check-storage`: `cifs //<nas-ip>/<share>`
  verified, both roots readable. Wrong source / plain directory → fail closed (exit 2).
- Not verified (needs authorized deployment): writes to the real NAS, LAN/Tailscale access
  from the MacBook, behaviour across a real NAS remount, Glance entries.

## Browser check (2026-11-28, Playwright Chromium on `tests/devserver.py`)

Walked through: wrong/right login, library scan, embedded discovery, coverage filters,
item detail with embedded tracks, extraction plan → confirm → job, single translation
(library source, batch size 1) with progress, page reload mid-job (reattached, no duplicate
job), download of the result, manual SRT upload preview, batch plan from "all matching",
pause → resume from checkpoint → completed, dashboard and jobs list. Light and dark themes
at 1360 px; light at 390 px (no horizontal overflow). No console errors besides the
expected 401 from the wrong-password attempt.

Fixed during the check: process-wide `time.sleep` patch in the test harness (busy-looped
the dev server), boolean ARIA attributes rendered empty (filter chips), nav toggle visible
on desktop, truncated model labels, `<td>` made inline-block, stale pause badge, publish
method leaking into item reasons, stale job counter, obsolete Permissions-Policy feature,
phone layout for the library table.

## Verified host facts (2026-11-28)

- Host `<host>`, Fedora Asahi 42 aarch64, docker-ce 29.5.3 (no SELinux labeling), compose v5.1.4.
- LAN <lan-ip> (end0) / <wifi-ip> (wlan). <nas-ip> is the PiNAS, not the Mac Mini.
- Tailscale <tailscale-ip>, MagicDNS `<host>.<tailnet>.ts.net`. No Tailscale Serve config.
- NAS: CIFS `//<nas-ip>/<share>` on `/mnt/nas/data` (systemd automount, soft, uid/gid 1000).
- Port 8095 free. firewalld zone FedoraWorkstation allows 1025-65535/tcp on LAN interfaces.

## v1.5.0 subtitle language verification and safe deletion (2026-12-15, PR #13)

Implementation commits: `e914827` (U1), `81ac892` (U2), and review remediation `d8fc3a9` (base `f7f89d0`). Validation: ruff clean; full pytest **622 passed + 1 known preexisting Auto Sync failure**, versus baseline **501 passed / 1 failed / 4 skipped** on `f7f89d0` (121 new tests and baseline marker configuration account for the difference); e2e **21 passed with Chromium**; Docker build OK and offline `py3langid` import in the x86_64 image; `docker compose config` OK with a copied `.env.example`. Real provider downloads and extraction from real media were not exercised. ARM64, CIFS and rollback were verified later (below).

Independent review: U1+U2 received `CHANGES_REQUIRED` with findings R1-1..R1-3 from `gpt-5.6-sol-review` via review-openai; remediated in `d8fc3a9`, focused re-review passed.

**Release remediation (2026-12-15).** Two defects found after that review were fixed:

- Recovery: at startup, a missing file plus a verified backup was taken as a finished deletion without checking the storage (wrong share, stale bind or ordinary directory), and a hung NAS blocked the start. See [effective coverage](effective-coverage.md#language-verification-and-safeguards).
- Language model: it was unpacked through a 65 MiB temporary file, larger than the container's 64 MiB `/tmp`. In the production container language verification failed and translation plans for library subtitles returned 500.

Tests on `cfe1176` (x86_64): 646 passed, 1 failed (the same Auto Sync case fails on `f7f89d0`: 320 ms, tolerance 250 ms); 21 browser tests passed; ruff clean.

**Native validation (Mac Mini, ARM64, 2026-12-15, commit `cfe1176`): PASSED.** Details and procedure: [deployment §14h](deployment.md#14h-update-to-v150-language-verification-and-deletion).

- [x] ARM64 image built (`:rc-v1.5.0` = `18ef87ac808b`).
- [x] Offline detector: 9 passed, 0 failed; first detection 320 ms with the model load, median 16 ms for 1,200 cues, container peak 208 MiB.
- [x] Deletion workflow on the CIFS share: 24 passed, 0 failed; verified backup, byte-identical restore, recovery of an interrupted deletion, wrong NAS identity refused; container peak 433 MiB of the unchanged 1 GiB.
- [x] The Auto Sync case that fails on x86_64: 3 of 3 on both revisions, same residuals (10 / 10 / 130 ms). The full test suite was not run natively.
- [x] Rollback to v1.4.1 and roll-forward on a copy of the production data. Validation snapshot, not the current database: 168 jobs, 162 Auto Sync analyses, 4 speech verifications, 39 subtitle operations, 39 subtitle backups (records and files), 223 plans, none open; all unchanged, except the one *ambiguous* analysis that `prepare-rollback` discards as designed.
- [x] Production was not restarted during the validation; no OOM.

**Known limitations**

- Detected Portuguese never proves PT-BR rather than PT-PT. Short, mixed, unsupported or confusable text (pt/gl/es/ca) can stay *inconclusive*. Embedded tracks are not content-verified.
- Deletion is not an atomic compare-and-delete: a version written by another program between the final check and the removal is lost. Accepted conditionally for this release: **do not delete a subtitle while another tool is modifying subtitles in the same folder** ([details](effective-coverage.md#language-verification-and-safeguards)).
- The rehearsal copy had no `sync-results/` (the application backup does not include it), so the physical removal of the discarded synchronized copy was not exercised.
- Rolling back the application does not restore deleted subtitles; restore each one from History.
- The cause of the original Jellyfin playback problem was not established.

## v1.5.0 release (2026-12-15)

No library subtitle or video was changed by the release, and no OpenAI or
OpenSubtitles request was made.

- [x] **Final tests**: after the native validation of `cfe1176` only the version
      number and documentation changed. On the Mac Mini, the 163 language
      verification, deletion and migration tests passed; ruff clean.
      [#13](https://github.com/fecosta/subtitle-translator-web/pull/13) merged
      as `f508e50`.
- [x] **Final image** `7b851932eeee` (ARM64), built from `f508e50`: detector 9
      passed, 0 failed (first detection 320 ms, container peak 214 MiB); deletion
      workflow 24 passed, 0 failed on disposable fixtures in an empty folder of
      the CIFS share (container peak 456 MiB of 1 GiB).
- [x] **Backup** `backups/subtitle-translator-data-20261215-055922.tar.gz`:
      extracted and checked (database integrity, every row count and record the
      same as the live data, 39 subtitle backup files matching their recorded
      hashes). `sync-results/`, `.env`, the compose file and the secrets were
      copied separately.
- [x] **Deployment**: no unfinished job or open plan. Only the application
      container was recreated; healthy in about 6 s. The speech worker and all
      other services kept running.
- [x] **After**: version 1.5.0; only `subtitle_verifications` (empty) added;
      168 jobs, 162 analyses, 4 speech verifications, 39 subtitle operations and
      39 subtitle backups unchanged, record by record; configuration,
      environment, mounts and limits identical; NAS identity verified; FFsubsync,
      whisper.cpp and the offline detector available; unauthenticated API
      requests refused; reachable on the LAN and Tailscale addresses (from the
      host itself). Every media file kept its size and modification time, and
      every library subtitle its hash. No restart, OOM or error.

**Operational acceptance: PENDING.** Nothing above was done signed in.

- [ ] 1. Settings → System shows 1.5.0; Auto Sync and speech verification available.
- [ ] 2. Dashboard, Library, Jobs, History and backups look as before.
- [ ] 3. *Verify language* on one correct subtitle: *match*, nothing changed.
- [ ] 4. *Verify subtitle languages…* on a small selection or one season: results and progress are clear.
- [ ] 5. *Delete subtitle…* on a disposable copy: warnings and confirmation are
      clear, the file is gone, the backup is in History.
- [ ] 6. **Restore** brings it back.
- [ ] 7. An existing Auto Sync result still opens.
