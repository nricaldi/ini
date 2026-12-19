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
- `/srv/ini/{prod,staging}/`: `.env` (`0600`), `backups/` (`0700`), `releases/`,
  `current -> releases/<last-verified>` (last verified release symlink),
  `previous -> releases/<prior-verified>`, `verified-digests`, and `state/`
  (`db.sqlite3`, `staticfiles/`).
- `/srv/ini/compose/`: root-owned (`0755`, files `0644`) host-managed Compose
  files (`compose.yaml`, `compose.prod.yaml`, `compose.staging.yaml`) used by
  `/usr/local/sbin/ini-deploy`.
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
4. **Same-host release rollback**:
   - **Schema-compatible rollback** (normal case): deploy the previous verified
     digest from `/srv/ini/<env>/verified-digests` via `ini-deploy`. Because
     `ini-deploy` never overwrites `db.sqlite3`, any leads collected after
     cutover are preserved in place.
   - **Pre-`migrate` failure**: if a deploy fails during writer stop or backup
     (before `migrate`), `ini-deploy` automatically attempts to restart the
     previous verified image because `db.sqlite3` is untouched.
   - **Post-`migrate` / incompatible-schema rollback**: see the
     [Incompatible-rollback lead reconciliation runbook](#incompatible-rollback-lead-reconciliation-runbook)
     below. Never overwrite `db.sqlite3` without exporting new leads first.

## Image-pinned host deployment (`ini-deploy`)

Production and staging deployments pull immutable GHCR digest references
(`ghcr.io/nricaldi/ini@sha256:...`) through a restricted root-owned script
(`/usr/local/sbin/ini-deploy`) invoked via SSH forced commands from unprivileged
service accounts. `deploy/deploy-compose.sh` and `deploy/update-compose.sh`
remain intact as a break-glass fallback.

### 1. Unprivileged deploy accounts (not in `docker`)

Create separate locked accounts for staging and prod. Do **not** add either
account to the `docker` or `sudo` groups:

```sh
sudo useradd --system --create-home --shell /usr/sbin/nologin ini-deploy-staging
sudo useradd --system --create-home --shell /usr/sbin/nologin ini-deploy-prod
```

### 2. Root-owned scripts, wrappers, and host-managed Compose files

Install `deploy/ini-deploy.sh` and host-managed Compose files as `root:root`:

```sh
sudo install -d -m 0755 -o root -g root /srv/ini/compose
sudo install -m 0644 -o root -g root \
  compose.yaml compose.prod.yaml compose.staging.yaml /srv/ini/compose/
sudo install -m 0755 -o root -g root deploy/ini-deploy.sh /usr/local/sbin/ini-deploy
```

Create minimal root-owned wrappers so each SSH account can only deploy its own
environment and passes `SSH_ORIGINAL_COMMAND` verbatim without shell expansion:

```sh
sudo tee /usr/local/sbin/ini-deploy-staging >/dev/null <<'SH'
#!/usr/bin/env bash
set -euo pipefail
exec sudo -n /usr/local/sbin/ini-deploy staging -- "${SSH_ORIGINAL_COMMAND:-}"
SH

sudo tee /usr/local/sbin/ini-deploy-prod >/dev/null <<'SH'
#!/usr/bin/env bash
set -euo pipefail
exec sudo -n /usr/local/sbin/ini-deploy prod -- "${SSH_ORIGINAL_COMMAND:-}"
SH

sudo chmod 0755 /usr/local/sbin/ini-deploy-staging /usr/local/sbin/ini-deploy-prod
sudo chown root:root /usr/local/sbin/ini-deploy-staging /usr/local/sbin/ini-deploy-prod
```

### 3. Minimal `sudoers` rule

Install `/etc/sudoers.d/ini-deploy` (`0440`, validated with `visudo -c`).
`env_reset` ensures unprivileged callers cannot inject `INI_*`, `DOCKER_*`, or
`COMPOSE_*` environment overrides:

```sudoers
Defaults:ini-deploy-staging env_reset, secure_path="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
Defaults:ini-deploy-prod    env_reset, secure_path="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

ini-deploy-staging ALL=(root) NOPASSWD: /usr/local/sbin/ini-deploy staging -- *
ini-deploy-prod    ALL=(root) NOPASSWD: /usr/local/sbin/ini-deploy prod -- *
```

### 4. Root-owned SSH `authorized_keys` and `sshd_config.d`

Store deploy keys under `/etc/ssh/authorized_keys/%u` owned by `root:root`
(`0644` files inside a `0755` directory) so the deploy accounts cannot modify
their own authorized keys or remove the forced `command=` restriction:

```sh
sudo install -d -m 0755 -o root -g root /etc/ssh/authorized_keys
```

Example `/etc/ssh/authorized_keys/ini-deploy-staging` (repeat for
`ini-deploy-prod` with `/usr/local/sbin/ini-deploy-prod` and its own key):

```text
command="/usr/local/sbin/ini-deploy-staging",restrict ssh-ed25519 AAAA... ini-deploy-staging
```

Configure `/etc/ssh/sshd_config.d/ini-deploy.conf` and reload `sshd` after
`sudo sshd -t`:

```sshdconfig
Match User ini-deploy-staging,ini-deploy-prod
    AuthorizedKeysFile /etc/ssh/authorized_keys/%u
    PasswordAuthentication no
    KbdInteractiveAuthentication no
    AllowAgentForwarding no
    AllowTcpForwarding no
    PermitTunnel no
    PermitTTY no
    X11Forwarding no
```

### 5. First-deploy bootstrap behavior

When deploying an environment for the first time (no `/srv/ini/<env>/current`
symlink and no existing `state/db.sqlite3`):

- `ini-deploy` sees no running `web` container and no non-empty `db.sqlite3`,
  records `BACKUP_FILE=` and `PREDEPLOY_MAX_CONTACT_ID=0` in the release
  `metadata`, runs `migrate --noinput` to initialize SQLite, validates and
  publishes `staticfiles/` owned `root:root` (`0755`/`0644`, non-writable by the
  runtime `web` container), starts `web`, runs the container health probe, and
  promotes `current`.
- For an initial production deploy **before** public DNS/ACME TLS is active, run
  directly on the host as root with `INI_SKIP_PUBLIC_TLS=1`:

```sh
sudo INI_SKIP_PUBLIC_TLS=1 /usr/local/sbin/ini-deploy prod -- \
  "ghcr.io/nricaldi/ini@sha256:<64-hex> <40-hex-commit> <optional-tag>"
```

## Incompatible-rollback lead reconciliation runbook

Use this procedure **only** when a release applied an irreversible/incompatible
database schema migration **and** live traffic already hit the new release (so
`db.sqlite3` may contain `ContactSubmission` rows created after the predeploy
backup).

1. **Identify the failed/current release metadata** (never `source` this file):

```sh
cat /srv/ini/prod/current/metadata
# Note BACKUP_FILE, PREDEPLOY_MAX_CONTACT_ID, and the previous verified IMAGE_REF
cat /srv/ini/prod/previous/metadata
```

2. **Stop writers under the host deploy lock, take a consistent live SQLite
   snapshot, and perform a schema-aware lead export with row-count and SHA-256
   verification**:

```sh
sudo flock -w 300 /srv/ini/.deploy.lock bash -euo pipefail -c '
  umask 077
  env_name="prod"
  base="/srv/ini/${env_name}"
  db="${base}/state/db.sqlite3"
  predeploy_max_id="<PREDEPLOY_MAX_CONTACT_ID>"   # from release metadata
  ts=$(date -u +%Y%m%dT%H%M%SZ)
  snap="${base}/backups/db.rollback.${ts}.sqlite3"
  csv="${base}/backups/post-cutover-leads.${ts}.csv"
  sha_file="${base}/backups/post-cutover-leads.${ts}.sha256"

  ids=$(docker ps -q --filter label=com.docker.compose.project=ini-${env_name} --filter label=com.docker.compose.service=web)
  [ -z "$ids" ] || docker stop $ids
  ids=$(docker ps -q --filter label=com.docker.compose.project=ini-${env_name} --filter label=com.docker.compose.service=web)
  test -z "$ids"

  python3 - "$db" "${snap}.new" "$csv" "$predeploy_max_id" <<'\''PY'\''
import csv, sqlite3, sys
from contextlib import closing

db_path, snap_path, csv_path, min_id = sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4])
with closing(sqlite3.connect(db_path)) as src, closing(sqlite3.connect(snap_path)) as dst:
    src.backup(dst)

with closing(sqlite3.connect(snap_path)) as conn:
    cols = [r[1] for r in conn.execute("PRAGMA table_info(ini_app_contactsubmission)")]
    required = ["id", "name", "email", "message", "created_at"]
    missing = [c for c in required if c not in cols]
    if missing:
        raise SystemExit(f"Unexpected ContactSubmission schema; missing columns: {missing}")
    query = f"SELECT {', '.join(cols)} FROM ini_app_contactsubmission WHERE id > ? ORDER BY id"
    rows = conn.execute(query, (min_id,)).fetchall()
    with open(csv_path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(cols)
        writer.writerows(rows)
    print(f"Exported {len(rows)} ContactSubmission rows (id > {min_id}) with columns: {cols}")
PY

  mv -- "${snap}.new" "$snap"
  sha256sum "$snap" "$csv" | tee "$sha_file"
'
```

   Copy `db.rollback.<ts>.sqlite3`, `post-cutover-leads.<ts>.csv`, and
   `post-cutover-leads.<ts>.sha256` off-host (`scp`) and verify `sha256sum -c`
   and the exported row count before touching `db.sqlite3`.

3. **Clean WAL/SHM sidecars and restore the predeploy SQLite backup** (still
   with zero running `web` containers, under `/srv/ini/.deploy.lock`):

```sh
sudo flock -w 300 /srv/ini/.deploy.lock bash -euo pipefail -c '
  umask 077
  db="/srv/ini/prod/state/db.sqlite3"
  backup="<BACKUP_FILE>"   # from release metadata
  app_uid="$(awk -F= '\''$1=="APP_UID"{print $2}'\'' /srv/ini/prod/.env)"
  app_gid="$(awk -F= '\''$1=="APP_GID"{print $2}'\'' /srv/ini/prod/.env)"

  ids=$(docker ps -q --filter label=com.docker.compose.project=ini-prod --filter label=com.docker.compose.service=web)
  test -z "$ids"

  rm -f -- "${db}-wal" "${db}-shm"
  python3 - "$backup" "${db}.restore" <<'\''PY'\''
import sqlite3, sys
from contextlib import closing
with closing(sqlite3.connect(sys.argv[1])) as src, closing(sqlite3.connect(sys.argv[2])) as dst:
    src.backup(dst)
PY
  chown "${app_uid:-1000}:${app_gid:-1000}" "${db}.restore"
  chmod 0640 "${db}.restore"
  mv -f -- "${db}.restore" "$db"
  rm -f -- "${db}-wal" "${db}-shm"
'
```

4. **Start the previous verified image via `ini-deploy`** (which republishes
   matching static files, verifies health, and updates `current`):

```sh
sudo /usr/local/sbin/ini-deploy prod -- \
  "<PREVIOUS_IMAGE_REF> <PREVIOUS_REVISION> rollback"
```

5. **Reconcile and re-import exported leads**:
   - Inspect `post-cutover-leads.<ts>.csv` against delivered Resend emails to
     confirm whether any lead notification was missed.
   - Re-import rows into the restored `db.sqlite3` inside a single transaction
     (preserving original `created_at` and avoiding duplicate `id`s; insert only
     the columns present in the restored schema):

```sh
sudo flock -w 300 /srv/ini/.deploy.lock python3 - \
  /srv/ini/prod/state/db.sqlite3 /srv/ini/prod/backups/post-cutover-leads.<ts>.csv <<'PY'
import csv, sqlite3, sys
from contextlib import closing

db_path, csv_path = sys.argv[1], sys.argv[2]
with open(csv_path, newline="", encoding="utf-8") as fh:
    reader = csv.DictReader(fh)
    rows = list(reader)

with closing(sqlite3.connect(db_path)) as conn:
    target_cols = [c for c in ("name", "email", "message", "created_at")
                   if c in {r[1] for r in conn.execute("PRAGMA table_info(ini_app_contactsubmission)")}]
    placeholders = ", ".join("?" for _ in target_cols)
    sql = f"INSERT INTO ini_app_contactsubmission ({', '.join(target_cols)}) VALUES ({placeholders})"
    with conn:
        for row in rows:
            # Skip if an identical (name, email, message, created_at) row already exists.
            exists = conn.execute(
                "SELECT 1 FROM ini_app_contactsubmission WHERE name=? AND email=? AND message=? AND created_at=?",
                (row["name"], row["email"], row["message"], row["created_at"]),
            ).fetchone()
            if not exists:
                conn.execute(sql, [row[c] for c in target_cols])
    print(f"Reconciled {len(rows)} exported lead(s).")
PY
```
