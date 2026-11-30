# Implementation report — Subtitle Translator Web

Branch `feat/subtitle-translator-web-full` (pushed to `origin`, PR against the MVP branch), based on
`feat/subtitle-translator-web-mvp` (`cce6db7`). Report date: 2026-11-29.
Facts below are **verified** unless marked *assumption* or *recommendation*.
Values in angle brackets (`<lan-ip>`, `<tailscale-ip>`, `<host>`, `<tailnet>`,
`<nas-ip>`, `<share>`, `<user>`, `<wifi-ip>`) stand for this homelab's own
addresses and names, which are kept outside the public repository.

> **Scope:** this report covers the v1.0 delivery as of 2026-11-29, before
> deployment. Later releases and the current production version (**v1.2.0**,
> accepted on 2026-11-30) are recorded in
> [implementation-checklist.md](implementation-checklist.md#production-release-record).

## Delivery status

| Level | Status |
|---|---|
| Implementation | **COMPLETE** |
| Deployment preparation | **READY** |
| Live deployment verification | **NOT PERFORMED** (not authorized) |

All mandatory scope (spec §6–§9) is implemented against the real backend; no
placeholders. The consolidated review found no critical or high defects, and
all 8 findings (3 medium, 5 low) are fixed with tests. No unresolved critical
security, filesystem, spending or correctness issue is known.

## Functional evidence

### Delivered functionality

- **Individual translation** from a library subtitle or an uploaded SRT. You
  choose model, languages, batch size and ceiling, and the output goes alongside
  the source or to download only. The dry-run preview shows counts, batches,
  cost, the output name and any blockers. An explicit confirmation is required.
- **Library discovery** of movies and TV, with each episode as its own item.
  Movie and TV categories come from the CLI scanner, with stale or partial
  inventory states and export.
- **Coverage analysis** with CLI categories (`HAS_EN_ONLY`, `HAS_PT_BR`, …),
  filters, and recognition of variants (SDH, forced, generic `pt`).
- **Embedded subtitle discovery** with real `ffprobe`, cached by size and mtime;
  probe failures are reported per item rather than failing the scan.
- **Embedded extraction** with real `ffmpeg` and the CLI eligibility and track
  rules, including user track override within the eligible set. Plan, confirm
  and job flow; never overwrites.
- **Batch translation** over "all matching" or selected items, using the
  CLI's batch semantics, ceiling guard and include-variants option.
- **Jobs.** Persistent SQLite queue, single worker, progress, events, and
  pause, resume, cancel and retry. Idempotent confirmation, single-use plans
  and destination reservations.
- **Recovery.** After a restart, jobs that were running become `interrupted`
  and are never resumed automatically. A request in flight at the crash is
  flagged uncertain and needs acknowledgement. Outputs published just before a
  crash are reconciled.
- **Cost.** Every HTTP attempt is metered. The ceiling is checked per file, per
  batch and per attempt, and estimates are labelled as such.
- **Web UI.** Dashboard, Library, Translate, Jobs and Settings, in light and
  dark themes, working at phone width. Strict CSP, vanilla ES modules.
- **Security.** Single administrator with scrypt password hashes and
  server-side sessions. CSRF tokens plus same-origin checks, network and Host
  allowlists, login rate limit, body limits, secret redaction.
- **NAS safety.** Mount identity is verified before every scan and write.
  Probes are time-bounded and fail closed. Publishing is no-clobber through a
  directory fd that does not follow symlinks.
- **Operations.** `subtitle-web serve | hash-password | backup | check-storage`,
  a Docker image and compose file, a runbook, Glance snippets and an acceptance
  checklist.

### CLI-to-Web parity matrix

Reference CLI: `fecosta/subtitle-translator-cli@18e61a64f468a139c04a34f884b76705509e5737`
(pinned in `pyproject.toml` / `uv.lock`). The adapter calls the CLI's own
functions; it does not re-implement them.

| Requirement | Implementation (calls into the CLI) | Evidence |
|---|---|---|
| SRT parsing and serialization | `subtranslate.srt` via `engine/output.py` | `test_output_and_prompts_identical_to_cli` (byte-identical output) |
| Numbering and timestamps | same | `test_timestamps_order_and_ids_preserved` |
| Prompts and response validation | CLI translator via `engine/translation.py` | `test_output_and_prompts_identical_to_cli` (identical requests), `test_split_recovery_parity`, `test_singleton_context_strip_parity`, `test_metering_counts_usage_of_responses_that_fail_validation` |
| Batch processing | CLI batching | identical-requests test above; `test_translation_plan_matches_cli_scan_library` |
| Retry behaviour | CLI retry loop + SDK policy in `engine/meter.py` | `test_transient_retry_parity`, `test_http_attempts_match_the_cli_with_the_real_sdk` (real SDK, mock transport), `test_sdk_retry_constants_match_the_installed_sdk` |
| Checkpoints and resume | `subtranslate.checkpoint` | `test_checkpoint_identity_and_naming_match_cli`, `test_resume_from_checkpoint_only_requests_missing`, `test_changed_source_invalidates_checkpoint`, `test_pause_then_resume_continues_from_checkpoint` |
| Output naming | `subtranslate.naming` | `test_output_naming_matches_cli_table` |
| Existing subtitle protection | CLI skip rules + no-clobber publish | `test_publish_never_replaces_an_existing_file`, `test_concurrent_publishers_exactly_one_wins`, `test_output_created_after_planning_is_left_alone`, `test_extraction_preserves_videos_and_existing_subtitles` |
| Language and variant recognition | CLI naming/scanner | `test_include_variants_matches_cli`, `test_external_inventory_marks_specialized_variants` |
| Coverage classification | `subtranslate.coverage` | `test_coverage_categories_match_cli`, `test_every_category_is_represented` |
| Embedded stream discovery | `coverage.probe_video_subtitles` | `test_real_ffmpeg_extraction` (real ffprobe), `test_ffprobe_failure_is_reported_not_fatal` |
| Extraction eligibility and track selection | `subtranslate.extract` | `test_extraction_plan_matches_cli_dry_run`, `test_real_ffmpeg_extraction` |
| Translation plans | CLI `scan_library` decisions | `test_translation_plan_matches_cli_scan_library`, `test_documented_planning_differences` |
| Cost estimation and ceilings | CLI dry run + `execute_batch` guard semantics | `test_dry_run_estimate_matches_cli`, `test_plan_over_ceiling_is_blocked`, `test_budget_guard_stops_when_actual_usage_runs_over_estimate`, `test_responses_without_usage_count_and_stop_a_ceilinged_batch` |

Upstream CLI tests at the pinned commit: 295/295 passed (run on 2026-11-28 in
stage 1; recorded in the checklist).

### Web-specific extensions and documented differences

- **Extensions:** the persistent job system and its controls, the request
  meter with uncertain-request tracking, idempotency and destination
  reservations, NAS identity verification, authentication, the probe cache,
  upload and download-only translation, export, backup and storage-check
  commands.
- **Stricter than the CLI, by design** (covered by
  `test_documented_planning_differences`):
  - TV episodes are associated per video.
  - Legacy-named Portuguese subtitles count as existing.
  - Orphan subtitles with no video are not planned.
- **Ceiling.** The web app applies the CLI's per-file check and adds
  per-batch and per-HTTP-attempt checks. It counts all spend in the job,
  including failed files, uncertain requests and responses without usage
  data. The CLI counts only files that completed.
- **Retries.** SDK retries are turned off and the same policy is applied by
  the meter, so the HTTP request count and content are the same as the CLI's.
- **Effective coverage (added 2026-11-29).** For PT-BR targets, the web app
  also considers embedded tracks (titles, dispositions, per video) before
  authorizing paid translation. Existing PT-BR, generic, SDH-only or
  conflicting Portuguese, and failed or missing probes all block automatic
  translation. Single files can be overridden explicitly; batches cannot. Before
  every paid file the worker re-checks with a fresh probe. English extraction
  skips tracks whose language metadata conflicts. With known dispositions,
  "hi" inside technical labels ("Hi-Res", "Hi-Fi") no longer marks a track as
  SDH (the CLI's title rule does). External categories still
  match the CLI. Details and tests: `docs/effective-coverage.md`,
  `tests/test_effective_coverage.py`.

### Explicitly unsupported

- OCR of image-based subtitles (PGS/VobSub): these are reported but not
  extracted.
- Library batch translation for language pairs other than EN → PT-BR, which is
  the CLI scanner's scope. Single-file translation supports other pairs.
- The CLI's `debug batch-by-id` and `debug batch-by-range` commands.
- Multiple users, HTTPS termination, automatic job resume, and raising a ceiling
  in place (a new plan picks up the checkpoint instead).

### Architecture and key decisions

One FastAPI process serves the JSON API and static frontend. It uses SQLite
(WAL), a single worker thread guarded by an instance lock, and the CLI as a
pinned git dependency.

Trade-offs:
- **One worker.** Simple and safe accounting, at the cost of no parallelism.
- **No automatic resume.** Possibly-billed work is never repeated silently.
- **Plain HTTP on the LAN,** like the rest of the homelab. Tailscale encrypts;
  the README documents the risk.
- **Fail-closed NAS checks** over availability.
- **Metered retries inside the app** instead of SDK retries, so that every
  billed attempt is visible.

## Repository changes

- 99 files changed against the base (14,023 insertions, 6,997 deletions).
- The MVP engine was replaced: `src/subtitle_translator/`, `templates/`,
  `static/`, the root scripts and their tests were removed. This was done in
  commit `f72f800`, as the spec requires the CLI as the engine.
- New package `src/subtitle_web/`, containing:
  - config, db, auth, paths, storage, sanitize, inventory, planning, spending
  - `engine/`, `jobs/`, `web/`, `static/`
- New tests in `tests/`: 98 tests plus 1 browser e2e test.
- Docs: `docs/deployment.md`, `docs/implementation-checklist.md` and this
  report. `README.md` was rewritten.
- Build files: `Dockerfile`, `docker-compose.yml`, `.env.example`,
  `.dockerignore`, `.python-version`, `pyproject.toml`, `uv.lock`.
- **Dependencies.**
  - Runtime: `subtranslate` (git, pinned), `fastapi`, `uvicorn`,
    `python-multipart`. The MVP's `jinja2`, `aiosqlite`, the direct `openai`
    dependency (now via the CLI) and the `uvicorn[standard]` extras were
    dropped.
  - Dev: `pytest`, `httpx2`, `ruff`.
  - e2e: `playwright`.
- **Persistence.** `ST_DATA_DIR` (`/app/data`) holds `app.db`, `checkpoints/`,
  `uploads/`, `outputs/` and `tmp/`. Configuration is environment-only
  (`.env.example`); secrets are file-based.
- **Commits.** 20 commits on the branch, `f72f800` … `105665c`; the review
  remediation is `6ecb8ff`, `7712f50`, `76ddc21` and `105665c`. This report
  (`1c30d2b`) and a documentation fix-up follow them. The branch is pushed;
  nothing is merged.
- **Final status.** Working tree clean on `feat/subtitle-translator-web-full`.

## Validation

### Commands executed

All run on the Mac Mini host (aarch64):

- `uv run ruff check .` and `uv run ruff format --check .`: clean.
- `uv run pytest -q`: **98 passed** (1 e2e deselected).
- `uv run pytest -q -m e2e`: **1 passed**. The full browser workflow, with a
  server restart and an interrupted job resumed.
- The new tests were also run against the pre-fix source: 15 fail, as they
  should. Four pass there too, as expected. Two of them are parity cases that
  need no SDK retries (400, and 503 with `x-should-retry: false`). The other two
  check behaviour the old code already had: pause during retry backoff, and
  checkpoint reuse under a new plan.
- `docker build`: arm64 image `sha256:2d15d76f…`, 220 MB. It runs as uid 1000,
  with ffmpeg 7.1 and CLI 18e61a6.
- `docker compose config --quiet`: OK.
- **Container smoke test** (project `st-smoke`, 127.0.0.1:18095, fixtures on a
  scratch tmpfs):
  - The container came up healthy.
  - In the browser: login, library and coverage scans, extraction (published
    via `renameat2` on the directory fd) and a dry-run plan. No page errors.
  - No temp files were left behind and no secrets appeared in the logs.
  - It was torn down afterwards.
- Earlier runs (2026-11-28), on the previous image:
  - Data persisted across a restart.
  - `backup` → restore → rollback by image tag worked.
  - A read-only `check-storage` against the real NAS verified
    `cifs //<nas-ip>/<share>`. A wrong source or a plain directory
    failed closed (exit 2).
- Manual browser check (2026-11-28, Playwright Chromium, on the fixture dev
  server): the flows listed in the checklist, in light and dark themes at
  1360 px and light at 390 px. No console errors other than the expected 401
  from a wrong password.

### Security and filesystem coverage

`test_security.py` (16 tests), `test_filesystem_safety.py` (16) and
`test_review_regressions.py` (14) cover:

- authentication on every route, cookie flags, CSRF and origin checks,
  network and Host allowlists, rate limiting including concurrent attempts,
  body limits, headers, secret redaction
- path traversal, symlinks at plan time, at execution time and during publish
- no-clobber races, storage identity, NAS loss mid-job, startup cleanup

### Review findings and remediation

The independent reviewer (a separate read-only agent) found 8 issues. All are
fixed, as listed in `docs/implementation-checklist.md`:

1. Symlink swap redirected writes (medium).
2. Overlapping storage checks interrupted jobs (medium).
3. A file under a ceiling could not resume (medium).
4. Responses without usage counted as $0 (low).
5. Startup cleanup raced with the worker (low).
6. No SDK-level retries; 120 s timeout (low).
7. The login limit could be bypassed with parallel requests (low).
8. Stale item statuses after failures or crash recovery (low).

### Not performed, and why

These were not authorized by the spec:
- deployment to `~/subtitle-translator-stack`
- access from the MacBook over the LAN or Tailscale
- writes to the real NAS
- behaviour across a real NAS remount
- the Glance edits
- any real OpenAI request

## Deployment handoff

| Item | Value |
|---|---|
| LAN URL | `http://<lan-ip>:8095` (*expected*) |
| Tailscale URL | `http://<host>:8095` (*expected*) |
| MagicDNS FQDN | `<host>.<tailnet>.ts.net` (host name verified on the host; access *not verified*) |
| Port | `8095` (verified free on 2026-11-28) |
| Deployment directory | `~/subtitle-translator-stack` |
| Compose project, service, container | `subtitle-translator`, `subtitle-translator`, `subtitle-translator` |
| Persistent data | `~/subtitle-translator-stack/data` → `/app/data`; secrets in `~/subtitle-translator-stack/secrets` |
| NAS | `/mnt/nas/data` bound at the same path, `rslave`, `create_host_path: false`; expected `cifs` from `//<nas-ip>/<share>` |
| Network | IPv4 publish on `0.0.0.0:8095`; app allowlists for loopback, LAN, tailnet and the Docker `10.0.0.0/8` range; no Tailscale Serve or Funnel; no public IPv6 |

Exact commands, the Glance snippets, backup, restore, rollback, NAS-outage
handling and the MacBook acceptance checklist are in `docs/deployment.md`
(steps 1–19 and the closing checklist). In short:

```bash
mkdir -p ~/subtitle-translator-stack/{data,secrets,backups} && cd ~/subtitle-translator-stack
cp ~/subtitle-translator-web/docker-compose.yml . && cp ~/subtitle-translator-web/.env.example .env
chmod 700 secrets data backups && docker compose build
# secrets/openai_api_key and secrets/admin_password_hash: runbook steps 5–6
docker compose run --rm --no-deps subtitle-translator subtitle-web check-storage
docker compose up -d && curl -s http://127.0.0.1:8095/healthz
```

## Remaining issues

- **Mandatory outstanding work (each needs your authorization):**
  - push the branch or open a PR
  - deploy
  - add the Glance entries
  - run the MacBook acceptance checklist
  - run one tiny real translation, download-only
  - make one real NAS write
- **Host-specific assumptions:**
  - The Docker address pool stays inside `10.0.0.0/8`.
  - The CIFS mount presents files as uid/gid 1000.
  - The firewalld zone keeps allowing 1025–65535/tcp on the LAN.
  - Port 8095 is still free at deployment time.
- **Unresolved blockers:** none.
- **Known limitations:**
  - Cost figures are estimates, not billing data.
  - The LAN connection is plain HTTP.
  - After a host NAS remount the container must be restarted.
    `homelab-nas-recovery.service` does not restart it.
  - Source files are re-validated and then read by path. A swap in that short
    window is caught for translation sources by the planned SHA-256 check, but
    not for videos read by ffmpeg. The extraction output still goes only to the
    validated directory.
- **Optional improvements** (*recommendations*):
  - Add `subtitle-translator` to the NAS recovery restart list (changes
    existing infrastructure, so it needs your approval).
  - Use HTTPS through Tailscale Serve.
  - Allow raising a job's ceiling in place.
  - OCR for image subtitles.
  - Batch translation for other language pairs once the CLI supports them.
