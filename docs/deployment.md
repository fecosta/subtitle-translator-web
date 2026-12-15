# Deployment runbook — Mac Mini homelab

Status: **deployed, in operations and maintenance.** Production runs
**v1.5.0** on port 8095 since 2026-12-15 (§14h), with the optional
`speech-worker` container of v1.4.1 enabled (§14g); the product owner's
acceptance of v1.5.0 is pending (v1.4.1 was accepted on 2026-12-07).
Release record, image IDs and backups:
[implementation-checklist.md](implementation-checklist.md#production-release-record).
The first deployment was prepared and tested in isolation from step 1 on;
the host facts below are those verified before it.

Values in angle brackets (`<lan-ip>`, `<tailscale-ip>`, `<host>`, `<tailnet>`,
`<nas-ip>`, `<share>`, `<user>`, `<wifi-ip>`) stand for this homelab's own
addresses and names, which are kept outside the public repository.

## Host facts (verified read-only on 2026-11-28)

| Item | Value |
|---|---|
| Host | `<host>`, Fedora Asahi Remix 42, aarch64, SELinux enforcing |
| Docker | docker-ce 29.5.3 (container SELinux labels **not** enforced), Compose v5.1.4, address pool `10.0.0.0/8` |
| LAN | `<lan-ip>` (end0), `<wifi-ip>` (Wi-Fi). Note: `<nas-ip>` is the **PiNAS**, not the Mac Mini |
| Tailscale | `<tailscale-ip>`, MagicDNS `<host>` / `<host>.<tailnet>.ts.net`; no Tailscale Serve config |
| IPv6 | only ULA addresses (LAN `fd24:…`, tailnet `fd7a:…`); no public IPv6 |
| NAS | `/mnt/nas/data`: systemd automount (`timeout=0`) + CIFS `//<nas-ip>/<share>`, `uid=1000,gid=1000`, `soft` |
| Media | `/mnt/nas/data/media/movies`, `/mnt/nas/data/media/tv` |
| Port | `8095` free |
| Firewall | firewalld zone `FedoraWorkstation` on end0/wlan; Docker publishes ports through its own rules, like Jellyfin and the ARR stack |
| NAS recovery | `homelab-nas-recovery.service` and `arr-nas-recovery.service` restart *only* qbittorrent, sonarr, radarr, lidarr and jellyfin |
| Glance | `~/glance/glance.yml`, monitor blocks "Local Services" (`<lan-ip>`) and "Tailscale Services" (`<tailscale-ip>`) |

Re-check them before deploying:

```bash
hostname; ip -4 -br addr; tailscale status --self
findmnt -T /mnt/nas/data
ls -ld /mnt/nas/data/media/movies /mnt/nas/data/media/tv
ss -ltn | grep -E ':8095\b' || echo "8095 free"
docker ps --format 'table {{.Names}}\t{{.Ports}}'
getenforce; docker info --format '{{.SecurityOptions}}'
```

Host-specific assumptions: the NAS share and its uid/gid; the Mac Mini's IPs;
user `<user>` (uid 1000); the source checkout at `~/subtitle-translator-web`;
deployment directory `~/subtitle-translator-stack`.

## 1. Connect to the Mac Mini

```bash
ssh <user>@<host>        # or ssh <user>@<lan-ip>
```

## 2. Get the code

The implementation branch is on GitHub (pull request against the MVP branch):

```bash
cd ~/subtitle-translator-web
git fetch origin
git checkout feat/subtitle-translator-web-full
git log --oneline -1
```

Once it is merged, check out `main` or a release tag instead.

## 3. Create the stack directory and configuration

```bash
mkdir -p ~/subtitle-translator-stack/{data,secrets,backups}
cd ~/subtitle-translator-stack
cp ~/subtitle-translator-web/docker-compose.yml .
cp ~/subtitle-translator-web/.env.example .env
chmod 700 secrets data backups
nano .env     # defaults already match the verified host facts above
```

`data/` must exist before starting, because Compose will not create it.

## 4. Build the image

```bash
cd ~/subtitle-translator-stack
docker compose build
docker image ls subtitle-translator-web
```

## 5. OpenAI API key (secret file, never in `.env`)

```bash
cd ~/subtitle-translator-stack
read -rsp 'OpenAI API key: ' key; echo
install -m 600 /dev/null secrets/openai_api_key
printf '%s' "$key" > secrets/openai_api_key; unset key
```

## 5b. OpenSubtitles credentials (v1.1, optional)

Compose mounts two more secret files, which must exist. Leave them empty to
keep OpenSubtitles disabled:

```bash
cd ~/subtitle-translator-stack
install -m 600 /dev/null secrets/opensubtitles_api_key
install -m 600 /dev/null secrets/opensubtitles_password
# To enable it (see docs/opensubtitles.md):
read -rsp 'OpenSubtitles API key: ' key; echo; printf '%s' "$key" > secrets/opensubtitles_api_key; unset key
read -rsp 'OpenSubtitles password: ' pw; echo; printf '%s' "$pw" > secrets/opensubtitles_password; unset pw
nano .env     # ST_OPENSUBTITLES_USERNAME=<account user name>
```

## 6. Administrator password

```bash
cd ~/subtitle-translator-stack
read -rsp 'Admin password (min 10 chars): ' pw; echo
install -m 600 /dev/null secrets/admin_password_hash
printf '%s\n' "$pw" | docker run --rm -i subtitle-translator-web:local subtitle-web hash-password > secrets/admin_password_hash
unset pw; head -c 12 secrets/admin_password_hash; echo '…'     # should start with "scrypt:"
```

The user name is `ST_ADMIN_USERNAME` in `.env` (default `admin`). To change
the password, repeat this step and then run `docker compose restart`.

## 7. Verify the NAS from inside the container

```bash
cd ~/subtitle-translator-stack
findmnt -T /mnt/nas/data
docker compose run --rm --no-deps subtitle-translator subtitle-web check-storage
```

The expected result is `"state": "ok"` and both roots `available`, `readable`
and `writable`. The check is read-only (`lstat`/`access`).

## 8. Check the port

```bash
ss -ltn | grep -E ':8095\b' && echo "8095 is taken: set ST_PORT in .env" || echo "8095 free"
```

## 9. Start

```bash
cd ~/subtitle-translator-stack
docker compose up -d
```

## 10. Health, status, logs

```bash
cd ~/subtitle-translator-stack
docker compose ps
docker inspect -f '{{.State.Health.Status}}' subtitle-translator
curl -s http://127.0.0.1:8095/healthz; echo        # {"status":"ok"}
docker compose logs --tail=100 -f
```

With speech verification enabled (§14g), add `--profile speech` so the
`speech-worker` container is included, for example `docker compose
--profile speech ps` and `docker inspect -f '{{.State.Health.Status}}'
subtitle-translator-speech`.

`/healthz` is liveness only. NAS state appears in the app (dashboard and
Settings → NAS storage) and in the logs.

## 11–12. Open it from the MacBook

| Network | URL |
|---|---|
| Home LAN | http://<lan-ip>:8095 |
| Tailscale (short name) | http://<host>:8095 |
| Tailscale (FQDN) | http://<host>.<tailnet>.ts.net:8095 |
| Tailscale (IP) | http://<tailscale-ip>:8095 |

These host names are already in `ST_ALLOWED_HOSTS`. To use a different name,
add it there and run `docker compose up -d`. Over Tailscale the traffic is
encrypted by WireGuard. On the LAN it is plain HTTP (see README → Security
model).

## 13. Glance

Add one entry to each existing monitor block in `~/glance/glance.yml`, keeping
the surrounding structure as it is. Under **Local Services** → `sites:`:

```yaml
              - title: "Subtitle Translator"
                url: "http://<lan-ip>:8095"
                check-url: "http://<lan-ip>:8095/healthz"
                icon: "https://cdn.jsdelivr.net/gh/homarr-labs/dashboard-icons/svg/openai.svg"
```

Under **Tailscale Services** → `sites:`:

```yaml
              - title: "Subtitle Translator"
                url: "http://<tailscale-ip>:8095"
                check-url: "http://<tailscale-ip>:8095/healthz"
                icon: "https://cdn.jsdelivr.net/gh/homarr-labs/dashboard-icons/svg/openai.svg"
```

Then reload Glance (only Glance):

```bash
cp ~/glance/glance.yml ~/glance/glance.yml.before-subtitle-translator
cd ~/glance && docker compose restart glance
```

`/healthz` needs no login and accepts any Host header. The Glance container
connects from the Docker `10.x` range, which is in `ST_TRUSTED_NETWORKS`.

## 14. Restart and update

Updating restarts the container. A translation that is running at that moment
becomes `interrupted` and must be resumed by hand, so check the Jobs page
first.

```bash
cd ~/subtitle-translator-stack
docker compose exec subtitle-translator subtitle-web backup /app/data/backups-tmp \
  && mv data/backups-tmp/*.tar.gz backups/                       # step 15
docker tag subtitle-translator-web:local subtitle-translator-web:previous
git -C ~/subtitle-translator-web pull --ff-only                  # or checkout a tag
cp ~/subtitle-translator-web/docker-compose.yml .                # review diffs first
diff ~/subtitle-translator-web/.env.example .env                 # new variables?
docker compose build && docker compose up -d
docker compose ps
```

Plain restart: `docker compose restart`.

**Upgrading to effective coverage** (embedded-subtitle awareness): no database
reset and no rescan are needed. New inventory columns are added and filled
from the stored metadata on first start. Then run **Discover embedded** once
per library. That re-probes cached videos to record track dispositions
(forced / hearing-impaired / commentary). Translation plans created before the
upgrade are refused; create them again. See
[effective-coverage.md](effective-coverage.md).

## 14b. Update to v1.1 (season scope, timing, OpenSubtitles)

v1.1 adds four database tables (additive; no existing table changes, schema
version stays 1), the `data/subtitle-backups/` directory and two optional
secrets. Nothing is rescanned or reset. Run the steps in order; stop and roll
back (step 16 of this list) if a check fails.

```bash
# 1. Repository update
cd ~/subtitle-translator-web && git fetch origin && git checkout <release-tag-or-main> && git log --oneline -1
# 2. No conflicting jobs: Jobs → Active must be empty (pause or let them finish)
curl -s http://127.0.0.1:8095/healthz
# 3. Persistent data backup (step 15)
cd ~/subtitle-translator-stack
docker compose exec subtitle-translator subtitle-web backup /app/data/backups-tmp
mv data/backups-tmp/*.tar.gz backups/
# 4. Verify the backup: lists app.db and the data directories
tar -tzf "$(ls -t backups/*.tar.gz | head -1)" | head
cp -a secrets "backups/secrets.$(date +%Y%m%d)" && chmod 700 backups/secrets.*
# 5. Keep the current image for rollback
docker tag subtitle-translator-web:local subtitle-translator-web:previous
# 6. New secrets (empty = OpenSubtitles disabled), see step 5b
install -m 600 /dev/null secrets/opensubtitles_api_key
install -m 600 /dev/null secrets/opensubtitles_password
cp ~/subtitle-translator-web/docker-compose.yml .     # adds the two secrets; review the diff
diff ~/subtitle-translator-web/.env.example .env      # add ST_OPENSUBTITLES_* as needed
# 7–9. Rebuild and update (the migration runs automatically on start)
docker compose build && docker compose up -d
# 10. Health
docker compose ps && curl -s http://127.0.0.1:8095/healthz
docker compose logs --since 5m subtitle-translator | grep -iE "error|traceback" || echo "no errors"
```

Then in the browser (MacBook):

11. **Settings**: defaults, libraries, NAS status unchanged; *Subtitle
    backups* shows 0; *OpenSubtitles* shows "Not configured" or "Configured".
12. **Jobs**: earlier jobs and their history are listed; the new category
    filter works.
13. **Dashboard / Library**: effective PT-BR counts match those before the
    update; a known item with embedded PT-BR still shows *PT-BR available*.
14. Acceptance: TV library → show → season filter; preview a timing
    adjustment and *Download adjusted copy* (both change nothing).
15. Only with credentials configured and authorized: Settings →
    OpenSubtitles → **Test connection** (no download), then one **Find
    subtitles** search (free). A real download uses allowance and needs
    separate authorization.
16. Rollback: step 18.

## 14c. Update to v1.2 (interface redesign)

v1.2 changes the frontend only, plus one display field in the stored
OpenSubtitles search view. There are no database changes, no new settings,
secrets or environment variables, and no compose changes. Follow steps 1–5
and 7–10 of 14b (backup, `:previous` tag, rebuild, health). Skip step 6.

Static files are served with `Cache-Control: no-cache`, so an ordinary reload
picks up the new interface. If a tab still shows the old layout, do a hard
reload (⌘⇧R). Theme and sidebar preferences are stored per browser, so the
first visit uses the system theme.

Then in the browser:

1. **Navigation**: the sidebar shows Workspace / Management. Collapse it to
   the rail, reload, and it stays collapsed. Switch Light / Dark / System
   from the sidebar footer.
2. **Dashboard**: the effective PT-BR count and percentage match v1.1. The
   recommended-action links open the library with that filter.
3. **Library**: TV → show → season. The URL keeps `show` and `season`.
   Active filter chips can be removed. Select two rows, then change a
   filter: the selection is cleared.
4. **Media details**: a known item with embedded PT-BR shows *PT-BR
   available*, with generic Portuguese listed separately. *Find subtitles*
   says "not searched yet" and does not search on its own.
5. **Settings**: opening any tab makes no provider request. *Test
   connection* is only on the OpenSubtitles tab.
6. Rollback: step 18 (`:previous`). Nothing in the data needs restoring.

## 14d. Update to v1.3 (Auto Sync)

v1.3 adds local subtitle synchronization ([auto-sync.md](auto-sync.md)).

- **Dependencies**: `ffsubsync==0.5.1` and its locked dependencies (prebuilt
  arm64 wheels; ffmpeg is already in the image). No PyTorch, Whisper or
  network service.
- **Database**: one new table (`sync_analyses`) and two nullable columns on
  `subtitle_operations`, created automatically on start. These changes are
  additive, so v1.2 runs on the upgraded database (tested).
- **Storage**: synchronized copies under `data/sync-results/` (kept 72 h,
  then deleted automatically) and short-lived working directories under
  `data/tmp/sync-*`.
- **Configuration**: optional `ST_SYNC_*` variables; the defaults need no
  `.env` change ([auto-sync.md](auto-sync.md#operational-limits)).
- **Unchanged**: secrets, compose, ports, Glance, SELinux, firewall and
  Tailscale. The candidate image was run with the compose limits (1 GiB
  memory, 2 CPUs, 256 pids, read-only root, 64 MiB `/tmp`) on synthetic
  media. With a 2-hour film, container memory peaked at 565 and 608 MiB in
  two runs, page cache included ([auto-sync.md](auto-sync.md#arm64)).
- **Image**: about 25 MB larger compressed (245 MB). The candidate build
  took 22 s on the Mac Mini: the dependencies were downloaded fresh, and
  the base and ffmpeg layers came from the cache.
- **Compatibility, tested with the images**: v1.3 upgrades a database
  created by v1.2 in place. v1.2 then reopens the upgraded database, lists
  Auto Sync jobs and backups, and rescans normally.
- **Real media and the NAS, tested with the candidate image (2026-12-02)**
  under the compose limits:
  - *Library, mounted read-only*: audio analyses of 99–139 min films took
    21–74 s, embedded-reference analyses 63 s, external-reference analyses
    2 s. Container memory peaked at 831 MiB including page cache (394 MiB
    anonymous). Every subtitle and video was unchanged afterwards.
  - *Disposable folder on the CIFS share*:
    - The NAS identity check passed.
    - Download, the confirmed apply, the verified backup and a byte-exact
      restore all worked.
    - Stale targets and references were refused at plan time and after
      confirmation.
    - Low-quality and copy-of-target results could not be applied.
    - Cancelling and restarting mid-analysis left no process or temp file,
      and the resumed analysis gave the same result.
    - All fixtures were unchanged at the end.
  - Audio analyses of real films were all classified *low quality*, even
    where the correction they found was right (see
    [auto-sync.md](auto-sync.md#real-media-evaluation-of-v130-2026-12-02)).
    Reference subtitles classified correctly.

Update procedure:

```bash
# 1. Repository update (the reviewed, merged v1.3 commit)
cd ~/subtitle-translator-web && git fetch origin && git checkout <release-tag-or-main> && git log --oneline -1
# 2. No conflicting jobs: Jobs → Active must be empty (pause or let them finish)
curl -s http://127.0.0.1:8095/healthz
# 3. Persistent data backup (step 15)
cd ~/subtitle-translator-stack
docker compose exec subtitle-translator subtitle-web backup /app/data/backups-tmp
mv data/backups-tmp/*.tar.gz backups/
# 4. Verify the backup: lists app.db and the data directories
tar -tzf "$(ls -t backups/*.tar.gz | head -1)" | head
# 5. Keep the current image (v1.2.0) for rollback
docker tag subtitle-translator-web:local subtitle-translator-web:previous
# 6. No compose or secret changes; Auto Sync defaults need no .env change
diff ~/subtitle-translator-web/docker-compose.yml docker-compose.yml && echo "compose unchanged"
# 7–9. Rebuild and update (the migration runs automatically on start)
docker compose build && docker compose up -d
# 10. Health
docker compose ps && curl -s http://127.0.0.1:8095/healthz
docker compose logs --since 5m subtitle-translator | grep -iE "error|traceback" || echo "no errors"
# 11. Engine availability: {"ok":true,"engine_version":"0.5.1",...,"ffmpeg":true,"ffprobe":true}
docker compose exec subtitle-translator python -m subtitle_web.engine.sync_worker --check
```

Then, in the browser (MacBook):

1. **Existing functions**:
   - Dashboard counts match v1.2.
   - Library show and season filters work.
   - An item's *Find subtitles* tab opens without searching.
   - Settings → OpenSubtitles opens without a request.
   - One manual timing preview works (do not apply it).
   - The Jobs history is intact.
2. **Engine**: Settings → System → *Auto Sync* shows *Available*,
   *FFsubsync 0.5.1* and the limits.
3. **Controlled synchronization acceptance**: pick one movie whose external
   PT-BR `.srt` is visibly early or late.
   - Open **Auto Sync…** and analyze with the video audio. On real films this
     is expected to give *Low-quality alignment*: nothing can be applied, and
     the best alignment is shown as *not recommended*. Note its offset, then
     analyze again with an English external or embedded subtitle as the
     reference, if the movie has one that plays in sync.
   - The analysis appears under Jobs as *Local processing*.
   - Check the classification, the offset and the preview at the beginning,
     middle and end against the video.
   - Use **Download synchronized copy** first and play it with the video.
   - Only then **Apply with backup…**: confirm, then check History (backup
     *Verified*, operation *Auto Sync*) and play the file in Jellyfin.
   - **Restore…** the backup to confirm the original comes back, then apply
     again if wanted.
4. **Quality guard**: analyze a subtitle that belongs to a different episode.
   It must not be offered for applying (*Low-quality* or *Ambiguous*).
5. Rollback, if needed: step 18 (`:previous`). No data restore is needed,
   and rolling back does not undo subtitles already synchronized (see step
   18).

## 14e. Update to v1.3.1 (audio assessment)

v1.3.1 corrects how Auto Sync judges **audio** alignments, which v1.3.0
classified as low quality on every real film
([auto-sync.md](auto-sync.md#real-media-audio-assessment-correction-v131)).

- **Unchanged**: dependencies, database schema, configuration, storage,
  compose, secrets, ports and limits. Reference-subtitle analyses,
  publication, backup and restore behave exactly as in v1.3.0. Audio
  analyses recorded by v1.3.0 keep their classification; analyze again to
  get the v1.3.1 assessment.
- **Resources**: the same as v1.3.0 on the same media (films of
  110–136 min: 20–34 s, worker peak 330–342 MiB; a 237-minute file:
  43–53 s depending on the host, the same in both versions, container at
  most 642 MiB anonymous). See [auto-sync.md](auto-sync.md#resources).
- **Rollback**: to `:v1.3.0`, with no data change (step 18 with
  `ST_IMAGE_TAG=v1.3.0`). Subtitles synchronized with v1.3.1 stay
  synchronized; each has a backup in History.

Update procedure: steps 1–5 and 7–11 of [§14d](#14d-update-to-v13-auto-sync),
with the v1.3.1 release in step 1. In step 5, the current image is v1.3.0:

```bash
docker tag subtitle-translator-web:local subtitle-translator-web:previous   # v1.3.0
docker compose exec subtitle-translator python -c "import subtitle_web; print(subtitle_web.__version__)"   # after step 9: 1.3.1
```

Then, in the browser (MacBook):

1. Settings → System shows version 1.3.1 and *Auto Sync* available.
2. Analyze, with the video audio, one movie whose PT-BR subtitle is believed
   correct. Expect *Already approximately synchronized*, or a candidate under
   0.3 s with the warning to check playback.
3. Analyze a subtitle of a different episode with the video audio. It must
   not be offered for applying (*Low-quality*, *Ambiguous* or
   *Insufficient*).
4. Open **Evidence details** on a result: *Beginning · middle · end* names
   each part and states the rule (90 % of its best fit within 0.3 s; the
   three lined up within 0.4 s).
5. Playback acceptance before any real replacement:
   [auto-sync.md](auto-sync.md#playback-acceptance). Download the copy, play
   it with the video at the beginning, middle and end, and apply only a copy
   that is clearly better. Check the last minutes too: a different cut that
   affects only the end of the subtitle is not detected
   ([known limitations](auto-sync.md#known-limitations-when-synchronization-is-unreliable)).

## 14f. Update to v1.4.0 (localized sync verification)

v1.4.0 adds a localized consistency check to Auto Sync's audio method and
review rules for the results it cannot verify
([auto-sync.md](auto-sync.md#localized-consistency-verification-v140)).

- **Baseline**: v1.4.0 is built on the merged and deployed v1.3.1
  ([§14e](#14e-update-to-v131-audio-assessment)), which the product owner
  accepted in playback.
- **Unchanged**: dependencies, database schema (the localized result is
  stored in the existing analysis record), configuration, compose, limits,
  secrets, ports, the sequential job model. No new process, service or model.
- **Behaviour on upgrade**: audio analyses recorded by v1.3.x show
  *Localized verification not performed* and can no longer be applied;
  analyze again. Reference-subtitle analyses are unaffected. Subtitles already
  synchronized are not re-judged, and their backups stay restorable.
- **Resources**: the localized check reuses the decoded speech: about 0.1 s
  per film and at most about 20 MiB of extra allocations; no extra NAS read.
  Under the compose limits, a 130-minute film from the NAS took 26–27 s, as
  with v1.3.1, with the same anonymous memory (about 380 MiB)
  ([auto-sync.md](auto-sync.md#resources-1)).
- **Rollback rehearsal** (disposable copy of the production data): v1.3.1 on
  unprepared v1.4.0 data offered a potential mismatch for replacement and
  ran a review-required plan without its acknowledgment. After
  `prepare-rollback` it offered neither: the restricted results were
  discarded, the open plans expired, the consistent result and the v1.3.x
  analysis stayed available, and no row or backup file was removed. Rolling
  forward to v1.4.0 again worked.

Update procedure: steps 1–5 and 7–11 of [§14d](#14d-update-to-v13-auto-sync),
with the v1.4.0 release in step 1. In step 5, the current image is the
previous release (v1.3.1 once it is deployed):

```bash
docker tag subtitle-translator-web:local subtitle-translator-web:previous   # v1.3.1
docker compose exec subtitle-translator python -c "import subtitle_web; print(subtitle_web.__version__)"   # after step 9: 1.4.0
```

Then, in the browser (MacBook):

1. Settings → System shows version 1.4.0 and *Auto Sync* available.
2. Open the Auto Sync result of an earlier audio analysis: it reads
   *Localized verification not performed*, *Fresh analysis required*, and
   *Apply* is disabled. Download still works.
3. Analyze, with the video audio, a movie whose subtitle is believed
   correct. The result shows the global alignment and, separately,
   *Localized consistency* with a timeline of about 20 sections. Select a
   section with the keyboard (Tab, Enter) and read its details.
4. Analyze a dense-dialogue episode (a sitcom). If it is *ambiguous*, the
   button reads *Review and apply with backup…* and the plan requires the
   individual-review checkbox. Cancel the plan without confirming.
5. In a batch review, results that need individual review cannot be
   selected, and *Select all applicable* leaves them out.
6. Playback acceptance before any real replacement:
   [auto-sync.md](auto-sync.md#reading-the-result). Download the copy, play
   the video from each checkpoint shown and at the beginning, middle and end,
   and apply only a copy that is clearly better.

**Rollback** to `:v1.3.1` (or `:v1.3.0`): no data restore, but one
preparation step. v1.3.x ignores the localized result, so it would treat a
result that v1.4.0 does not offer (potential mismatch) or keeps for
individual review as an ordinary, batch-eligible candidate, and it would
confirm an apply plan without its review acknowledgment. `subtitle-web
prepare-rollback` (v1.4.0) removes both, and it runs while no version is
accepting requests (use `docker compose run` on the stopped service, never
`docker compose exec` into a running one: an analysis finishing after it
would be unrestricted again):

```bash
cd ~/subtitle-translator-stack
# 1. Let Auto Sync apply jobs and analyses finish (Jobs → Active); the command
#    refuses otherwise.
docker compose stop subtitle-translator
# 2. From the v1.4 image, on the stopped data: discards restricted audio
#    candidates (as the Discard action does) and expires unconfirmed Auto Sync
#    apply plans. Prints what it changed; running it again changes nothing.
docker compose run --rm --no-deps subtitle-translator subtitle-web prepare-rollback
# 3. Start the older image (step 18)
ST_IMAGE_TAG=v1.3.1 docker compose up -d --no-build
```

It keeps operations, jobs, backups and their history; applied results stay
applied, and consistent v1.4.0 results stay available. Unapplied audio
candidates recorded by v1.3.x are discarded as well: v1.4 had them as "not
evaluated", and after a rollback v1.3.x would otherwise offer such an older
result again in place of a newer, restricted one. A record that cannot be
read is discarded too. Discarded results can be
analyzed again after the rollback, under v1.3.x rules, so do not apply such a
subtitle without checking it in playback. Subtitles replaced under v1.4.0
stay as they are; each has a verified backup in History. The extra
`localized` data in analysis records and the `review` entry in job
parameters are ignored by v1.3.x. Set `ST_IMAGE_TAG=v1.3.1` in `.env` (or
retag the image as `local`) so later commands keep using it.

On the way up, apply plans and queued apply jobs created by v1.3.x fail
safely per item under v1.4.0 (their audio analyses are *not evaluated*):
confirm or let them finish before upgrading.

## 14g. Advanced Speech Verification (v1.4.1, optional)

v1.4.1 adds an optional speech check of Auto Sync audio results
([auto-sync.md](auto-sync.md#advanced-speech-verification-v141)). Updating to
v1.4.1 **without** enabling it changes nothing visible except a disabled
section in the Auto Sync result: same compose service, limits, secrets and
ports, and one additive table (`speech_verifications`) created on start.

**Enabling it** adds one container, `speech-worker` (compose profile
`speech`), built from `speech/Dockerfile`:

| | |
| --- | --- |
| Program | `whisper-cli` from whisper.cpp **v1.9.6**, commit `96ec4d9823e9d0211944172da35f9f29134af990` (checked at build), CPU only, built for the host (`GGML_NATIVE=ON`, OpenMP, static), plus the stdlib-only `speech/worker.py` |
| Model | `ggml-base.bin` (whisper.cpp conversion of OpenAI Whisper *base*, multilingual, F16), 147,951,465 bytes, SHA-256 `60ed5bc3dd14eea856493d334349b405782ddcaf0028d4b5df4088345fba2efe` (Hugging Face `ggerganov/whisper.cpp` revision `5359861c739e955e79d9a303bcbc70fb988958b1`; SHA-1 `465707469ff3a37a2b9b8d8f89f2f99de7299dac` as in whisper.cpp `models/README.md`). Outside Git and outside the image; verified in full by the worker at start, which refuses to run otherwise |
| Licences | whisper.cpp: MIT (its `LICENSE` is in the image at `/opt/whisper/LICENSE`). Whisper model weights: MIT (OpenAI). Python standard library only in the worker |
| Isolation | `network_mode: none`, read-only root, all capabilities dropped, `no-new-privileges`, uid 1000, no secrets, no `.env`, no Docker socket, no media library, no database. Mounts: the model folder read-only, and `data/speech-spool` (the only shared folder). It runs as the application's uid (both write the spool), so the application treats the spool as hostile: it prepares samples in `data/speech-spool.staging`, which the worker cannot see, and reaches everything in the spool without following symlinks |
| Limits | 2 CPUs, 768 MiB memory and no swap (`memswap_limit`), 64 processes, 16 MiB `/tmp`; per sample 90 s, per verification, cutting included, `ST_SPEECH_TIMEOUT_SECONDS` (300 s); output files ≤ 4 MiB, no core dumps |
| Application | unchanged limits (1 GiB, 2 CPUs). It cuts the six samples itself and talks to the worker only through files in the spool |

Measured resources (ARM64, compose limits): about 33 s per verification
(1.3 s cutting, 30–32 s recognition), about 60 s of CPU, a worker memory peak
of 412–421 MiB, about 65 MiB read from the NAS, cancellation in about 0.5 s;
the idle worker uses about 23 MiB
([auto-sync.md](auto-sync.md#resources-arm64-mac-mini-2026-12-06)).

Procedure (after the v1.4.1 update itself, steps 1–5 and 7–11 of
[§14d](#14d-update-to-v13-auto-sync), with `:previous` = v1.4.0):

```bash
cd ~/subtitle-translator-stack
# 1. Model, outside Git, verified (size, SHA-256, SHA-1), read-only. Once.
~/subtitle-translator-web/speech/provision-model.sh ./models
# 2. Spool folder, owned by the application's uid, private
install -d -m 700 data/speech-spool
# 3. Configuration (.env)
#    ST_SPEECH_ENABLED=true
#    ST_SPEECH_MODELS_HOST_PATH=./models
# 4. Build the worker image and start both services
docker compose --profile speech build speech-worker
docker compose --profile speech up -d
# 5. Health: "healthy", and the application reports it available
docker compose --profile speech ps
docker compose exec subtitle-translator python -c "from pathlib import Path; \
from subtitle_web.speech.runtime import SpeechRuntime; \
print(SpeechRuntime(Path('/app/data/speech-spool')).status()['available'])"   # True
docker inspect -f '{{.HostConfig.NetworkMode}} {{.HostConfig.ReadonlyRootfs}}' subtitle-translator-speech   # none true
```

Later `docker compose` commands need `--profile speech` to include the
worker (or set `COMPOSE_PROFILES=speech` in `.env`). Model provisioning
needs network once, on the host, by hand; `--from FILE` copies an already
downloaded file instead. Nothing downloads anything during a job.

In the browser: Settings → System shows 1.4.1; an Auto Sync audio result of
an English subtitle shows *Advanced speech verification* with **Run
advanced verification**; run it on a subtitle believed correct and read the
result (*Supported by sampled dialogue* or *Insufficient evidence*). A
replacement is offered exactly as before.

**Disabling it**: `ST_SPEECH_ENABLED=false`, then
`docker compose up -d` and `docker compose --profile speech stop
speech-worker`. Recorded mismatches keep blocking their versions.

**Rollback to v1.4.0**: v1.4.0 ignores `speech_verifications`, and it
already refuses blocked analyses (status `blocked`; it offers replacement
only for `finished` ones). `subtitle-web prepare-rollback` (v1.4.1) still
runs first: it refuses while an Auto Sync apply job or a speech
verification is unfinished (or an analysis is still pending or running),
discards blocked analyses and finished ones whose candidate has a recorded
speech mismatch (deleting their synchronized copies, as Discard does),
discards the localized-restricted ones a rollback to v1.3.x needs gone
(v1.4.0 would still have offered those needing individual review: analyze
them again after the rollback), and expires unconfirmed Auto Sync apply
plans. The mismatch records are kept:

```bash
cd ~/subtitle-translator-stack
# 1. Jobs → Active: no Auto Sync apply job or speech verification
docker compose --profile speech stop speech-worker subtitle-translator
docker compose run --rm --no-deps subtitle-translator subtitle-web prepare-rollback
ST_IMAGE_TAG=v1.4.0 docker compose up -d --no-build subtitle-translator
```

Rehearsed on copies (2026-12-06; v1.4.0 code from the release commit,
synthetic clip, stand-in recognizer):

| Data | v1.4.0 offers |
| --- | --- |
| v1.4.1 data, **not** prepared | nothing blocked: blocked results are not applicable, a plan made before the verification fails at confirmation ("The analysis is blocked"), the subtitle is unchanged; a supported result applies as before |
| same, then a new analysis under v1.4.0 | that new analysis **is** applicable (v1.4.0 has no speech rule); v1.4.1 blocks it again after a roll-forward |
| v1.4.1 data after `prepare-rollback` | nothing blocked or with a recorded mismatch (discarded, copies deleted, including an analysis v1.4.0 had made of the blocked subtitle), open plans refused as expired; a supported, consistent result stays available; a second run changes nothing |
| prepared data, rolled forward to v1.4.1 | a new analysis of the same subtitle, video and correction is blocked again (the record was kept) |

Repeated before the release on a copy of the production data (2026-12-06,
release-candidate images, local copies of real media): v1.4.0 judged the 63
existing results exactly as v1.4.1 did and refused the blocked candidate
(also through a plan made before the mismatch); `prepare-rollback` refused
while a verification was interrupted, then discarded 22 restricted results
and expired 2 plans, a second run changed nothing; jobs, operations and the
21 subtitle backups (rows and files) were unchanged; rolling forward
blocked the same version again.

So after a rollback to v1.4.0, analyze a subtitle that had a speech mismatch
again only to look at it: v1.4.0 would offer the new result.

**Production (2026-12-06)**: v1.4.1 was deployed first with speech
disabled, then enabled with steps 1–5 above: the model copied with `--from`
from an earlier verified download (same SHA-256), `.env` backed up before
the two lines were added, the worker image built from the release commit.
`COMPOSE_PROFILES` is not set, so production `docker compose` commands need
`--profile speech`. Accepted by the product owner on 2026-12-07 and kept
enabled. Keep the rollback images (`:v1.4.0`, `:v1.3.1`), the model,
`data/speech-spool` and the backups in `backups/`.

Rolling back to v1.3.x from v1.4.1 is the same command, then the v1.3.x
image ([§14f](#14f-update-to-v140-localized-sync-verification)). The model,
`data/speech-spool`, `data/speech-spool.staging` and the worker image can be removed after a rollback;
nothing else uses them.

## 14h. Update to v1.5.0 (language verification and deletion)

Same compose file, limits, secrets and ports; one additive table
(`subtitle_verifications`), created on start. Update with the steps of
[§14d](#14d-update-to-v13-auto-sync), with `:previous` = v1.4.1. The speech worker is
unchanged: build only the application (`docker compose build subtitle-translator`, then
`docker compose up -d --no-deps subtitle-translator`) and leave the worker running.

**Validation on the Mac Mini before the release** (completed 2026-12-15, results below).
Nothing touches the running stack,
the production data or the media: the candidate has its own tag, the containers have no
network, and only a new, empty scratch folder of the share is mounted, *as* the NAS
mount point, so no real media is visible to them. `tests/release_validation.py` creates
its fixtures in a uniquely named folder there and removes only that folder.

```bash
# The PR branch, in its own checkout
git clone --branch feat/subtitle-language-verification-and-deletion \
  https://github.com/fecosta/subtitle-translator-web.git ~/st-candidate
cd ~/st-candidate && docker build -t subtitle-translator-web:rc-v1.5.0 . && uname -m   # aarch64
free -h; swapon --show; cat /proc/pressure/memory                  # before
SCRATCH=/mnt/nas/data/st-validation-scratch                        # must not exist yet
SOURCE=$(findmnt -nro SOURCE -t cifs /mnt/nas/data); echo "$SOURCE"   # //<nas-ip>/<share>
mkdir "$SCRATCH"
run() { docker run --rm --init --network none --user 1000:1000 --cpus 2 --memory 1g \
  --pids-limit 256 --read-only --cap-drop ALL --security-opt no-new-privileges:true \
  --tmpfs /tmp:size=64m,mode=1777 --tmpfs /app/data:uid=1000,gid=1000 \
  -v "$SCRATCH":/mnt/nas/data -v "$PWD/tests":/validation:ro \
  -e ST_NAS_MOUNT_POINT=/mnt/nas/data -e ST_NAS_EXPECTED_FSTYPE=cifs \
  -e ST_NAS_EXPECTED_SOURCE="$SOURCE" subtitle-translator-web:rc-v1.5.0 \
  python /validation/release_validation.py "$1"; }
run detector     # model offline, languages, time per file, peak memory: "0 failed"
run storage      # plan, backup, delete, restore, recovery, wrong identity: "0 failed"
rmdir "$SCRATCH"                                                   # fails if anything is left
free -h; cat /proc/pressure/memory                                 # after
# Known Auto Sync failure: the same test on the release and on the candidate
for rev in f7f89d0 HEAD; do git worktree add -f "/tmp/st-$rev" "$rev" && (cd "/tmp/st-$rev" && \
  uv run --all-extras --all-groups pytest -q tests/test_autosync_engine.py -k sparse_surround); done
```

If the source printed for the bind differs from `findmnt` (the `storage` run then says
"is mounted from …, expected …"), stop: that is the identity check working.

Results (2026-12-15, commit `cfe1176`, image `:rc-v1.5.0` = `18ef87ac808b`):

| Check | Result |
| --- | --- |
| ARM64 image build | passed |
| `run detector`, offline | 9 passed, 0 failed; first detection 320 ms, model load included; 1,200-cue file 16 ms (median); container peak 208 MiB |
| `run storage` on the CIFS share | 24 passed, 0 failed; verified backup, byte-identical restore, interrupted deletion recovered, wrong NAS identity refused; container peak 433 MiB of the unchanged 1 GiB |
| Auto Sync `sparse_surround` | 3 of 3 on the release (`f7f89d0`) and on the candidate, same residuals (10 / 10 / 130 ms, tolerance 250 ms). The failure seen on x86_64 (320 ms, both revisions) does not reproduce on this host |
| Production during the validation | no restart, no OOM |

Only these Auto Sync cases were run natively, not the full test suite.

**Production (2026-12-15)**: deployed from merge commit `f508e50` as `:v1.5.0`
(`7b851932eeee`); only the application container was recreated. Checks and backup:
[release record](implementation-checklist.md#v150-release-2026-12-15). Keep `:v1.4.1`,
the backups in `backups/` and `data/subtitle-backups/`.

**Rollback to v1.4.1.** v1.4.1 cannot run or recover a deletion: it fails such a job with
*Unknown job type* and changes nothing in the library. Settle them first, in this order:

1. Jobs → Active and Interrupted: let every *Delete subtitle* job finish, **Resume** it, or
   cancel it. A cancelled one whose removal had started is listed as *recovery needed*:
   compare the file with its backup.
2. Stop the application and run `subtitle-web prepare-rollback` **from the v1.5.0 image**
   (commands below). It refuses
   (exit code 3) while a deletion is unfinished: never bypass this, go back to step 1.
3. Only when it succeeded, start `:v1.4.1`, with the speech worker and the existing
   `.env` (`ST_SPEECH_ENABLED=true`), and check that both services are healthy.

```bash
cd ~/subtitle-translator-stack
docker compose --profile speech stop speech-worker subtitle-translator
ST_IMAGE_TAG=v1.5.0 docker compose run --rm --no-deps subtitle-translator \
  subtitle-web prepare-rollback && \
  ST_IMAGE_TAG=v1.4.1 docker compose --profile speech up -d --no-build
docker compose --profile speech ps && curl -s http://127.0.0.1:8095/healthz
```

`ST_IMAGE_TAG` also selects the worker image; `subtitle-translator-speech:v1.4.1` is the
one already in use. Set `ST_IMAGE_TAG=v1.4.1` in `.env` if the rollback is to last. Keep
every archive in `backups/` and everything in `data/subtitle-backups/`. No data restore is
needed. **The rollback does not bring deleted subtitles back**: their backups stay in
History and each one can be restored there, also from v1.4.1.

Rehearsal on a **copy** of the production data (no media and no network, so
no job can run). The counts must not change from one image to the next, except that the
first start adds `subtitle_verifications`:

```bash
mkdir -p ~/st-rollback-copy/data                  # then extract a new step 15 archive there
for tag in rc-v1.5.0 v1.4.1 rc-v1.5.0; do
  docker run -d --name st-rollback --network none --user 1000:1000 --memory 1g --cpus 2 \
    --read-only --tmpfs /tmp:size=64m,mode=1777 -v ~/st-rollback-copy/data:/app/data \
    subtitle-translator-web:$tag && sleep 15
  docker exec st-rollback python -c "import sqlite3, urllib.request as u; \
print('$tag', u.urlopen('http://127.0.0.1:8095/healthz').status); \
c = sqlite3.connect('/app/data/app.db'); \
[print(t, c.execute(f'SELECT COUNT(*) FROM {t}').fetchone()[0]) for t in ('jobs', \
'sync_analyses', 'speech_verifications', 'subtitle_operations', 'subtitle_backups')]"
  docker rm -f st-rollback
done
```

Done on 2026-12-15 on the Mac Mini with a fresh production backup: `:rc-v1.5.0`,
`prepare-rollback`, `:v1.4.1`, then `:rc-v1.5.0` again. Every image started healthy, the
database integrity check passed, and these counts were the same at every step. They
describe that snapshot, not the current production database:

| Jobs | Auto Sync analyses | Speech verifications | Subtitle operations | Subtitle backups (records / files) | Plans |
| --- | --- | --- | --- | --- | --- |
| 168 | 162 | 4 | 39 | 39 / 39 | 223, none open |

- **Expected change**: `prepare-rollback` discarded the one finished analysis whose
  localized check was *ambiguous* (finished 5 → 4, discarded 6 → 7). The record stays; it
  remains discarded after a roll-forward, so analyze that subtitle again if needed.
- It refused, as it must, when unfinished deletion jobs were added to the copy.
- **Not exercised**: `subtitle-web backup` does not include `sync-results/`, so the copy had
  no synchronized files and the physical removal of the discarded one was not tested.

Rehearsed before that on synthetic data with images of both revisions (2026-12-15,
x86_64): the upgrade left jobs, operations, backups, analyses and
speech records unchanged; a translation plan made by v1.4.1 for a wrong-language source
sent nothing; v1.4.1 started on the upgraded data, executed none of the queued, interrupted
or only planned deletions (also without step 1), and restored a deleted subtitle byte for
byte; after rolling forward an explicit **Retry** settled each one. A retry after a rollback
may add a second backup of the same subtitle.

## 15. Back up application data

`subtitle-web backup` takes a consistent online snapshot: it uses the SQLite
backup API and includes checkpoints, outputs, uploads and (v1.1) the subtitle
backups in `subtitle-backups/`. Secrets are not included; keep a separate copy
of `secrets/`.

```bash
cd ~/subtitle-translator-stack
docker compose exec subtitle-translator subtitle-web backup /app/data/backups-tmp
mv data/backups-tmp/*.tar.gz backups/ && ls -lh backups/
```

## 16. Restore application data

```bash
cd ~/subtitle-translator-stack
docker compose stop
mv data "data.before-restore.$(date +%Y%m%d-%H%M%S)"
mkdir -m 700 data
tar -xzf backups/subtitle-translator-data-YYYYMMDD-HHMMSS.tar.gz -C data
docker compose up -d
```

Jobs that were running when the backup was taken come back as `interrupted`.

## 17. Recover interrupted jobs

Open **Jobs → Interrupted**, open the job and press **Resume**. Translation
continues from the CLI checkpoint. If the job shows **Uncertain paid work**, an
OpenAI request was in flight when the app stopped. It may have been billed
without its result being saved, so resuming asks you to acknowledge that the
work may be repeated. Nothing ever resumes automatically, including after a
reboot.

## 18. Roll back a failed update

```bash
cd ~/subtitle-translator-stack
ST_IMAGE_TAG=previous docker compose up -d --no-build
```

From the current release (v1.5.0), `:previous` = `:v1.4.1`; follow the
procedure in [§14h](#14h-update-to-v150-language-verification-and-deletion)
instead of the command above (settle unfinished deletions, stop both
services, `prepare-rollback` from v1.5.0, then start `:v1.4.1`). The image of each release is listed in the
[release record](implementation-checklist.md#production-release-record).

If the new version changed the database, also restore the backup taken before
the update (step 16).

Rolling back from **v1.4** to v1.3.x needs no restore, but run
`subtitle-web prepare-rollback` first ([§14f](#14f-update-to-v140-localized-sync-verification)).
The same holds from **v1.4.1** to v1.4.0 ([§14g](#14g-advanced-speech-verification-v141-optional))
and from **v1.5.0** to v1.4.1, after settling unfinished deletions
([§14h](#14h-update-to-v150-language-verification-and-deletion)).

Rolling back from **v1.3** needs no restore: v1.2 opens the upgraded
database and ignores `sync_analyses` and the two new nullable columns
(tested with the v1.2 image, see the v1.3 report). Let Auto Sync jobs finish
first: v1.2 cannot run them, so a pending one would fail with *Unknown job
type*. Rolling back the application does **not** undo subtitle changes:
subtitles already synchronized stay on the NAS, synchronized, as ordinary
files. To undo one, restore its backup (from the v1.3 or v1.2 History tab).
Their backups stay in `data/subtitle-backups/` and can still be restored from
the v1.2 History tab. The reason reads "before Auto Sync"; v1.2 labels the
operation itself *Restore* because it knows only timing and restore
operations. Old Auto Sync jobs are listed with their raw type
(`sync_analyze`, `sync_apply`). Delete `data/sync-results/` only if you will
not return to v1.3. Unset any `ST_SYNC_*` variables added to `.env`; v1.2
ignores them anyway.

Rolling back from **v1.2** needs no restore: it makes no database, settings or
compose changes (step 14c), so `:previous` (v1.1) runs on the same data.

Rolling back from **v1.1** needs no restore: v1.0 opens the upgraded database
and ignores the new tables (tested). Subtitle backups stay in
`data/subtitle-backups/`, and downloaded or time-adjusted subtitles stay on
the NAS as ordinary files. Without v1.1 they cannot be restored from the UI,
but they can be copied by hand. The v1.0 image runs with the v1.1
`docker-compose.yml` (it ignores the OpenSubtitles variables and secrets);
keep the two secret files in place, because Compose requires them to exist. The effective-coverage upgrade only adds columns, which
older versions ignore, so it does not need a restore. Rolling it back restores
the previous translation eligibility, including its blind spot for embedded
PT-BR tracks, so check plans by hand while on that version. After that, set
`ST_IMAGE_TAG=previous` in `.env`, or retag the image as `local`, so later
commands keep using it.

## 19. Stop without affecting other services

```bash
cd ~/subtitle-translator-stack
docker compose stop          # keep the container
docker compose down          # remove the container; data/ and secrets/ stay
```

With speech verification enabled, use `docker compose --profile speech
stop` (or `down`) so the `speech-worker` container stops too.

Run these only in `~/subtitle-translator-stack`. Do not use
`docker system prune` or `docker compose down` in other stack directories.

## NAS outages and recovery

- **NAS down while the app runs:** NAS work stops with a clear message. Running
  jobs stop at the next safe point with their checkpoints kept, and the last
  inventory stays visible marked as stale. The UI and job history remain
  available.
- **NAS down at boot:** the container still starts (it binds the automount
  point). The app reports the NAS as unavailable. Because the bind uses
  `rslave`, the CIFS mount becomes visible to the container once the host
  mounts it. Press **Settings → NAS storage → Verify now**.
- **NAS remounted on the host while the container runs** (for example by
  `homelab-nas-recovery.service`): the container's view of the share no longer
  matches the host. The app fails closed with "not a mount point", "mismatch"
  or "stale bind mount". The existing recovery services do not restart this
  container, so after the host NAS is healthy again run:

  ```bash
  findmnt -T /mnt/nas/data                        # cifs //<nas-ip>/<share>
  cd ~/subtitle-translator-stack && docker compose restart
  docker compose run --rm --no-deps subtitle-translator subtitle-web check-storage
  ```

  Then resume any interrupted jobs (step 17). Optionally, you can add
  `subtitle-translator` to the container list in
  `/usr/local/sbin/homelab-nas-recovery.sh` yourself. The app never changes
  that script, `/etc/fstab`, the automount, or the NAS.

## Network exposure and firewall

- The container publishes `0.0.0.0:8095` over IPv4 only, the same pattern as
  Jellyfin and the ARR stack. It is reachable from the LAN and the tailnet. The
  host has no public IPv6, and port forwarding on the router is not used.
- Docker-published ports are handled by Docker's own firewall rules, not by
  firewalld zones. The app therefore adds its own checks: the client must be
  in `ST_TRUSTED_NETWORKS` and the Host header in `ST_ALLOWED_HOSTS`. A login
  is required for everything except `/healthz`.
- No firewall changes are needed or made, so there is nothing to roll back.
  For tailnet-only access, set `ST_BIND_ADDRESS=<tailscale-ip>` in `.env` and
  run `docker compose up -d`. LAN access then stops.
- Do not enable Tailscale Funnel or a public reverse proxy for this app.

## SELinux and permissions

- docker-ce on this host does not apply container SELinux labels. That is why
  the existing stacks mount `/mnt/nas/data` without `:z`, and this stack does
  the same. **Never** add `:z`/`:Z` (relabel) to the NAS mount, because it
  would relabel storage shared with other containers.
- If container labelling is ever enabled in Docker, add `selinux: Z` only to
  the `data` bind in `docker-compose.yml`.
- The app runs as uid/gid 1000, matching the CIFS `uid=1000,gid=1000` options.
  No ownership or permissions on the NAS need to change. New subtitles are
  created with the share's `file_mode=0775`.

## Deployment acceptance checklist

Run after deploying; mark each item.

- [ ] Opens from the MacBook on the LAN: http://<lan-ip>:8095
- [ ] Opens via the Tailscale name: http://<host>:8095
- [ ] Opens via Tailscale from another network (phone hotspot)
- [ ] Administrator login works; a wrong password is rejected
- [ ] Dashboard, Library, Translate, Jobs and Settings all load
- [ ] Library scan completes; counts match expectations
- [ ] Coverage spot-check: a few movies/episodes match what is on disk
- [ ] A small test translation shows progress (use a short SRT, see below)
- [ ] The translated subtitle downloads
- [ ] Closing the browser mid-job does not stop the job
- [ ] Reopening the page shows the same job; no duplicate is created
- [ ] `docker compose restart` keeps jobs, history and settings
- [ ] NAS outage blocks writes (only if an outage is authorized; otherwise
      confirm the fail-closed message by checking with a wrong
      `ST_NAS_EXPECTED_SOURCE` via `check-storage`, as in step 7)
- [ ] NAS recovery follows the procedure above
- [ ] An interrupted paid job does not resume on its own after a restart
- [ ] Jellyfin, the ARR stack, Nextcloud and Glance still work
- [ ] A client outside the LAN/tailnet cannot connect (e.g. phone on mobile
      data without Tailscale)
- [ ] Nothing is publicly reachable (no Funnel, no port forward)
- [ ] v1.1: season filter lists the seasons of a show; filters survive reload
- [ ] v1.1: a batch plan shows the scope and count it will act on
- [ ] v1.1: timing preview and *Download adjusted copy* work without changing
      the file
- [ ] v1.1: Settings shows OpenSubtitles status without any credential
- [ ] v1.1 (authorized only): Test connection reports the allowance
- [ ] v1.3: Settings → System shows Auto Sync *Available* (FFsubsync 0.5.1)
- [ ] v1.3: an Auto Sync analysis of one known-mistimed subtitle shows a
      plausible offset, and its downloaded copy plays in sync (library
      unchanged)
- [ ] v1.3 (authorized only): Apply with backup, History shows the verified
      backup, Restore brings back the original
- [ ] v1.3: a subtitle for a different episode is not offered for applying

Smoke-test translation: upload a 2–3 line SRT on **Translate → Upload SRT**
with **Download only**. Real translation spends real (tiny) OpenAI credit and
needs your explicit go-ahead. Writing into the real library needs separate
authorization.
