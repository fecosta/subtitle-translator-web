# Implementation checklist (recovery aid)

Branch: `feat/subtitle-translator-web-full` (based on `feat/subtitle-translator-web-mvp`).
CLI reference: `fecosta/subtitle-translator-cli@18e61a64f468a139c04a34f884b76705509e5737` (295/295 upstream tests pass).

Status legend: `[x]` done · `[~]` in progress · `[ ]` pending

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
- [ ] Deploy — authorized in the final review request; see the PR and deployment report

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
