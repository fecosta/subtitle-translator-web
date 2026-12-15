# Subtitle Translator Web

Self-hosted web application for discovering, extracting, translating and
managing subtitles of a movie and TV library. It runs on the Mac Mini homelab,
works on the PiNAS media share, and is used from a browser (MacBook) over the
LAN or Tailscale. Nothing needs to be installed on the client.

Translation, coverage analysis, embedded-track selection and extraction come
from the [Subtitle Translator CLI](https://github.com/fecosta/subtitle-translator-cli)
(`subtranslate`), imported as a library and pinned to an exact commit. The web
application adds what a long-running, unattended service needs: persistent
jobs, progress, pause/resume/cancel, recovery after restarts, cost accounting,
NAS identity checks, and a browser UI.

Deployment runbook: [docs/deployment.md](docs/deployment.md).
How existing subtitles (external and embedded) decide what gets translated:
[docs/effective-coverage.md](docs/effective-coverage.md).
v1.1 guides: [season filter, scope and recommendations](docs/season-scope-and-recommendations.md),
[timing adjustment and backups](docs/subtitle-timing.md),
[OpenSubtitles.com](docs/opensubtitles.md).
v1.2 interface: [design system](docs/design-system.md).
v1.3: [Auto Sync — automatic subtitle synchronization](docs/auto-sync.md);
v1.4: [localized sync verification](docs/auto-sync.md#localized-consistency-verification-v140);
v1.4.1: [Advanced Speech Verification](docs/auto-sync.md#advanced-speech-verification-v141) (optional);
v1.5: [subtitle language verification and safe deletion](docs/effective-coverage.md#subtitle-content-language-verification).

Current production release: **v1.5.0** (`f508e50`), deployed on
2026-12-15 with Advanced Speech Verification still enabled; the product
owner's acceptance is pending. The project is in operations and maintenance: further
development follows operational problems or product-owner requests.
The release record, with validation, backup and rollback references, is in
[docs/implementation-checklist.md](docs/implementation-checklist.md#production-release-record).

## Features

- **Interface (v1.2)** — an admin layout modelled on Django Unfold (not
  installed; native JS and one stylesheet): a grouped sidebar that collapses
  to an icon rail, a mobile drawer, breadcrumbs, light / dark / system
  themes, tabs, row menus and compact tables. It meets WCAG 2.2 AA contrast,
  works with the keyboard and respects reduced motion. Routes, deep links
  and URL filter state are unchanged. See
  [docs/design-system.md](docs/design-system.md).
- **Dashboard** — movie/episode counts, effective PT-BR coverage (external
  files and embedded tracks, each item counted once), PT-BR extractable,
  generic Portuguese, needs translation / review, discovery incomplete,
  external-subtitle categories, active and recent jobs, recent errors,
  estimated spending, NAS and application health, last successful scan.
  Since v1.2: KPIs, a movies / TV split with the source split (external file
  only, embedded only, both), and recommended actions with counts that link
  to the matching library filter. Opening it never contacts a provider.
- **Library** — movies and TV episodes with search, sorting, effective
  coverage and external-category filters, pagination, multi-select (page or
  "all matching"), external and embedded subtitle inventories with raw and
  normalized track metadata, next recommended action, per-item eligibility and
  skip reasons, English and PT-BR extraction, translation planning, JSON/CSV
  export. Since v1.1: a season filter (Specials and unknown season included,
  kept in the URL), explicit operation scope with counts (selection, all
  matching, entire season) enforced by the server, scoped embedded discovery,
  and an advisory **recommended action** per item. Since v1.2: a compact
  toolbar with a collapsible filter panel, removable active-filter chips, a
  row actions menu, a batch toolbar that always names its scope, and a tabbed
  media details dialog (Overview, External subtitles, Embedded tracks, Find
  subtitles, History).
- **Language verification (v1.5)** — verify declared versus detected subtitle language offline, for one file, a selection or a season; conservative results are cached by whole-file identity and never trigger automatic scans.
- **Safe subtitle deletion (v1.5)** — remove one external SRT through a confirmed, backup-first plan; History and Restore keep the verified backup. Do not delete while another tool may be writing to the same folder ([limit](docs/effective-coverage.md#language-verification-and-safeguards)).
- **Timing adjustment (v1.1)** — shift an external SRT by a constant offset
  with a read-only preview and boundary rules. Confirmed replacements make a
  verified backup in application storage first, and earlier versions can be
  restored. Backups are never deleted automatically.
- **Auto Sync (v1.3)** — align an external SRT automatically to the video's
  audio (chosen audio stream) or to a correctly timed reference subtitle
  (external or embedded text track), with [FFsubsync](docs/auto-sync.md)
  running locally (no OpenAI, no allowance). It corrects a constant offset
  and standard frame-rate drift (23.976 / 24 / 25 fps). Results are
  classified conservatively with the measured evidence shown, including the
  raw engine score, which is never presented as a confidence. The preview
  covers the beginning, middle and end. Audio results (v1.4) are also
  checked section by section on a timeline: a part that may not follow the
  correction (for example, the last minutes of a different cut) blocks the
  replacement, and unverifiable results need an individual review.
  **Advanced Speech Verification (v1.4.1, optional)** checks a result
  further: whisper.cpp, in its own offline container, recognizes English
  dialogue in six 30-second samples and compares it with the subtitle's
  lines (PT-BR through an English subtitle with the same timing). A potential
  textual timing mismatch blocks the replacement; a supportive result grants
  nothing. You can download the synchronized
  copy, or apply it through the same verified-backup replacement as manual
  timing. Batch analysis covers a selection or a season, and each result is
  reviewed before an explicitly approved apply plan.
- **OpenSubtitles.com (v1.1, optional)** — official REST API only. Individual
  and season/batch search with transparent ranking (moviehash = exact file
  match). Downloads use the provider allowance and need confirmation, are
  validated and never overwrite. Credentials stay server-side.
- **Translate** — one SRT from the library or an uploaded file; languages,
  model, batch size and spending ceiling; dry-run preview with subtitle count,
  batches, token and cost estimates and the output name; explicit
  confirmation; live progress; validation result; download or save next to the
  source (never overwriting).
- **Batch translation and extraction** — read-only plans with the CLI's
  eligibility rules plus the effective-coverage policy (items that already have
  PT-BR, embedded or external, are excluded with a reason and cost nothing),
  then one confirmed background job.
- **Jobs** — pending, running, paused, interrupted, completed and failed jobs
  with progress, per-item results, sanitized logs, tokens and estimated cost,
  and pause / resume / cancel / retry where the state allows it. Each job has a
  category (read-only, local processing, local files, OpenSubtitles quota,
  paid OpenAI) that can be filtered.
- **Settings** — tabs (General, Translation, OpenSubtitles, Libraries &
  storage, System) with an unsaved-changes marker; OpenAI status, default model, languages, batch size and
  spending ceiling, library selection inside the authorized roots, NAS status
  and expected identity, OpenSubtitles status / connection test / default
  language, subtitle backup usage, theme (system / light / dark).

## Architecture

```
Browser (MacBook) ──HTTP──► FastAPI app (one process, one port, same origin)
                              ├─ JSON API + static ES-module frontend
                              ├─ SQLite (WAL): sessions, inventory, plans, jobs, usage
                              ├─ one background worker thread (FIFO, single instance lock)
                              └─ subtranslate (CLI) ── OpenAI API
                                                   └── ffprobe / ffmpeg
NAS: /mnt/nas/data (CIFS) ── verified by mount identity before every write
```

- **CLI integration.** `subtranslate` is a regular dependency pinned to
  `fecosta/subtitle-translator-cli@18e61a64f468a139c04a34f884b76705509e5737`
  in `pyproject.toml` and `uv.lock`. The adapter in `src/subtitle_web/engine/`
  calls the CLI's own batch translator, prompts, SRT parsing, validation,
  checkpoints, naming, coverage scanner and extraction arguments. It does not
  copy them. `tests/test_parity_*.py` check that the web paths produce the
  same requests, files and decisions as the CLI.
- **Web-specific additions (behavioural differences).** Translation runs
  through the CLI batch engine with hooks for metering, cooperative
  pause/cancel and the spending ceiling. Outputs are validated in a temporary
  file and published with a no-overwrite primitive (`renameat2(RENAME_NOREPLACE)`,
  then `link`, then an `O_EXCL` placeholder; never check-then-write). TV
  episodes are associated per video, because the CLI scanner is movie-oriented.
  Embedded probes are cached by file size and mtime. **Effective coverage**
  (`engine/coverage.py`) adds embedded tracks, titles and dispositions to the
  CLI's external-only decision for PT-BR targets: existing PT-BR, generic or
  conflicting Portuguese, failed or missing probes all block automatic paid
  translation, and the worker re-checks with a fresh probe before every paid
  file. See [docs/effective-coverage.md](docs/effective-coverage.md).
- **OpenAI retries.** The CLI builds its client with the SDK defaults: two
  automatic retries per call that honour `Retry-After`, and a 600 s timeout.
  The web app turns the SDK's own retries off so that every HTTP attempt is
  metered, and applies the same rules itself (retryable errors, `Retry-After`,
  backoff, two retries). Before each attempt it re-checks pause/cancel and the
  spending ceiling. The number and content of HTTP requests match the CLI's
  (checked against the real SDK in `tests/test_parity_translation.py`).
- **Persistence.** Everything lives in `ST_DATA_DIR` (`/app/data` in the
  container): `app.db`, `checkpoints/`, `uploads/`, `outputs/` (download-only
  results), `subtitle-backups/` (v1.1), `tmp/`. v1.1 schema changes are
  additive tables only. v1.0 still opens an upgraded database, so an image
  rollback needs no data restore.

## Running locally (development)

```bash
uv sync --extra dev
# Disposable fixtures + fake OpenAI and OpenSubtitles; never touches real media or the APIs:
uv run python -m tests.devserver /tmp/st-dev 8765   # admin / correct horse battery
```

A real configuration uses the environment variables below; see
`.env.example`. `uv run subtitle-web serve` starts the server and
`uv run subtitle-web hash-password` prints a password hash.

## Configuration

Server-side only; nothing here can be changed from the browser.

| Variable | Default | Purpose |
|---|---|---|
| `ST_DATA_DIR` | `/app/data` | Database, checkpoints, uploads, outputs, temp files. Must not be inside a media root. |
| `ST_MOVIES_ROOT`, `ST_TV_ROOT` | — | Authorized library roots (absolute, non-overlapping). |
| `ST_NAS_MOUNT_POINT` | — | Mount point whose identity is verified before NAS work. |
| `ST_NAS_EXPECTED_SOURCE` | — | Expected mount source, e.g. `//<nas-ip>/<share>`. |
| `ST_NAS_EXPECTED_FSTYPE` | `cifs` | Expected filesystem type. |
| `ST_REQUIRE_STORAGE_VERIFICATION` | `true` | With no mount point configured, `true` disables library work; `false` is development mode. |
| `ST_STORAGE_PROBE_TIMEOUT_SECONDS` | `10` | Bound for every NAS probe (hung CIFS never blocks the app). |
| `OPENAI_API_KEY_FILE` / `OPENAI_API_KEY` | — | OpenAI key; the `_FILE` form (Docker secret) is preferred. |
| `ST_ADMIN_USERNAME` | `admin` | Administrator user name. |
| `ST_ADMIN_PASSWORD_HASH_FILE` / `ST_ADMIN_PASSWORD_HASH` | — | scrypt hash from `subtitle-web hash-password`. |
| `ST_ALLOWED_HOSTS` | `localhost,127.0.0.1,::1` | Host-header allowlist (`*` disables the check). |
| `ST_TRUSTED_NETWORKS` | private ranges + `100.64.0.0/10` | Client networks allowed to connect at all. |
| `ST_COOKIE_SECURE` | `false` | Set `true` only when served over HTTPS. |
| `ST_SESSION_IDLE_HOURS` / `ST_SESSION_MAX_DAYS` | `12` / `7` | Session lifetime. |
| `ST_MAX_UPLOAD_MB` | `5` | Upload size limit. |
| `ST_OPENAI_TIMEOUT_SECONDS` | `600` | Per-request timeout (the OpenAI SDK default the CLI uses). |
| `ST_PLAN_TTL_MINUTES` | `60` | How long a preview plan can be confirmed. |
| `ST_EXTRA_MODELS` | — | Extra selectable models (no local pricing → cost unknown). |
| `ST_PORT` | `8095` | Listening port. |
| `ST_OPENSUBTITLES_API_KEY_FILE`, `ST_OPENSUBTITLES_PASSWORD_FILE`, `ST_OPENSUBTITLES_USERNAME`, `ST_OPENSUBTITLES_*` | — | Optional OpenSubtitles.com integration; see [docs/opensubtitles.md](docs/opensubtitles.md). |
| `ST_SYNC_ENABLED`, `ST_SYNC_*` | `true`, … | Auto Sync switch, time / memory / offset / media-length limits and result retention; see [docs/auto-sync.md](docs/auto-sync.md#operational-limits). |
| `ST_SPEECH_ENABLED`, `ST_SPEECH_TIMEOUT_SECONDS`, `ST_SPEECH_SPOOL_DIR` | `false`, `300`, `<data>/speech-spool` | Advanced Speech Verification (v1.4.1, optional), with the `speech-worker` container; see [docs/deployment.md §14g](docs/deployment.md#14g-advanced-speech-verification-v141-optional). |

Compose-only variables (`ST_SOURCE_DIR`, `ST_BIND_ADDRESS`, `ST_UID`, …) are
documented in `.env.example`.

## Security model

- Private homelab service: a single administrator, no registration.
- Every API route except `/healthz` (which returns only `{"status":"ok"}`)
  requires a session; every state-changing route also requires a CSRF token
  and a same-origin `Origin`/`Sec-Fetch-Site`.
- Requests are refused unless the client IP is in `ST_TRUSTED_NETWORKS` and
  the `Host` header is in `ST_ALLOWED_HOSTS`. Strict CSP, `frame-ancestors
  'none'`, no CORS.
- Passwords: scrypt. Sessions: server-side, `HttpOnly`, `SameSite=Strict`.
  Failed logins are rate limited (5 per client and 30 overall per 15 minutes).
  Each attempt is counted before the password is checked, so parallel requests
  cannot get around the limit.
- Request bodies are size-limited; uploads are parsed as SRT and stored only in
  the app data directory.
- **Transport:** the app is served over plain HTTP like the rest of the
  homelab. Traffic over Tailscale is encrypted by WireGuard. On the home LAN it
  is not, so the password and session cookie are only as private as the LAN.
  Use it from the LAN only if you trust that network; otherwise use the
  Tailscale address.
- The OpenAI key is read from a secret file and never reaches the browser, the
  logs (registered secrets are redacted), or the image. The browser cannot
  choose provider endpoints, filesystem roots, or anything outside the
  authorized library roots.
- OpenSubtitles credentials are secret files as well. Provider requests go
  only to allowlisted HTTPS hosts that resolve to public addresses, and
  redirects are re-validated. Only the metadata listed in
  [docs/opensubtitles.md](docs/opensubtitles.md) is sent: never paths, release
  names or full file names (a movie without its own folder sends only the
  title part of its file name).
- The container runs as uid 1000, read-only root filesystem, all capabilities
  dropped, `no-new-privileges`, no Docker socket, no privileged mode.

## NAS safety and failure behaviour

- Library roots, item paths and destinations are validated canonically:
  traversal and symlink escapes are rejected. This happens when a plan is
  created and again when the job runs. Outputs are written through a handle on
  the destination directory, opened one component at a time without following
  symlinks. Just before the final rename the app checks that this is still the
  directory at that path. A folder swapped for a symlink after planning
  therefore cannot redirect a write outside the library.
- Videos are never modified. Translation, extraction and provider downloads
  never modify existing subtitles: outputs are written to a temporary file,
  validated (entries, timestamps, order, no empty entries), then published
  without overwriting, and a file that appears after planning is never
  replaced. The deliberate exceptions are a confirmed timing adjustment,
  Auto Sync application or restore of a single external SRT. Each is
  hash-checked, backed up and verified first, then renamed into place
  ([docs/subtitle-timing.md](docs/subtitle-timing.md),
  [docs/auto-sync.md](docs/auto-sync.md#safe-replacement)). Auto Sync
  analysis itself only reads the video and subtitles.
- Before scans and before every write, the app re-checks that
  `ST_NAS_MOUNT_POINT` is a mount of the expected type and source and that its
  device matches the mount table. A plain directory, another share or a stale
  bind mount fail closed. All probes are time-bounded.
- If the NAS disappears, NAS operations are disabled with an actionable
  message, running jobs stop at the next safe point with their checkpoints
  kept, and the last valid inventory stays visible marked as stale. The UI,
  job history and settings stay available. Nothing on the host or NAS is ever
  remounted or reconfigured by the app.

## Jobs, recovery and cost

- Job states: `pending → running → completed | partially_completed | failed |
  cancelled`, plus `paused` and `interrupted`. One worker runs one job at a
  time. A second app instance on the same data directory refuses to start.
- Confirmations carry an idempotency key and a single-use plan, so double
  clicks, retries and reconnects never create duplicate jobs. Each output path
  can be reserved by only one active job.
- Closing the browser does not affect jobs. Reopening the page reattaches to
  the current progress.
- On shutdown the worker stops at the next safe point (checkpoint written).
  After a restart, jobs that were running become `interrupted` and **are never
  resumed automatically**. Resume is an explicit action, and resuming
  translation continues from the CLI checkpoint. If an OpenAI request was in
  flight when the app stopped, its cost is "uncertain" and resuming requires
  acknowledging that the work may be paid for twice.
- Costs are **estimates** from the token usage OpenAI reports for each request,
  multiplied by the local price table (`gpt-4.1-mini`, `gpt-4.1-nano`,
  `gpt-4.1`, `gpt-4o-mini`). They are not billing data. Models without a local
  price show "cost unknown". The spending ceiling is checked before each file,
  each batch and each HTTP attempt using the CLI's estimates, so a request
  already in flight can exceed it slightly. It is not an OpenAI billing cap.
  Requests with an uncertain outcome and responses without usage data count at
  their estimate. As in the CLI, a ceilinged batch stops after a file whose
  real cost is unknown. A resumed file counts only its remaining part. Files
  stopped by the ceiling need a new plan with a higher ceiling, which picks up
  the existing checkpoint.

## Testing

```bash
uv sync --extra dev --extra e2e
uv run playwright install chromium     # once, for the browser tests
uv run ruff check src tests && uv run ruff format --check src tests
uv run pytest -q                       # unit, API, security, filesystem, parity
uv run pytest -q -m e2e                # browser end-to-end (Playwright)
uv run python -m tests.screenshots /tmp/st-shots   # visual check, all viewports, light and dark
docker compose config --quiet && docker build -t subtitle-translator-web:dev .
```

Tests use disposable fixtures, a fake OpenAI client, a fake OpenSubtitles API
(behind the real HTTP safety checks) and fake mount tables. They never touch
the NAS, real media, OpenAI or OpenSubtitles.

## Known limitations

- Library batch translation follows the CLI scanner: English sources, PT-BR
  targets. Other language pairs are available for single-file translation.
- Image-based subtitles (PGS/VobSub) are reported, and image-based PT-BR
  counts as coverage for playback, but they cannot be extracted; there is no
  OCR.
- Subtitle languages are decided from metadata (tags, titles, dispositions),
  never from the subtitle text.
- Cost figures are local estimates (see above).
- Plain HTTP on the LAN (see Security model).
- OpenSubtitles: only PT-BR and English, SRT, single-file subtitles;
  synchronization is never verified automatically. Some provider behaviors
  (exact quota status code, re-download counting) are assumptions; see
  [docs/opensubtitles.md](docs/opensubtitles.md).
- Manual timing adjustment is a constant offset only. Auto Sync adds global
  frame-rate drift (23.976 / 24 / 25 fps) but no piecewise alignment, so a
  subtitle for a different cut cannot be fixed (v1.4 can point to the part
  that differs, but does not correct it). It matches timing patterns, not
  meaning ([docs/auto-sync.md](docs/auto-sync.md#known-limitations-when-synchronization-is-unreliable)).
  Not every subtitle can be synchronized correctly; playback stays the
  acceptance test.
- Advanced Speech Verification samples six 30-second excerpts of English
  audio only (PT-BR only through an English subtitle with the same timing;
  untagged audio is unsupported). It can block a replacement, never allow
  one, and short errors between samples can be missed
  ([docs/auto-sync.md](docs/auto-sync.md#known-limitations)).
  On CIFS, atomicity and durability depend on the NAS
  ([docs/subtitle-timing.md](docs/subtitle-timing.md)).
- If the CIFS share is remounted on the host while the container is running,
  the app detects it and stops NAS work; restart the container afterwards
  (see the runbook).
