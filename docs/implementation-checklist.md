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
- [~] 7. Security and filesystem safeguards — implemented; dedicated tests pending (stage 9)
- [ ] 8. Docker and deployment preparation (compose, Glance snippets, runbook)
- [ ] 9. Automated validation (app/security/filesystem tests, browser e2e, docker build)
- [ ] 10. Consolidated review and remediation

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
