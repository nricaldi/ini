# Shared Caddy Proxy (`ini-proxy`) with Separate Production and Staging Compose Projects

Run production (`ini-prod`) and staging (`ini-staging`) as separate Docker
Compose projects behind a single shared Caddy reverse proxy (`ini-proxy`) on
one Ubuntu 24.04 Linode (2 GB RAM recommended, plus a 1–2 GB swapfile for
image builds).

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
│   ├── releases/
│   └── state/
│       ├── db.sqlite3
│       └── staticfiles/
└── staging/     # ini-staging (staging web container, Basic Auth, email off, no egress)
    ├── .env
    ├── backups/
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

Neither Django container publishes host ports, and each sets
`DJANGO_TRUSTED_PROXIES` to Caddy's exact pinned IP on its own network.

## One-time host bootstrap

On Ubuntu 24.04 with Docker Engine and Docker Compose 2.24.4+ installed, allow
only SSH (22) and HTTP/HTTPS (80, 443) on IPv4 and IPv6, and create the host
directories owned by the non-root deploy user:

```sh
sudo install -d -m 0755 -o "$(id -u)" -g "$(id -g)" \
  /srv/ini /srv/ini/proxy \
  /srv/ini/prod /srv/ini/prod/backups /srv/ini/prod/releases /srv/ini/prod/state /srv/ini/prod/state/staticfiles \
  /srv/ini/staging /srv/ini/staging/backups /srv/ini/staging/releases /srv/ini/staging/state /srv/ini/staging/state/staticfiles
```

Copy `deploy/proxy/compose.yaml` and `deploy/proxy/Caddyfile` to
`/srv/ini/proxy/`. Create each `.env` file locally with `0600` permissions
from its example template:

- `/srv/ini/proxy/.env` from `deploy/proxy/.env.example` (generate
  `STAGING_PASSWORD_HASH` via
  `docker run --rm -it caddy:2-alpine caddy hash-password` and wrap in single
  quotes).
- `/srv/ini/staging/.env` from `.env.staging.example` (generate a unique
  `DJANGO_SECRET_KEY` with `openssl rand -hex 32`; never place Resend keys
  here).
- `/srv/ini/prod/.env` from `.env.prod.example` (separate unique
  `DJANGO_SECRET_KEY`, verified Resend sending domain address, and
  domain-scoped sending-only `RESEND_API_KEY`).

Start the shared proxy once:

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
tracked legacy `db.sqlite3`, and Python bytecode), runs `check` and
environment safety assertions, stops `web`, writes a timestamped predeploy
SQLite backup into `/srv/ini/<env>/backups/` using SQLite's `.backup()` API,
applies migrations, collects static files into `/srv/ini/<env>/state/staticfiles`,
starts `web`, and runs an internal HTTP health check. On failure after stop,
it restores the predeploy SQLite backup and previous release automatically.

## Rollback preserving new leads

If production must roll back to the previous Linode after cutover:

1. Stop `ini-prod` on the new Linode so no further writes occur:
   `cd /srv/ini/prod/current && docker compose --project-name ini-prod --env-file /srv/ini/prod/.env -f compose.yaml -f compose.prod.yaml stop web`
2. Capture a consistent SQLite backup and export new `ContactSubmission` rows
   to JSON/CSV before switching DNS back:
   `docker compose --project-name ini-prod --env-file /srv/ini/prod/.env -f compose.yaml -f compose.prod.yaml run --rm --no-deps web python manage.py dumpdata ini_app.ContactSubmission > leads-backup.json`
3. Re-enable Apache on the old Linode and revert `iniservices.com` (`A`+`AAAA`)
   and `www.iniservices.com` (`A`+`AAAA`) DNS records.
