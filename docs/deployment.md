# Deployment runbook — Mac Mini homelab

Status: **deployment ready, not deployed.** Everything below was prepared and
tested in isolation (image build on the Mac Mini, a container on disposable
fixtures, a read-only NAS identity check). Nothing has been started on port
8095, and Glance, the NAS and the other stacks have not been touched.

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

## 15. Back up application data

`subtitle-web backup` takes a consistent online snapshot: it uses the SQLite
backup API and includes checkpoints, outputs and uploads. Secrets are not
included; keep a separate copy of `secrets/`.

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

If the new version changed the database, also restore the backup taken before
the update (step 16). The effective-coverage upgrade only adds columns, which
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

Smoke-test translation: upload a 2–3 line SRT on **Translate → Upload SRT**
with **Download only**. Real translation spends real (tiny) OpenAI credit and
needs your explicit go-ahead. Writing into the real library needs separate
authorization.
