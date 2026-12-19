# Shared Caddy (`ini-proxy`) + Separate `ini-prod` and `ini-staging` Stacks

Runs production (`ini-prod`) and staging (`ini-staging`) as separate Compose
projects behind shared Caddy (`ini-proxy`) on one Ubuntu 24.04 Nanode
(**1 vCPU, 1 GB RAM, 25 GB SSD**). See the root [README.md](../../README.md)
for legacy SQLite/media discovery and Resend domain setup.

## Host layout and network isolation

- `/srv/ini/proxy/`: `compose.yaml`, `Caddyfile`, `.env` (`0600`). Owns ports
  `80`/`443`, `ini_prod_proxy` (`172.30.251.0/28`, Caddy `172.30.251.2`,
  egress enabled for ACME and Resend), and `ini_staging_proxy`
  (`172.30.252.0/28`, `internal: true`, Caddy `172.30.252.2`, zero egress).
- `/srv/ini/{prod,staging}/`: `.env` (`0600`), `backups/`, `releases/`,
  `current -> releases/<last-verified>` (last verified release symlink), `state/`
  (`db.sqlite3`, `staticfiles/`).
- Production serves `https://www.iniservices.com` and permanently redirects
  `https://iniservices.com` -> `https://www.iniservices.com{uri}` (matching
  live). Staging enforces `basic_auth` (`header_up -Authorization`),
  `X-Robots-Tag: noindex, nofollow`, and `DJANGO_DISABLE_CONTACT_EMAIL=1`.

## Bootstrap on the 1 GB Nanode

1. Configure a 2 GB swapfile (`vm.swappiness=10`) and firewall TCP `22`, `80`,
   `443` (IPv4 + IPv6). Measure actual peak memory (`free -m`, `swapon --show`)
   during the first staging build—if peak RAM/swap is tight, build off-host or
   load images via `docker save | ssh docker load`.
2. Create directories owned by the non-root deploy user (`APP_UID`/`APP_GID`):

```sh
sudo install -d -m 0755 -o "$(id -u)" -g "$(id -g)" \
  /srv/ini /srv/ini/proxy \
  /srv/ini/prod /srv/ini/prod/releases /srv/ini/prod/state /srv/ini/prod/state/staticfiles \
  /srv/ini/staging /srv/ini/staging/releases /srv/ini/staging/state /srv/ini/staging/state/staticfiles
sudo install -d -m 0700 -o "$(id -u)" -g "$(id -g)" \
  /srv/ini/prod/backups /srv/ini/staging/backups
```

3. Copy `deploy/proxy/{compose.yaml,Caddyfile}` to `/srv/ini/proxy/`. Create
   `0600` env files from `deploy/proxy/.env.example`, `.env.staging.example`,
   and `.env.prod.example` (distinct `DJANGO_SECRET_KEY` per env; bcrypt hash
   in single quotes for `STAGING_PASSWORD_HASH`; never put `RESEND_API_KEY` in
   staging).
4. Start `ini-proxy` once:

```sh
cd /srv/ini/proxy && docker compose --project-name ini-proxy --env-file /srv/ini/proxy/.env up -d
```

## Deploying and resource retention

```sh
bash deploy/deploy-compose.sh staging <ssh-target>
bash deploy/deploy-compose.sh prod <ssh-target>
```

`update-compose.sh` serializes host builds (`/srv/ini/.build.lock`), reuses
`ini-web:<12-char-sha>` across `staging -> prod`, verifies the writer stopped
before taking a `sqlite3` `.backup()`, migrates, collects static files, starts
`web`, verifies through Caddy HTTPS (set `INI_SKIP_PUBLIC_TLS=1` only for the
initial pre-DNS cutover deploy), and advances `current` last. For staging,
also verify an authenticated request from your workstation.

**25 GB disk retention**: Compose caps container logs (`10m` x 3). Periodically
prune old `releases/`, `backups/`, unused `ini-web:*` images (keeping active
`current` and previous release tags for both envs), and `docker builder prune`.

## Cutover and lead-preserving rollback

1. **Pre-cutover baseline**: lower TTL (`iniservices.com` + `www.iniservices.com`
   `A`+`AAAA`) to `300s` >=24h prior. Stop writes on the old Linode (stop Apache),
   take a consistent SQLite `.backup()` and offline legacy `media/` archive,
   transfer `db.sqlite3` to `/srv/ini/prod/state/db.sqlite3`, and record the
   cutover baseline (`SELECT COALESCE(MAX(id), 0) FROM ini_app_testimonial;`,
   `ContactSubmission` baseline = `0`).
2. **Cutover**: deploy `ini-prod` (`INI_SKIP_PUBLIC_TLS=1 bash deploy/deploy-compose.sh prod <ssh-target>` on first pre-DNS deploy), flip apex + `www` `A` and `AAAA` to the Nanode, and verify HTTPS
   (IPv4 + IPv6), canonical redirect, static files, and an authorized Resend test.
3. **Rollback to the old Linode (preserving new leads)**:
   - Hold the prod deploy lock while stopping `ini-prod` `web` (independent of
     `current`), confirming zero running writers (so Caddy returns `502` during
     DNS propagation instead of accepting writes), and taking a private
     timestamped SQLite snapshot and CSV lead export:

```sh
flock /srv/ini/prod/deploy.lock bash -euo pipefail -c '
  umask 077
  ts=$(date -u +%Y%m%dT%H%M%SZ)
  snap="/srv/ini/prod/backups/db.rollback.${ts}.sqlite3"
  csv="/srv/ini/prod/backups/post-cutover-leads.${ts}.csv"
  ids=$(docker ps -q --filter label=com.docker.compose.project=ini-prod --filter label=com.docker.compose.service=web)
  [ -z "$ids" ] || docker stop $ids
  ids=$(docker ps -q --filter label=com.docker.compose.project=ini-prod --filter label=com.docker.compose.service=web)
  test -z "$ids"
  python3 - "$snap" <<'\''PY'\''
import sqlite3, sys
from contextlib import closing
with closing(sqlite3.connect("/srv/ini/prod/state/db.sqlite3")) as src, closing(sqlite3.connect(sys.argv[1])) as dst:
    src.backup(dst)
PY
  sqlite3 -header -csv "$snap" \
    "SELECT id, name, email, message, created_at FROM ini_app_contactsubmission WHERE id > 0 ORDER BY id;" \
    > "$csv"
  printf "Saved %s and %s\n" "$snap" "$csv"
'
```

   - Copy the printed `post-cutover-leads.<ts>.csv` and `db.rollback.<ts>.sqlite3`
     files to your local workstation (`scp`), verify non-empty/row count locally,
     and reconcile any leads not already delivered via Resend (legacy Django 3.0
     has no `ContactSubmission` table).
   - Start Apache on the old Linode and revert `iniservices.com` + `www.iniservices.com`
     `A`+`AAAA` records.
4. **Same-host release rollback**: if a deploy fails **before** `up -d` (no live
   writes), restore the printed predeploy backup via `sqlite3 .backup()`, run
   `collectstatic` and `up -d --no-build` from `$previous_release` with
   `APP_IMAGE_TAG=$(cut -c1-12 "$previous_release/revision")`. If traffic already
   hit the new release, stop `web`, snapshot live `db.sqlite3`, and export new
   `ContactSubmission` rows before restoring.
