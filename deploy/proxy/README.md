# Shared Caddy (`ini-proxy`) + Separate `ini-prod` and `ini-staging` Stacks

Runs production (`ini-prod`) and staging (`ini-staging`) as separate Compose
projects behind shared Caddy (`ini-proxy`) on one Ubuntu 24.04 Nanode
(**1 vCPU, 1 GB RAM, 25 GB SSD**). See the root [README.md](../../README.md)
for legacy SQLite/media discovery and Resend domain setup.

## Host layout and network isolation

- `/srv/ini/proxy/`: `compose.yaml`, `Caddyfile`, `.env` (`0600`). Owns ports
  `80`/`443` (TCP) and `443` (UDP for HTTP/3), `ini_prod_proxy` (`172.30.251.0/28`, Caddy `172.30.251.2`,
  egress enabled for ACME and Resend), and `ini_staging_proxy`
  (`172.30.252.0/28`, `internal: true`, Caddy `172.30.252.2`, zero egress).
- `/srv/ini/{prod,staging}/`: `.env` (`0600`), `backups/` (`0700`), `releases/`,
  `current -> releases/<last-verified>` (last verified release symlink),
  `previous -> releases/<prior-verified>`, `verified-digests`, and `state/`
  (`db.sqlite3`, `staticfiles/`).
- `/srv/ini/compose/`: root-owned (`0755`, files `0644`) host-managed Compose
  files (`compose.yaml`, `compose.prod.yaml`, `compose.staging.yaml`) used by
  `/usr/local/sbin/ini-deploy`.
- Production serves `https://www.iniservices.com` with `DJANGO_ALLOW_INDEXING=1`
  (public `/robots.txt` and `/sitemap.xml`) and permanently redirects
  `https://iniservices.com` -> `https://www.iniservices.com{uri}` (matching
  live). Staging enforces `basic_auth` (`header_up -Authorization`),
  `X-Robots-Tag: noindex, nofollow`, `DJANGO_DISABLE_CONTACT_EMAIL=1`, and
  `DJANGO_ALLOW_INDEXING=0` (`/robots.txt` disallows all and `/sitemap.xml`
  returns `404`).

## Bootstrap on the 1 GB Nanode

1. Configure a 2 GB swapfile (`vm.swappiness=10`) and firewall TCP `22`, `80`,
   `443` and UDP `443` (IPv4 + IPv6, for HTTP/3).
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

When updating `deploy/proxy/compose.yaml` or `Caddyfile` on an existing host
(routine app deploys do not touch `/srv/ini/proxy/`), apply any required
firewall changes (such as allowing UDP `443`), copy the updated files into
`/srv/ini/proxy/`, and rerun the `docker compose ... up -d` command above.

## Deploying and resource retention

Routine deployments run automatically from
`.github/workflows/deployment-smoke.yml`, which publishes digest-pinned images
to `ghcr.io/nricaldi/ini` and invokes `/usr/local/sbin/ini-deploy` over
forced-command SSH (automatic to `staging` on push to `master`, approval-gated
to `production` when creating/pushing a new bare SemVer tag `X.Y.Z` on a
`master` commit containing this workflow—including when GitHub creates the tag
during GitHub Release publication—and on-demand from `master` via
`workflow_dispatch` for redeploys, rollbacks, or older published images).
Publishing a GitHub Release for an already-existing tag does not trigger a new
deployment run.

For direct host execution (initial pre-DNS production bootstrap or break-glass
rollback), invoke `/usr/local/sbin/ini-deploy` as root (substitute `staging`
for staging deploys, and optionally append a release tag such as `2.0.1` after
the 40-character commit SHA):

```sh
sudo /usr/local/sbin/ini-deploy prod -- \
  "ghcr.io/nricaldi/ini@sha256:<64-hex> <40-hex-commit>"
```

`ini-deploy` serializes deploys across both environments with a host-wide lock
(`/srv/ini/.deploy.lock`), pulls immutable GHCR digests, verifies the writer
stopped before taking a `sqlite3` `.backup()`, migrates, publishes static files
without following symlinks, starts `web`, verifies through Caddy HTTPS (set
`INI_SKIP_PUBLIC_TLS=1` only for the initial pre-DNS cutover deploy), and
promotes `current` last.

**25 GB disk retention**: Compose caps container logs (`10m` x 3). After each
successful deploy, `ini-deploy` automatically prunes old `releases/` (keeping
the 5 newest deployed releases plus `current`, `previous`, and any failed
releases), predeploy `backups/` (keeping the 14 newest plus any backup
referenced by a kept release while never touching `db.rollback.*` or
`post-cutover-leads.*`), and unused `ghcr.io/nricaldi/ini` images not
referenced by `current`, `previous`, unresolved releases, or running containers
across either environment.

## Cutover and lead-preserving rollback

1. **Pre-cutover baseline**: lower TTL (`iniservices.com` + `www.iniservices.com`
   `A`+`AAAA`) to `300s` >=24h prior. Stop writes on the old Linode (stop Apache),
   take a consistent SQLite `.backup()` and offline legacy `media/` archive,
   transfer `db.sqlite3` to `/srv/ini/prod/state/db.sqlite3`, and record the
   cutover baseline (`SELECT COALESCE(MAX(id), 0) FROM ini_app_testimonial;`,
   `ContactSubmission` baseline = `0`).
2. **Cutover**: deploy `ini-prod` (on the first pre-DNS deploy, run
   `sudo INI_SKIP_PUBLIC_TLS=1 /usr/local/sbin/ini-deploy prod -- "ghcr.io/nricaldi/ini@sha256:<64-hex> <40-hex-commit> [release-tag]"`
   as shown in [Section 5 below](#5-first-deploy-bootstrap-behavior--staging-healthcheck-credentials)),
   flip apex + `www` `A` and `AAAA` to the Nanode, and verify HTTPS
   (IPv4 + IPv6), canonical redirect, static files, and an authorized Resend test.
3. **Rollback to the old Linode (preserving new leads)**:
   - Hold `/srv/ini/.deploy.lock` while stopping `ini-prod` `web` (independent of
     `current`), confirming zero running writers (so Caddy returns `502` during
     DNS propagation instead of accepting writes), and taking a private
     timestamped SQLite snapshot and CSV lead export:

```sh
sudo flock /srv/ini/.deploy.lock bash -euo pipefail -c '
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
     files to a fresh private directory on your local workstation while keeping
     restricted permissions on both hosts (because `sudo flock` writes them
     root-owned under `umask 077`, stream them via `sudo cat` over an admin SSH
     alias with passwordless `sudo`—or `scp` as `root` if root SSH is enabled;
     always pass `ssh -T` so no TTY modifies the binary SQLite stream):

```sh
(
  set -euo pipefail
  umask 077
  ts="20260101T000000Z" # replace with the timestamp printed above
  out_dir="$(mktemp -d "${TMPDIR:-/tmp}/ini-rollback.${ts}.XXXXXX")"
  ssh -T -- ini-nanode "sudo cat /srv/ini/prod/backups/post-cutover-leads.${ts}.csv" > "${out_dir}/post-cutover-leads.${ts}.csv.part"
  ssh -T -- ini-nanode "sudo cat /srv/ini/prod/backups/db.rollback.${ts}.sqlite3" > "${out_dir}/db.rollback.${ts}.sqlite3.part"
  mv -- "${out_dir}/post-cutover-leads.${ts}.csv.part" "${out_dir}/post-cutover-leads.${ts}.csv"
  mv -- "${out_dir}/db.rollback.${ts}.sqlite3.part" "${out_dir}/db.rollback.${ts}.sqlite3"
  printf 'Saved exports in %s\n' "$out_dir"
)
```

     Verify non-empty/row count locally, and reconcile any leads not already
     delivered via Resend (legacy Django 3.0 has no `ContactSubmission` table).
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
service accounts.

### 1. Unprivileged deploy accounts (not in `docker`)

Create separate password-locked accounts for staging and prod using `/bin/sh` as
their login shell. OpenSSH invokes `authorized_keys` forced `command="..."`
entries through the user's login shell, so `/usr/sbin/nologin` would exit before
running the wrapper; confinement is enforced by root-owned
`/etc/ssh/authorized_keys/%u`, `restrict`, and `PasswordAuthentication no`. Do
**not** add either account to the `docker` or `sudo` groups:

```sh
sudo useradd --system --create-home --shell /bin/sh ini-deploy-staging
sudo useradd --system --create-home --shell /bin/sh ini-deploy-prod
```

### 2. Root-owned scripts, wrappers, and host-managed Compose files

Install `deploy/ini-deploy.sh` and host-managed Compose files as `root:root`.
Ordinary app updates (templates, copy, CSS, views, gallery, Django code) are
baked into the GHCR Docker image and deploy automatically with no manual SSH;
only re-run these `install` commands on the rare occasion `compose*.yaml`
(e.g., container env vars like `DJANGO_ALLOW_INDEXING`) or `deploy/ini-deploy.sh`
itself changes:

```sh
sudo install -d -m 0755 -o root -g root /srv/ini/compose
sudo install -m 0644 -o root -g root \
  compose.yaml compose.prod.yaml compose.staging.yaml /srv/ini/compose/
sudo install -m 0755 -o root -g root deploy/ini-deploy.sh /usr/local/sbin/ini-deploy
```

If a prior deploy started a newer staging container while `/srv/ini/staging/current`
stayed on an older release (e.g., because an outdated `/usr/local/sbin/ini-deploy`
failed verification), simply install the updated files above and trigger a normal
staging deploy (`master` push or `workflow_dispatch`). `ini-deploy` preserves
`db.sqlite3` and existing leads in place while reconciling `current` with the
running container—do **not** restore an older database backup.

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

Verify the forced-command confinement from a workstation holding the deploy key:

```sh
# 1. Interactive shell and arbitrary commands must be rejected by ini-deploy (exit 2):
ssh -T ini-deploy-staging@<host> 'id'
ssh -T ini-deploy-staging@<host>

# 2. A valid digest-pinned deploy command reaches /usr/local/sbin/ini-deploy-staging:
ssh -T ini-deploy-staging@<host> \
  "ghcr.io/nricaldi/ini@sha256:<64-hex> <40-hex-commit> <optional-tag>"
```

### 5. First-deploy bootstrap behavior & staging healthcheck credentials

When deploying an environment for the first time (no `/srv/ini/<env>/current`
symlink and no existing `state/db.sqlite3`):

- `ini-deploy` sees no running `web` container and no non-empty `db.sqlite3`,
  records `BACKUP_FILE=` and `PREDEPLOY_MAX_CONTACT_ID=0` in the release
  `metadata`, runs `migrate --noinput` to initialize SQLite, validates and
  publishes `staticfiles/` owned `root:root` (`0755`/`0644`, mounted read-only
  at `/state/staticfiles` inside `web`), starts `web`, runs the container health
  probe, and promotes `current`.
- On staging, configure `STAGING_HEALTHCHECK_USER` and
  `STAGING_HEALTHCHECK_PASSWORD` in `/srv/ini/staging/.env` (host-only; not
  forwarded into the `web` container) so `ini-deploy` verifies both
  unauthenticated `401` + `X-Robots-Tag: noindex, nofollow` and authenticated
  `200` responses for `/` and `/static/style/index.css` through Caddy.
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

### 1. Identify the correct metadata source (never `source` metadata files)

The metadata location depends on whether `ini-deploy` promoted `current` before
you rolled back:

- **Failed-cutover recovery (failure occurred before promotion)**:
  - `/srv/ini/prod/current` still points to the **last verified release**.
  - Read `BACKUP_FILE` and `PREDEPLOY_MAX_CONTACT_ID` from the **failed
    attempt's release dir** (printed by `ini-deploy` on failure as
    `Failed release dir: /srv/ini/prod/releases/<ts>-<sha>.<rand>`).
  - Read the rollback target (`IMAGE_REF`, `REVISION`) from
    `/srv/ini/prod/current/metadata`.

```sh
cat /srv/ini/prod/releases/<failed-release-dir>/metadata   # BACKUP_FILE, PREDEPLOY_MAX_CONTACT_ID
cat /srv/ini/prod/current/metadata                         # rollback target IMAGE_REF, REVISION
```

- **Post-promotion rollback (new release already promoted to `current`)**:
  - Read `BACKUP_FILE` and `PREDEPLOY_MAX_CONTACT_ID` from
    `/srv/ini/prod/current/metadata`.
  - Read the rollback target (`IMAGE_REF`, `REVISION`) from
    `/srv/ini/prod/previous/metadata`.

```sh
cat /srv/ini/prod/current/metadata    # BACKUP_FILE, PREDEPLOY_MAX_CONTACT_ID
cat /srv/ini/prod/previous/metadata   # rollback target IMAGE_REF, REVISION
```

### 2. Hold `/srv/ini/.deploy.lock` continuously across stop, snapshot/export, restore, and lead reconciliation

Hold `/srv/ini/.deploy.lock` in a **single continuous locked shell** from
stopping writers through live snapshot/export, off-host copy verification,
WAL/SHM cleanup + predeploy backup restore, and lead re-import so no concurrent
deploy or container can write to `db.sqlite3` between export and replacement:

```sh
sudo flock -w 300 /srv/ini/.deploy.lock bash -euo pipefail -c '
  umask 077
  env_name="prod"
  base="/srv/ini/${env_name}"
  db="${base}/state/db.sqlite3"
  backup="<BACKUP_FILE>"                          # from Step 1
  predeploy_max_id="<PREDEPLOY_MAX_CONTACT_ID>"   # from Step 1
  app_uid="$(awk -F= '\''$1=="APP_UID"{print $2}'\'' "${base}/.env")"
  app_gid="$(awk -F= '\''$1=="APP_GID"{print $2}'\'' "${base}/.env")"
  ts=$(date -u +%Y%m%dT%H%M%SZ)
  snap="${base}/backups/db.rollback.${ts}.sqlite3"
  csv="${base}/backups/post-cutover-leads.${ts}.csv"
  sha_file="${base}/backups/post-cutover-leads.${ts}.sha256"

  # A. Stop writers and assert zero running web containers.
  ids=$(docker ps -q --filter label=com.docker.compose.project=ini-${env_name} --filter label=com.docker.compose.service=web)
  [ -z "$ids" ] || docker stop $ids
  ids=$(docker ps -q --filter label=com.docker.compose.project=ini-${env_name} --filter label=com.docker.compose.service=web)
  test -z "$ids"

  # B. Consistent live SQLite .backup() + schema-aware lead export.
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
  sha256sum -c "$sha_file"

  # C. Pause while holding .deploy.lock so you can scp $snap, $csv, and $sha_file
  #    off-host and verify row count + sha256sum -c locally before replacing db.sqlite3.
  read -r -p "Copy $snap, $csv, and $sha_file off-host and verify checksums. Type RESTORE to continue: " confirm
  test "$confirm" = "RESTORE"

  # D. Clean WAL/SHM sidecars and restore the predeploy SQLite backup.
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

  # E. Re-import exported leads into the restored DB inside a single transaction
  #    before any writer starts (preserving created_at and avoiding duplicates).
  python3 - "$db" "$csv" <<'\''PY'\''
import csv, sqlite3, sys
from contextlib import closing

db_path, csv_path = sys.argv[1], sys.argv[2]
with open(csv_path, newline="", encoding="utf-8") as fh:
    rows = list(csv.DictReader(fh))

with closing(sqlite3.connect(db_path)) as conn:
    target_cols = [c for c in ("name", "email", "message", "created_at")
                   if c in {r[1] for r in conn.execute("PRAGMA table_info(ini_app_contactsubmission)")}]
    placeholders = ", ".join("?" for _ in target_cols)
    sql = f"INSERT INTO ini_app_contactsubmission ({', '.join(target_cols)}) VALUES ({placeholders})"
    with conn:
        for row in rows:
            exists = conn.execute(
                "SELECT 1 FROM ini_app_contactsubmission WHERE name=? AND email=? AND message=? AND created_at=?",
                (row["name"], row["email"], row["message"], row["created_at"]),
            ).fetchone()
            if not exists:
                conn.execute(sql, [row[c] for c in target_cols])
    print(f"Reconciled {len(rows)} exported lead(s) into restored DB.")
PY
'
```

### 3. Start the rollback target image via `ini-deploy`

Once the locked restore and lead reconciliation finish, deploy the rollback
target (`IMAGE_REF` and `REVISION` from Step 1) via `ini-deploy` (which
republishes matching static files, verifies health, and updates `current`), and
inspect `post-cutover-leads.<ts>.csv` against delivered Resend emails to confirm
no lead notification was missed:

```sh
sudo /usr/local/sbin/ini-deploy prod -- \
  "<ROLLBACK_IMAGE_REF> <ROLLBACK_REVISION> rollback"
```

## GitHub Actions governance & rollout checklist

One-time operator setup required before automated staging deploys, manually
approved production deploys, and `workflow_dispatch` rollbacks can run from
`.github/workflows/deployment-smoke.yml`.

### 1. Generate Ed25519 deploy keys and capture `known_hosts`

Generate two **separate** passwordless Ed25519 keys (one per environment; never
reuse the staging key for production):

```sh
umask 077
ssh-keygen -t ed25519 -N "" -C "ini-deploy-staging" -f ./ini-deploy-staging
ssh-keygen -t ed25519 -N "" -C "ini-deploy-prod"    -f ./ini-deploy-prod
```

Install the **public** keys into root-owned `/etc/ssh/authorized_keys/` on the
Nanode (as configured in [Section 4 above](#4-root-owned-ssh-authorized_keys-and-sshd_configd)):

```sh
# On the Nanode (replace AAAA... with each generated .pub key):
sudo tee /etc/ssh/authorized_keys/ini-deploy-staging >/dev/null <<'EOF'
command="/usr/local/sbin/ini-deploy-staging",restrict ssh-ed25519 AAAA... ini-deploy-staging
EOF
sudo tee /etc/ssh/authorized_keys/ini-deploy-prod >/dev/null <<'EOF'
command="/usr/local/sbin/ini-deploy-prod",restrict ssh-ed25519 AAAA... ini-deploy-prod
EOF
sudo chmod 0644 /etc/ssh/authorized_keys/ini-deploy-staging /etc/ssh/authorized_keys/ini-deploy-prod
sudo chown root:root /etc/ssh/authorized_keys/ini-deploy-staging /etc/ssh/authorized_keys/ini-deploy-prod
```

Capture the host key for `DEPLOY_KNOWN_HOSTS` and verify its fingerprint
against `/etc/ssh/ssh_host_ed25519_key.pub` on the Nanode before saving it as a
secret (replace `<host>` and `<port>` as needed; omit `-p <port>` if using port `22`):

```sh
ssh-keyscan -p <port> -t ed25519 <host> > ./deploy_known_hosts
ssh-keygen -lf ./deploy_known_hosts
# Compare against the Nanode:
# ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub
```

Delete the local private key files (`ini-deploy-staging`, `ini-deploy-prod`)
after storing them in the GitHub Environment secrets below.

### 2. Configure GitHub Environments (`staging` and `production`)

Create two Environments under **Settings -> Environments**:

| Setting | `staging` | `production` |
| --- | --- | --- |
| Deployment branches and tags | Selected branches and tags: branch `master` | Selected branches and tags: branch `master` (for `workflow_dispatch`) and tag pattern `*.*.*` (for bare SemVer releases) |
| Required reviewers | None (automatic deploy on push to `master`) | Enabled (add repository owner/maintainers) |
| Prevent self-review | N/A | **Disabled** if you are the sole reviewer (otherwise you cannot approve your own deploys) |
| `DEPLOY_SSH_KEY` | Contents of `ini-deploy-staging` private key | Contents of `ini-deploy-prod` private key |
| `DEPLOY_HOST` | Nanode hostname or IP | Nanode hostname or IP |
| `DEPLOY_USER` | `ini-deploy-staging` | `ini-deploy-prod` |
| `DEPLOY_KNOWN_HOSTS` | Verified `ssh-keyscan` output | Verified `ssh-keyscan` output |
| `DEPLOY_PORT` *(optional)* | Custom SSH port (defaults to `22` if unset) | Custom SSH port (defaults to `22` if unset) |

### 3. Configure repository rulesets & branch protection

Configure the following rules under **Settings -> Rules -> Rulesets** (and
**Settings -> General -> Pull Requests**):

1. **`master` branch ruleset**:
   - Target: `refs/heads/master`.
   - Block direct pushes, block force-pushes, and block branch deletions.
   - Require a pull request before merging.
   - Enforce **squash merge only** (disable merge commits and rebase merges in
     repository settings or ruleset allowed merge methods) so every staging
     deployment and release commit on `master` corresponds to a single linear
     commit.
   - Require status checks to pass before merging:
     - `smoke`
2. **Bare SemVer tag rulesets**:
   - GitHub tag rulesets use `fnmatch` glob syntax (where `+` is literal, unlike
     the workflow's `on.push.tags` GitHub Actions tag filter pattern
     `[0-9]+.[0-9]+.[0-9]+`).
   - **Immutability ruleset (no bypasses)**: target **All tags** (recommended
     so no tag can be rewritten) or `refs/tags/*.*.*` and block **updates** and
     **deletions** so published GHCR release aliases remain immutable.
   - **Creation restriction ruleset**: target `refs/tags/*.*.*` and restrict
     tag **creation** with a bypass list limited to trusted release actors
     (repository owner/maintainers). Because a tag push executes the workflow
     definition from the tagged commit, restricting tag creation prevents
     untrusted actors from tagging an unmerged commit with a modified workflow
     that requests the `production` environment. Release actors must verify the
     target commit is on protected `master` (and includes this workflow) before
     creating a release tag; use `workflow_dispatch` from `master` for older
     pre-migration images.

> **Retiring legacy `staging` branch**: Under the single-branch trunk workflow,
> `master` auto-deploys to `staging` and pushing a new bare SemVer tag triggers
> an approval-gated production deployment. Once this workflow is active on
> `master`, the legacy `staging` branch and its `Protect staging` GitHub
> ruleset can be safely deleted.

### 4. Make `ghcr.io/nricaldi/ini` public on first publish

On the first push to `master`, `publish-image` creates the
`ghcr.io/nricaldi/ini` package (private by default in GitHub Packages). Because
`deploy-staging` starts automatically right after `publish-image`, an
unauthenticated pull on the Nanode will fail with `unauthorized` until the
package is made public. Choose either bootstrap order:

- **Publish first (recommended)**: push to `master` before adding the
  `staging` Environment secrets (or with `staging` temporarily requiring a
  reviewer), let `publish-image` create `ghcr.io/nricaldi/ini`, switch package
  visibility to **Public**, and then finish enabling automatic `staging`
  deploys.
- **Rerun after visibility change**: if `deploy-staging` already ran and failed
  pulling the private package, switch visibility to **Public** and rerun the
  failed `deploy-staging` job (or dispatch it manually via `workflow_dispatch`).

To change visibility:

1. Open the `ini` package under **GitHub -> Packages -> Package settings**.
2. Change package visibility to **Public** (the image contains only public
   source/static assets and is scanned before push for forbidden secret/state
   files). This lets `/usr/local/sbin/ini-deploy` pull immutable digests without
   storing registry credentials on the Nanode.

### 5. Manual rollback / redeploy via `workflow_dispatch`

To redeploy or roll back a previously published GHCR image without pushing a
new commit:

1. Open **Actions -> Deployment smoke test -> Run workflow**.
2. Select branch `master` (used for both `staging` and `production`;
   `production` dispatches still pause for Required Reviewers approval).
3. Set `image_ref` to a bare GHCR tag (e.g. `2.0.1` or `sha-<40-hex>`) or an
   immutable digest (`ghcr.io/nricaldi/ini@sha256:<64-hex>`). The workflow
   resolves tags once against `ghcr.io/nricaldi/ini` and sends only the pinned
   digest to `/usr/local/sbin/ini-deploy`.
