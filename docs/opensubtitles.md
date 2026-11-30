# OpenSubtitles.com integration

Since v1.1 the application can search OpenSubtitles.com for Brazilian
Portuguese (or English) subtitles and download a chosen one next to the video.
It uses only the official **OpenSubtitles.com REST API v1**: no XML-RPC, no
scraping, no AI services. The integration is optional. Coverage analysis,
extraction and translation work without it.

## Account, API key and secrets

1. Create an OpenSubtitles.com account and an API consumer (API key) in the
   account's API consumer settings.
2. On the server, write the key and the account password to secret files in
   the stack folder (never in `.env`, never in Git):

   ```bash
   cd ~/subtitle-translator-stack
   printf '%s' '<api-key>'  > secrets/opensubtitles_api_key
   printf '%s' '<password>' > secrets/opensubtitles_password
   chmod 600 secrets/opensubtitles_*
   ```

   Empty files keep the integration disabled; the files must exist because
   Compose mounts them.
3. In `.env`: `ST_OPENSUBTITLES_USERNAME=<account user name>`. The other
   `ST_OPENSUBTITLES_*` settings in `.env.example` have safe defaults.
4. Restart, then Settings → OpenSubtitles → **Test connection**. This logs in,
   reads the account level and the remaining download allowance, and
   downloads nothing.

With the API key alone, searching works, but the allowance is not reported
and downloads depend on the provider's anonymous limits. Configure the account
for normal use.

Credentials are read once at startup, sent only to `api.opensubtitles.com`
(or the `vip-api` host the login returns), and registered for log redaction.
They are never returned to the browser, written to logs or error messages, or
baked into the image. Download links and session tokens are treated as secrets
too (only the most recent ones are kept for redaction; older ones have
expired). A stored link is cleared once the file is saved, when another job
reuses it, and once it has expired (checked at startup and when a download job
starts). After a failed login the client stops retrying until
**Test connection** or a restart, so a wrong password cannot lock the account.

| Variable | Default | Purpose |
|---|---|---|
| `ST_OPENSUBTITLES_API_KEY_FILE` | — (Compose sets it) | API key secret file. |
| `ST_OPENSUBTITLES_PASSWORD_FILE` | — (Compose sets it) | Account password secret file. |
| `ST_OPENSUBTITLES_USERNAME` | — | Account user name. |
| `ST_OPENSUBTITLES_ENABLED` | `true` | `false` hides the provider even when configured. |
| `ST_OPENSUBTITLES_TIMEOUT_SECONDS` | `20` | Per-request timeout. |
| `ST_OPENSUBTITLES_MAX_BATCH_ITEMS` | `500` | Items per batch search job. |
| `ST_OPENSUBTITLES_MAX_BATCH_DOWNLOADS` | `100` | Downloads per batch download job. |
| `ST_OPENSUBTITLES_MAX_DOWNLOAD_KB` | `2048` | Largest accepted subtitle file. |
| `ST_OPENSUBTITLES_SEARCH_TTL_HOURS` | `72` | How long stored results can be used for downloads. |
| `ST_OPENSUBTITLES_MIN_INTERVAL_SECONDS` | `0.5` | Pause between API requests. |
| `ST_OPENSUBTITLES_DOWNLOAD_HOSTS` | `opensubtitles.com,opensubtitles.org` | Allowed hosts (and subdomains) for download links. |

## What is sent (privacy)

Per search, and nothing else:

- the language (`pt-br` or `en`) and the media type (`movie` / `episode`);
- the title: the show folder name for episodes, the movie folder name for
  movies, without year or id tags, lower-cased. For a movie file directly in
  the library root (no folder of its own), only the title part of the file
  name is used: everything from the year or the first release tag
  (`1080p`, `BluRay`, `WEB-DL`, `x264`, …) onwards is dropped;
- the year (movies), the season and episode numbers (episodes);
- IMDb/TMDB ids **only** when written as explicit tags in the folder or file
  name (`{imdb-tt0133093}`, `[tmdbid-603]`), instead of the title;
- the **moviehash** of the video, unless disabled under *Refine search*.

Never sent: paths, release names or full file names, host names, the
inventory, or anything about other items. Release names are compared locally
by the application.
Requests go only to HTTPS port 443 on the allowlisted hosts, after checking
that every resolved address is public (no private, loopback or link-local
targets). Redirects are re-validated, and credentials are dropped on any host
change. The expandable *What was sent to OpenSubtitles* section of every search
shows the exact parameters.

### Moviehash

The OpenSubtitles hash is computed from the file size plus the first and last
64 KiB of the video. It reads 128 KiB from the NAS, with a time bound, and
never follows symlinks. Files smaller than 128 KiB, or an unavailable NAS,
mean no hash, and the search continues without it. A provider-reported hash
match means the subtitle was made for **this exact file**. It is the strongest
synchronization signal, but it does not guarantee quality or perfect timing.

## Languages

| Application | Provider code | Saved as |
|---|---|---|
| Brazilian Portuguese (`pt-BR`) | `pt-br` | `<video>.pt-BR.srt` |
| English (`en`) | `en` | `<video>.en.srt` |

European Portuguese (`pt-pt`) and every other language are never counted as
Brazilian Portuguese. Results reported in another language are not eligible.
Only these two languages are offered because the CLI's naming rules recognize
them. Subtitles marked hearing impaired or forced get `.sdh` / `.forced`
before `.srt` (`<video>.pt-BR.sdh.srt`). Remote file names are never used.

## Ranking

Results are ranked deterministically. Each candidate shows its tier, its
reasons and its warnings:

| Tier | Meaning | Automatic recommendation |
|---|---|---|
| Exact file match (moviehash) | Provider reports a hash match and the identity agrees | yes, if standard |
| Same release name | Release/file name equals the local video name | yes, if standard and unambiguous |
| Similar release name | Shares most release tokens (shows "shares X of Y") | no |
| Same title/episode | Identity matches, release differs or is unknown | no |
| Media identity uncertain | Title differs and no id confirms it | no |
| Not eligible | Wrong episode/season/year/IMDb id/language, multi-file (CD) subtitles, no file id | never offered |

Within a tier: standard before forced, human before AI/machine translated,
non-SDH before SDH, trusted uploader, download count, rating, file id.
"Standard" means not forced, not SDH and not AI or machine translated. Only
standard *exact file* or unambiguous *same release* results are recommended
automatically. Everything else requires a manual choice. A match is not a
promise of synchronization; use **Adjust timing** ([subtitle-timing.md](subtitle-timing.md))
if needed.

## Individual workflow

Library → item → **Find subtitles…**: choose the language, optionally refine
(title, year, season/episode, moviehash on or off), then search. Searching
never downloads and uses no allowance. Results are stored for the configured
TTL.

- **Download…** plans a download next to the video. The plan shows the output
  name and the allowance, then needs confirmation.
- **Save copy…** keeps the file in application storage for a browser download
  (job page) instead of writing to the library. Use it when the destination
  already exists or as an alternative to existing subtitles.

If the item already has suitable subtitles, the dialog says so and a download
becomes an explicit *alternative*. It still never overwrites anything.

## Batch workflow

Library → filter (show, season, …) → select items, **all matching**, or
**Entire season** → **Find subtitles** / **Download subtitles**. The selection
bar and every plan show the scope and its item count.

- **Batch search** (read-only job): items that already have suitable
  subtitles are skipped unless *Also search items that already have suitable
  subtitles* is checked. One request at a time, with rate-limit handling. The
  limit is `ST_OPENSUBTITLES_MAX_BATCH_ITEMS`.
- **Batch download** uses only stored, unexpired search results, never a new
  search. Exact file and unambiguous same-release matches are selected
  automatically. Ambiguous items are skipped until you **Choose…** a subtitle
  in the preview, and you can **Change…** any selection. Items are skipped with
  a reason when covered, not searched, expired, failed, ambiguous, without a
  result, when the video changed since the search, or when the destination
  exists. The plan is immutable once confirmed.

During execution each item is re-checked: the destination must still be
absent, the video unchanged, and the item still needing subtitles. A failed
item is never replaced by a different subtitle. Each file is validated before
publishing: size limit, no archive, HTML or JSON; valid SRT timestamps; text
present; parsed by the CLI. It is then normalized to UTF-8 and published
without overwriting, and the item's inventory is refreshed.

## Quota, errors and recovery

Downloads use the account's **OpenSubtitles download allowance**. This is
unrelated to **OpenAI cost**: provider jobs make no OpenAI requests and are
labelled *OpenSubtitles quota*, while translation jobs are *Paid · OpenAI*.

- Plans show the remaining allowance as last reported by the provider. A plan
  needing more downloads than remain is blocked ("Reduce the selection to N or
  fewer"). An unknown allowance produces a warning.
- A download authorization request (`POST /download`) is **never retried
  automatically**. A still-valid link from an earlier authorization of the same
  file is reused instead of requesting a new one.
- Quota exhausted (`406`, or a message about the download allowance): the job
  stops, and the remaining items are marked skipped. When a successful
  authorization reports `remaining: 0`, the job stops the same way without
  sending a request that would be refused. Rate limited (`429` that is not
  about the download allowance): the job is interrupted and can be resumed
  later. Authentication failure: the job fails, nothing is retried. A login
  that fails before `POST /download` is sent is recorded as *not sent*: no
  allowance was used.
- Server errors, timeouts, and success answers without a usable link or body
  during an authorization are **uncertain**: the download may have been
  counted. A definite refusal (`4xx`) is recorded as *rejected*.
- Uncertain authorizations, including a restart or a stop during one, set the
  job to require an acknowledgment before resuming or retrying ("continuing may
  use the allowance again"). Jobs are never resumed automatically.
- A provider outage is reported as *search failed*, never as "no subtitles".
  Recommendations keep translation available as an option.

API facts verified from the official OpenAPI document: endpoints, headers
(`Api-Key`, `User-Agent`), login `base_url`, `remaining` in download responses,
and language codes. Assumed but not verified against the live service: the
exact status code for quota exhaustion (handled as `406` or a quota message),
rate-limit headers beyond `Retry-After`, token lifetime (a `401` triggers one
re-login), and whether re-downloading the same file counts again.

## Limitations

- Only `pt-BR` and `en`, only SRT output, single-file subtitles.
- Identification relies on folder names (and explicit id tags) plus the
  moviehash. Unusual folder names may need *Refine search*.
- Synchronization is never verified automatically.
- Results expire after the TTL; download plans need a fresh search after that.
- Real-provider behavior was tested against an API fake that follows the
  official contract. Test connection before the first real download.
