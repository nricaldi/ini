# Shared Caddy Proxy (`ini-proxy`) with Separate Production and Staging Compose Projects

Run production (`ini-prod`) and staging (`ini-staging`) as separate Docker
Compose projects behind a single shared Caddy reverse proxy (`ini-proxy`) on
one Ubuntu 24.04 Nanode (**1 vCPU, 1 GB RAM, 25 GB SSD**).

## Layout on the host

```text
/srv/ini/
├── proxy/       # ini-proxy (Caddy, owns ports 80/443 and both proxy networks)
│   ├── .env
│   ├── Caddyfile
│   └── compose.yaml
├── prod/        # ini-prod (production web container, Resend enabled)
│   ├── .env
│   ├── backups/
│   ├── current -> releases/<active>
│   ├── releases/
│   └── state/
│       ├── db.sqlite3
│       └── staticfiles/
└── staging/     # ini-staging (staging web container, Basic Auth, email off, no egress)
    ├── .env
    ├── backups/
    ├── current -> releases/<active>
    ├── releases/
    └── state/
        ├── db.sqlite3
        └── staticfiles/
```

`ini-proxy` owns two isolated Docker networks:

- `ini_prod_proxy` (`172.30.251.0/28`, Caddy pinned at `172.30.251.2`): allows
  outbound HTTPS so production `web` can reach `api.resend.com:443`.
- `ini_staging_proxy` (`172.30.252.0/28`, `internal: true`, Caddy pinned at
  `172.30.252.2`): blocks all outbound internet access from staging `web`.

Production serves the site on `https://www.iniservices.com` and permanently
redirects `https://iniservices.com` -> `https://www.iniservices.com{uri}` to
preserve live canonical behavior. Neither Django container publishes host
ports, and each sets `DJANGO_TRUSTED_PROXIES` to Caddy's exact pinned IP on
its own network.

## Nanode (1 vCPU / 1 GB RAM) resource safeguards

- **Mandatory 2 GB swapfile**: steady-state RSS is ~320–470 MB, but building a
  new image spikes memory by ~200–350 MB. Configure a 2 GB swapfile with low
  swappiness (`vm.swappiness=10`) during bootstrap so builds never OOM-kill live
  containers.
- **Immutable shared image tags (`ini-web:<12-char-sha>`)**: deploying a
  commit to `staging` builds `ini-web:<sha>` once; promoting that exact commit
  to `prod` reuses the local image without rebuilding (zero prod-deploy build
  spike) and keeps the previous release's image intact for rollback.
- **Memory limits & single Gunicorn worker**: Compose caps `proxy` at `128m`
  and each `web` container at `256m`, with Gunicorn pinned to `--workers 1`
  (also required for `LocMemCache` rate limiting).
- **25 GB disk hygiene**: periodically prune unused BuildKit cache and old
  `ini-web:*` tags (keeping the active `prod`, `staging`, and previous
  release tags): `docker builder prune --keep-storage 500MB -f`.

## One-time host bootstrap

On Ubuntu 24.04 with Docker Engine and Docker Compose 2.24.4+ installed:

1. Create a 2 GB swapfile and set `vm.swappiness=10`:

```sh
sudo fallocate -l 2G /swapfile
sudo chmod 600 /swapfile
sudo mkswap /swapfile
sudo swapon /swapfile
echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
echo 'vm.swappiness=10' | sudo tee /etc/sysctl.d/99-ini-swap.conf
sudo sysctl --system
```

2. Allow only SSH (22) and HTTP/HTTPS (80, 443) on IPv4 and IPv6, and create
   the host directories owned by the non-root deploy user:

```sh
sudo install -d -m 0755 -o "$(id -u)" -g "$(id -g)" \
  /srv/ini /srv/ini/proxy \
  /srv/ini/prod /srv/ini/prod/backups /srv/ini/prod/releases /srv/ini/prod/state /srv/ini/prod/state/staticfiles \
  /srv/ini/staging /srv/ini/staging/backups /srv/ini/staging/releases /srv/ini/staging/state /srv/ini/staging/state/staticfiles
```

3. Copy `deploy/proxy/compose.yaml` and `deploy/proxy/Caddyfile` to
   `/srv/ini/proxy/`. Create each `.env` file locally with `0600` permissions
   from its example template:
   - `/srv/ini/proxy/.env` from `deploy/proxy/.env.example` (generate
     `STAGING_PASSWORD_HASH` via
     `docker run --rm -it caddy:2-alpine caddy hash-password` and wrap in
     single quotes).
   - `/srv/ini/staging/.env` from `.env.staging.example` (generate a unique
     `DJANGO_SECRET_KEY` with `openssl rand -hex 32`; never place Resend keys
     here).
   - `/srv/ini/prod/.env` from `.env.prod.example` (separate unique
     `DJANGO_SECRET_KEY`, verified Resend sending domain address, and
     domain-scoped sending-only `RESEND_API_KEY`).

4. Start the shared proxy once:

```sh
cd /srv/ini/proxy
docker compose --project-name ini-proxy --env-file /srv/ini/proxy/.env up -d
```

## Deploying staging and production

From a trusted local checkout:

```sh
bash deploy/deploy-compose.sh staging <ssh-target>
bash deploy/deploy-compose.sh prod <ssh-target>
```

Each deploy exports a clean release archive from Git (excluding `.git`, the
tracked legacy `db.sqlite3`, and Python bytecode), builds or reuses
`ini-web:<12-char-sha>`, runs `check` and environment safety assertions, stops
`web`, writes a timestamped predeploy SQLite backup into
`/srv/ini/<env>/backups/` using SQLite's `.backup()` API, applies migrations,
collects static files, runs a **pre-traffic Gunicorn boot check** on loopback
port `18080` (unreachable from Caddy), then starts `web` and verifies
post-start health.

- **Pre-traffic failure**: automatically restores the predeploy SQLite backup
  and restarts the previous release's immutable `ini-web:<prev-sha>` image.
- **Post-start failure**: stops `web`, saves a post-start snapshot
  (`db.failed-poststart.*.sqlite3`), and only auto-restores the predeploy
  backup if zero new `ContactSubmission` or `Testimonial` rows were written;
  otherwise it preserves the database and exits loudly for operator export.

## Rollback to old Linode preserving new leads

If production must roll back to the previous Linode after cutover:

1. Stop `ini-prod` on the new Linode so no further writes occur:
   `cd /srv/ini/prod/current && APP_IMAGE_TAG="$(cut -c1-12 revision)" docker compose --project-name ini-prod --env-file /srv/ini/prod/.env -f compose.yaml -f compose.prod.yaml stop web`
2. Capture a consistent SQLite backup and export new `ContactSubmission` rows
   before switching DNS back:
   `cd /srv/ini/prod/current && APP_IMAGE_TAG="$(cut -c1-12 revision)" docker compose --project-name ini-prod --env-file /srv/ini/prod/.env -f compose.yaml -f compose.prod.yaml run -T --rm --no-deps web python manage.py dumpdata ini_app.ContactSubmission > leads-backup.json`
3. Re-enable Apache on the old Linode and revert `iniservices.com` (`A`+`AAAA`)
   and `www.iniservices.com` (`A`+`AAAA`) DNS records.
