# Effective subtitle coverage

The application decides whether a media item still needs a Brazilian
Portuguese (PT-BR) subtitle by looking at **every** subtitle the item already
has, both the SRT files next to the video and the subtitle tracks inside the
video. This page explains how that decision is made and how it affects
translation, extraction and the UI.

## Why it exists

The CLI scanner, and the first version of the web application, only looked at
external subtitle files. An episode whose video already contained a Brazilian
Portuguese track was therefore treated as "English only". After its English
track was extracted, it was translated again with paid OpenAI requests. Three
things combined to cause that:

1. Single-file translation planning did no coverage check at all.
2. Batch planning and the check before each paid file used the CLI decision,
   which looks at external files only.
3. The embedded track was tagged `por` (generic Portuguese) and only its title,
   "Português (Brasil)", said it was Brazilian. The CLI ignores titles when
   normalizing languages.

## External coverage vs effective coverage

| | External coverage (CLI) | Effective coverage (web) |
|---|---|---|
| Source | Associated external `.srt` files | External files **and** embedded tracks, per video |
| Values | `HAS_PT_BR`, `HAS_GENERIC_PT`, `HAS_EN_ONLY`, `HAS_UNLABELED`, `HAS_SPECIALIZED_ONLY`, `NO_EXTERNAL_SUBS`, `AMBIGUOUS` | See the statuses below |
| Used for | Library "External files" chips, CSV `category`, CLI parity | Translation eligibility, the dashboard, "PT-BR coverage" filters, next action |

External coverage is unchanged and still matches the CLI exactly
(`tests/test_parity_library.py`). Effective coverage is a separate layer
(`src/subtitle_web/engine/coverage.py`) on top of it.

## Track normalization

Each embedded track keeps its raw metadata: language tag, title, codec and
dispositions as reported by ffprobe. A normalized view is added next to it.
Matching ignores case and accents, and title markers must be whole words.

**Language** comes from combining the tag and the title:

| Evidence | Result |
|---|---|
| Tag `pt-BR`, `pt_BR`, `pob`, `ptbr` | PT-BR |
| Title "Português (Brasil)", "Português Brasileiro", "Brazilian Portuguese", "Portuguese (Brazil)", "Portuguese (Brazilian)", "PT-BR", "pt_BR", "PT BR", "pt.BR" | PT-BR |
| Tag `por`/`pt` + a PT-BR title | PT-BR (the title refines the generic tag) |
| Tag `por`/`pt`, title empty or just "Português" | Generic Portuguese |
| Tag `pt-PT`, or a title naming Portugal / European Portuguese ("Português (PT)", but not "Português (pt_BR)") | European Portuguese (never PT-BR) |
| Tag and title disagree (for example `eng` + "Português (Brasil)", or a title naming both variants) | Conflict: needs review |
| "Brazil" alone in a title | Not evidence |

**Variant** comes from the dispositions plus a bounded title match:

- Forced: the `forced` disposition, or a title containing "Forced" or "Forçadas".
  An explicitly negated marker ("Non-Forced", "Not Forced", "Unforced", "não
  forçada") describes a regular track; the CLI's own rule ignores the
  negation, so the web app re-derives the flag whenever the real dispositions
  are known.
- SDH: the `hearing_impaired` or `captions` disposition, or a title containing
  "SDH", "HI", "CC", "Hearing", "Deaf", "Surdos" or "Closed Captions" as a
  separate word. A track titled "SDH" counts even when `hearing_impaired=0`.
  Technical release labels such as "Hi-Res", "Hi Res", "Hi-Fi" or "Hi-Def" are
  not hearing-impaired markers. The CLI's own rule flags any "hi" token, so
  wherever the real dispositions are known (every probe made by this version)
  the web app re-derives the flag with this rule. That applies to English
  extraction eligibility too. Probes cached by earlier versions keep the CLI
  flag until **Discover embedded** refreshes them. That direction is
  conservative: a track may be treated as SDH, which never authorizes paid
  translation.
- Commentary: the `comment` disposition, or a title containing "Commentary" or
  "Comentários" ("sem comentários" / "no commentary" is a regular track).
- Unclear wording needs review. Examples:
  - A forced or commentary word next to contradicting wording, such as
    "Full (Forced)" or "Forced - not SDH".
  - A probe cached by an earlier version whose CLI "forced" flag may come from
    a negated title. **Discover embedded** resolves it.

  The track is then treated like a language conflict: it is neither PT-BR
  coverage nor a reason to translate, so the item is shown as *Needs review*
  and paid translation is never authorized by a guess.

Forced and commentary tracks never count as dialogue coverage. SDH tracks stay
visible but need an explicit decision.

**Playback vs extraction.** Text tracks (SubRip, ASS, mov_text, WebVTT) and
image tracks (PGS, VobSub, DVB) both play in a video player, so both count as
coverage. Only text tracks can be extracted to SRT. Image tracks would need
OCR, which is not supported. Tracks with an unknown codec need review.

## Statuses and precedence

The first matching rule wins:

| # | Status | When | Blocks automatic paid translation | Next action |
|---|---|---|---|---|
| 1 | `PT_BR` | Every video has standard PT-BR (external file, or embedded text or image track) | yes | extract PT-BR (optional, embedded text and no external file) or none |
| 2 | `PT_BR_PARTIAL` | Only some videos of the item have standard PT-BR | yes | extract / review |
| 3 | `PT_BR_SPECIALIZED` | Only PT-BR SDH/HI/CC exists | yes | review |
| 4 | `GENERIC_PT` | Generic or European Portuguese exists | yes | review |
| 5 | `AMBIGUOUS` | Portuguese language metadata conflicts, or a PT-BR track has an unknown codec | yes | review |
| 6 | `PROBE_FAILED` | ffprobe failed for a video | yes | refresh discovery |
| 7 | `NOT_INSPECTED` | A video has not been probed yet | yes | Discover embedded |
| 8 | `NEEDS_TRANSLATION` | CLI decision is TRANSLATE and none of the above apply | no | translate |
| 9 | `AMBIGUOUS` | CLI association is ambiguous | (CLI already skips) | review |
| 10 | `NEEDS_EXTRACTION` | No external English, but an eligible embedded English track | (CLI already skips) | extract English |
| 11 | `NO_SOURCE` | Nothing usable | (CLI already skips) | none |

Evaluation is per video. An item with two videos is `PT_BR` only if both are
covered.

## Translation policy (target `pt-BR`)

- **Existing PT-BR** (statuses 1–2): skipped, with the reason shown.
  Extraction of the embedded track is offered.
- **Generic, SDH-only or conflicting Portuguese** (statuses 3–5): no automatic
  paid translation. Single-file translation can override it.
- **Discovery failed or missing** (statuses 6–7): no automatic paid
  translation. A failed probe never counts as "no embedded subtitles".
- **Otherwise**: the CLI eligibility rules apply unchanged.

Other target languages, and uploaded SRT files, are not affected. An upload is
not linked to any video, so its plan says that coverage was not evaluated.

### Single translation and the override

The plan shows the existing coverage and evidence. If translation is blocked,
the plan is not executable and offers **Retranslate anyway…**. That creates a
**separate** plan with an `override` section: the blocking reason and the exact
evidence (tracks and files). Confirming it requires an extra checkbox in the UI,
and `override_confirmed: true` in the API (otherwise 409). The job log records
the override.

The override is checked again before the paid request. It stays valid only
while the existing target-language evidence is the same set that was approved,
or a subset of it. Any new PT-BR file or track voids it, and the item is skipped
with no OpenAI request. There is no global "force" setting, and batches have no
override.

### Batch translation

Every selected item is evaluated with the cached probes. Items without a valid
cached probe are probed during planning, up to `PLAN_PROBE_LIMIT` (25) videos per plan,
so a plan stays quick on large selections. Items beyond that limit are skipped
as "discovery incomplete" with a warning to run **Discover embedded**. Skipped
items carry their reason, add nothing to the estimate, and are counted in the
plan as *already covered*, *needs review*, *extract first* or *discovery
incomplete*.

### Execution revalidation

Before any paid request for a library file with a PT-BR target, the worker:

1. re-checks the source hash, the paths, the destination and storage, as before;
2. reads the folder again and runs a **fresh** ffprobe on every video of the
   item, never using the cache;
3. re-evaluates effective coverage. If translation is now blocked, the item is
   skipped with a reason starting `COVERAGE:` and no request is made. Storage
   errors still stop the job (NAS safeguards).

This runs for new jobs, resumes and retries, so a checkpointed file whose
target appeared while the app was down is not resumed. The checkpoint is kept,
and the cost of earlier requests stays in history. Translation plans now have
`version: 2`. A paid plan created before this change is refused at confirmation.

## PT-BR extraction

**Extract PT-BR** writes an embedded Brazilian Portuguese text track as
`<video stem>.pt-BR.srt`. It uses the same FFmpeg path, validation and
no-overwrite publication as English extraction, and makes no OpenAI calls.

- **Default selection**: only standard PT-BR text tracks are chosen, SubRip
  first, then the lowest stream index. Items that already have an external
  standard `.pt-BR.srt` are skipped ("both are kept").
- **Explicit selection**: picking a track in the item details also allows SDH
  or forced tracks. The attribute goes in the filename (`.pt-BR.sdh.srt`,
  `.pt-BR.forced.srt`).
- Generic Portuguese, conflicting metadata and image tracks are never extracted
  as PT-BR.
- Existing files are never overwritten. If the output appears after planning,
  the item is skipped. Videos are never modified.
- Every item of a multi-item plan has its own progress and history. The job is
  marked "No cost".

## Interface

- **Dashboard**: an effective PT-BR coverage bar, with PT-BR available (each
  item counted once, split into external / embedded / both), PT-BR extractable,
  generic PT, needs translation, needs review, missing PT-BR and discovery
  incomplete. The CLI's external categories are in a collapsible section.
- **Library**: a PT-BR coverage column with its reason, external category and
  tags, embedded languages, next action and translation decision. Filters:
  PT-BR available, embedded PT-BR, external PT-BR, generic PT, needs review,
  ready to translate, PT-BR extractable, English extractable, not inspected,
  ambiguous, probe errors and missing PT-BR, plus the external category chips.
  The item details (v1.2: a tabbed dialog) show an **Overview** that answers
  "is there PT-BR?" with each source on its own line (external PT-BR file,
  embedded PT-BR track, generic Portuguese kept separate, English source),
  plus the evidence. The **Embedded tracks** tab lists raw and normalized
  metadata for each track, its dispositions and type, and the English or PT-BR
  extraction actions. Extracting embedded PT-BR is labelled *optional* when
  the item is already covered. Translation is disabled with the reason.
- **Plans**: a coverage column, the *already covered / needs review / extract
  first / discovery incomplete* counts, exclusion notes and the override
  confirmation.
- **Jobs**: "Paid · OpenAI" or "No cost", and a count of items skipped because
  subtitles already existed.

## Data, migration and rollback

- New `media_items` columns: `coverage_status`, `coverage_action`,
  `ptbr_external`, `ptbr_embedded`, `generic_pt`, `coverage_json`, and one
  index. They are added idempotently at startup. `SCHEMA_VERSION` is unchanged.
- **No rescan is required.** At startup, rows without coverage, or with an
  older `rules_version`, are evaluated from the metadata already stored. This
  makes no filesystem or ffprobe calls. Titles are always stored, so the
  production case is fixed immediately after the upgrade.
- Probe-cache entries now also store dispositions. Older entries are still used
  for planning. **Discover embedded** re-probes them once to add the forced,
  hearing-impaired and comment flags. The comment flag is otherwise invisible,
  so run it once after upgrading.
- The migration is repeatable. It runs in one transaction at every start and
  only adds what is missing. It does not change settings, jobs, job history,
  usage or cost records, plans, sessions or the probe cache. The only existing
  values it rewrites are the derived `translate_status` and `translate_reason`
  of inventory items, which the startup backfill re-evaluates under the new
  policy.
- Rolling back to the previous image needs no database restore. Old code
  ignores the extra columns and the per-stream `disposition` key.
- **Rolling back also restores the previous translation eligibility, including
  the bug this change fixes.** The previous version decides from external
  subtitles only, again, every time it plans. Its library listing shows the
  re-evaluated `translate_status` until its next scan. Plans created by the new
  version stay usable by the old one until they expire (one hour), and they
  carry only the decisions made under the new policy.

## Integration with v1.1 recommendations and downloads

Effective coverage is unchanged in v1.1; the new features read it:

- The advisory **recommended action** is derived from the effective status
  ([season-scope-and-recommendations.md](season-scope-and-recommendations.md)).
  `NOT_INSPECTED` and `PROBE_FAILED` recommend inspection, never translation
  or download. Existing PT-BR (external or embedded) recommends nothing.
- OpenSubtitles batch search and download skip items whose effective status is
  `PT_BR`, with a reason. A download is re-checked against
  coverage just before it runs. Downloading for a covered item is possible only
  as an explicit single-item alternative, and it never overwrites.
- After a download, a timing change or a restore, the item is re-inventoried
  so its coverage and recommendation update immediately.
- Translation planning, the override and execution revalidation described
  above are unchanged.

## Limits

- Decisions use metadata (tags, titles, dispositions, codecs). Subtitle text is
  read only by the explicit **Verify subtitle languages** action and by the
  guards described below; scans and listings never read subtitles.
- Image-based PT-BR counts as coverage for playback but cannot be converted to
  SRT (no OCR).
- Library batches still use the CLI pair (English → PT-BR). Coverage checks
  apply to every PT-BR target spelling (`pt-BR`, `pt_BR`, `pob`, `ptbr`,
  `por-BR`, `porbr`).

## Subtitle content language verification

An external subtitle can be labelled in one language and contain another.
"Verify subtitle languages" (one subtitle, a selection, or a season) detects
the language of the text, offline, with `py3langid` (BSD-3-Clause, bundled
model, no network). It makes no library writes, no OpenAI or provider request.

- **States**: `not_checked`, `match`, `mismatch`, `inconclusive`. An error is
  never a mismatch. Portuguese is one family: pt-BR/pt-PT both detect as `pt`,
  so a `match` never proves the Brazilian variant.
- **Sampling** (`engine/language.py`): dialogue only (no timestamps, numbers,
  markup, music, `[sounds]`, speaker labels; repeated cues once), at most 6
  evenly spaced samples of 600 characters, files up to 10 MiB. A sample votes
  only at probability >= 0.90 with a margin >= 0.50; one language must hold
  >= 85 % of the sampled letters in >= 2 samples. Too little dialogue, mixed,
  low-confidence or unsupported languages are `inconclusive`.
- **Identity**: a result is keyed by library, relative path, the SHA-256 of the
  whole file and the detector/policy version. Size and mtime are only the cheap
  check used when listing or scanning (no file is read): if they differ the
  result is shown as `not_checked` (stale). A sampled hash would not prove
  identity, so before critical operations the whole file is hashed again.
- **Coverage** (`RULES_VERSION` 3): a `mismatch` removes that file from the
  language it claims. With no valid alternative the item becomes
  `LANGUAGE_MISMATCH` (review; nothing is replaced automatically); with an
  embedded or another external alternative coverage is kept and the mismatch is
  still listed. `match`, `not_checked` and `inconclusive` keep the metadata
  behavior (the last two are flagged "content unverified"). Embedded tracks are
  never content-verified. Forced/SDH/commentary rules are unchanged.
- **Guards**: a paid translation hashes and checks the bytes it will send, at
  planning and again at execution (a changed source is refused). A mismatch
  blocks; `inconclusive` needs an explicit language acknowledgement. Provider
  downloads and embedded extraction reject a confident mismatch before
  publishing (the destination is untouched); an inconclusive but structurally
  valid download keeps the existing confirmed-download semantics.

## Language verification and safeguards

Declared language comes from filename and metadata; verification reads external subtitle text offline and reports `not_checked`, `match`, `mismatch`, or `inconclusive`. It is read-only and runs only when requested for one subtitle, a selection, or a season via `POST /api/plans/language-verification`, producing a language-verification job. No automatic scans. `py3langid==0.4.0` uses conservative windows, letter minimums, confidence, margin, and dominant-share thresholds. Short, mixed, unsupported, or confusable pt/gl/es/ca text is inconclusive; embedded tracks are never content-verified, and extraction validates text only during extraction. Detected `pt` cannot prove PT-BR rather than PT-PT.

Results live in `subtitle_verifications`, keyed by library, relative path, whole-file SHA-256, and detector/policy version. A sampled hash would reduce I/O but cannot prove identity; size and mtime are cheap display checks only. Replaced, restored, renamed, or deleted files become `not_checked`; deletion forgets its row. Detector or policy changes invalidate old results. `RULES_VERSION` is 3: a mismatch with no valid external or embedded alternative yields `LANGUAGE_MISMATCH`; a valid alternative preserves coverage while retaining mismatch evidence. An English-source candidate is excluded when it is itself a mismatch; embedded alternatives are coverage evidence but not content-verified.

Library and uploaded translation plans verify sources and require `language_review` acknowledgement for inconclusive results. Execution re-hashes and refuses changed sources; bulk plans cannot override mismatch. Provider results are checked before publication: a confident mismatch is rejected, the destination remains untouched, temporary files are cleaned, and no paid retry is made. An inconclusive but structurally valid download retains normal confirmed semantics. Extraction validates the extracted text.

Deletion is limited to one external SRT. In External subtitles, **Delete subtitle…** creates `delete_subtitle` at `POST /api/plans/delete-subtitle` and a `subtitle_delete` job. It backs up, verifies the backup, and removes only the exact planned file; the 15-step operation is recorded. The only-PT-BR warning is shown when applicable. History and Restore recover the backup; restore never overwrites a different existing file, and verification is forgotten after restore or deletion. Backups are never pruned and count in Subtitle backups.

Verification requests are ordered rather than blocked by another operation. Deletion conflicts with another operation on the same subtitle; the job resumes through pending, backup, verified-backup, removal, and completion states. Before backup it leaves the file; during backup it leaves the file unless a verified backup exists; after verified backup it can safely reconcile removal. During removal or after removal before bookkeeping, recovery compares identity and backup; after completion it never removes again.

After a restart the worker, before its first job, records an interrupted removal as completed only when the expected NAS is verified, the file is absent from its own folder on that NAS, and the backup still matches the approved hash. A missing file alone proves nothing: with the NAS down, unresponsive, replaced by an ordinary directory or mounted from another share, the operation stays interrupted and **Resume** (refused until the storage is verified) repeats every check. Startup never waits for this. If the folder itself was renamed, the operation also stays open for a manual check.

**Limit of the final check.** POSIX and CIFS offer no compare-and-unlink. The identity and hash are checked, then the name is removed by a separate call, relative to the verified directory handle:

| An external writer… | before the final check | between the final check and the removal |
| --- | --- | --- |
| replaces or edits the subtitle | kept; the job fails | **the new version is removed**; only the approved version is in the backup |
| renames the folder | kept; the job fails | the approved file is removed from the renamed folder (nothing else can be) |
| recreates the subtitle after the removal | — | never touched; the operation ends as *recovery needed* |

The window is normally a few system calls, but on CIFS a change made directly on the NAS or by another client can also stay hidden by attribute caching (`actimeo`, 1 s by default). Renaming the file aside first would close it only by leaving a quarantined file to recover after a crash, so it is not done. **Operational rule:** do not delete a subtitle while another tool (Bazarr, an *arr import, a person) may be writing to the same folder. Exact-mtime checks can conflict after a remount, case-insensitive filesystems remove only the exact listed name, and there is no distributed lock.

The additive table leaves `SCHEMA_VERSION` at 1. Older releases ignore the extra table under existing database conventions; stale rows are harmless. Rollback is redeployment of the prior image; deletion backups remain in application storage. Rebuild the Docker image for deployment. Before a rollback, unfinished deletions must be settled ([deployment §14h](deployment.md#14h-update-to-v150-language-verification-and-deletion)). The language model (65 MiB unpacked) is loaded in memory, because the container's `/tmp` is 64 MiB.

The original incident (one TV series) led to a reproduced metadata-trust defect, which justifies this implementation. It does not establish that Subtitle Translator misclassified that subtitle; the Jellyfin playback cause was not established.
