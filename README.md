# INI Services

The site uses Django 5.2 LTS templates, SQLite, and Resend via Django Anymail. Use Docker
Compose for local development and CI.

## Local development

With Docker and the Compose plugin installed, run these from the repo root:

```sh
cp .env.example .env
mkdir -p state
export APP_UID="$(id -u)" APP_GID="$(id -g)"
docker compose build web
docker compose run --rm web python manage.py migrate
docker compose run --rm --service-ports web python manage.py runserver 0.0.0.0:8000
```

Open http://localhost:8000. To create a local admin, run
`docker compose run --rm web python manage.py createsuperuser`. Rebuild the
image after editing source. Leave `DJANGO_CONTACT_RECIPIENT_EMAIL` and
`RESEND_API_KEY` empty (or set `DJANGO_DISABLE_CONTACT_EMAIL=1`) in `.env` unless
intentionally testing delivery. Contact submissions are saved to SQLite before
any email notification is attempted.

For a native development setup, use Python 3.11, create a virtual environment,
install `requirements.txt`, and use `manage.py` directly. Create `state/`
(`mkdir -p state`) and set `DJANGO_DB_PATH` to a local path such as
`state/db.sqlite3` before migrating to keep runtime state under `state/`. Set
environment variables in your shell for native runs.

## Staging and production deployment

Both [staging](https://staging.iniservices.com/) (`ini-staging`) and production
([www.iniservices.com](https://www.iniservices.com/), `ini-prod`) run as isolated
Docker Compose stacks behind a shared Caddy proxy (`ini-proxy`) on the Ubuntu
24.04 Nanode. Staging is protected by HTTP Basic Auth and `X-Robots-Tag:
noindex, nofollow`, uses its own SQLite database, disables contact emails, and
pins `DJANGO_ALLOW_INDEXING=0` so `/sitemap.xml` returns `404` and `/robots.txt`
disallows crawling. Production enables `DJANGO_ALLOW_INDEXING=1` to publish
`/robots.txt` and `/sitemap.xml`.

Deployments follow a single-branch trunk (`master`) and bare SemVer tag
(`X.Y.Z`) release workflow automated through
[`.github/workflows/deployment-smoke.yml`](.github/workflows/deployment-smoke.yml):

1. The `smoke` check builds the Docker image, runs `manage.py test`, scans for
   forbidden files, validates Compose overlays and the Caddyfile, and verifies
   basic HTTP boot on every pull request and push to `master`.
2. Merging a pull request into `master` publishes (or reuses) an immutable
   image in `ghcr.io/nricaldi/ini` and automatically deploys it to
   `ini-staging` via `/usr/local/sbin/ini-deploy`.
3. Creating and pushing a new bare SemVer tag `X.Y.Z` (including when GitHub
   creates that tag during GitHub Release publication) on a `master` commit
   containing this workflow aliases the already-tested `tree_sha` image in GHCR
   without rebuilding and triggers an approval-gated deployment to `ini-prod`.
   Publishing a GitHub Release for an already-existing tag does not start a new
   run; to deploy an older published image from before this workflow, use
   `workflow_dispatch` from `master`.
4. Manual redeploys or rollbacks to either `staging` or `production` can be
   triggered from `master` via **Actions -> Deployment smoke test -> Run
   workflow** (`workflow_dispatch`).

For Nanode bootstrap, `ini-deploy` installation, GitHub Environments/rulesets
governance, and lead-preserving rollback runbooks, see
[`deploy/proxy/README.md`](deploy/proxy/README.md).

To inspect running stacks from a workstation using an admin SSH alias with
`sudo` and Docker access (default `ini-nanode`, override with
`NANODE_SSH=<alias>`; do not use the restricted `ini-deploy-*` accounts):

```sh
make staging-status
make prod-status
make staging-logs
make prod-logs
```

## Static gallery

The `/gallery` page serves nine optimized WebP assets committed under
`ini_app/static/img/gallery/` using static metadata in `ini_app/gallery.py`.
It has no runtime S3, database, or Django Admin upload dependency. The legacy
`ini_app.Image` model and existing migrations are retained so legacy database
rows and migration history stay intact; destructive table removal is deferred.

## Technical SEO & crawlability

- **Canonical URLs & routes**: `/` (`home`) and `/gallery` (`gallery`) emit a
  single absolute `<link rel="canonical">` anchored to the fixed origin
  `https://www.iniservices.com` and reversed route paths, ignoring request host,
  query parameters, and fragments. `/gallery/` permanently redirects (`301`) to
  `/gallery` while preserving any query string.
- **`/robots.txt` & `/sitemap.xml`**: Controlled by `DJANGO_ALLOW_INDEXING`
  (default `0`, safe for local and staging).
  - When `DJANGO_ALLOW_INDEXING=1` (wired in `compose.prod.yaml` and
    `.env.prod.example`), `/robots.txt` allows public pages and static assets,
    disallows `/admin/`, and references `https://www.iniservices.com/sitemap.xml`;
    `/sitemap.xml` serves valid XML containing only `https://www.iniservices.com/`
    and `https://www.iniservices.com/gallery`.
  - When `DJANGO_ALLOW_INDEXING=0` (default and pinned in `compose.staging.yaml`),
    `/robots.txt` serves `User-agent: *` / `Disallow: /` without a `Sitemap:`
    directive, and `/sitemap.xml` returns `404`.
  - Existing Caddy protections (staging HTTP Basic Auth,
    `X-Robots-Tag: noindex, nofollow`, HTTPS upgrades, and apex-to-`www`
    redirects) remain unchanged.

## Contact form reliability & operations

Valid contact submissions are committed to SQLite (`ContactSubmission`) before
a single best-effort email notification is attempted via Anymail's Resend HTTPS
backend. If email delivery fails or is misconfigured, the lead is still retained
in SQLite and the visitor still receives a confirmation response
(`Your message has been received.`). If saving the lead itself fails, the form
returns an error and no email is sent. When `DJANGO_DISABLE_CONTACT_EMAIL=1`
(as in staging), submissions are saved without contacting Resend.

### Resend setup

1. Verify a dedicated sending domain such as `notifications.iniservices.com`
   in [Resend](https://resend.com/docs/dashboard/domains/introduction).
   Publish the DNS records shown by Resend and wait for verification.
2. Set `DJANGO_DEFAULT_FROM_EMAIL` to an address on that verified domain,
   for example `contact@notifications.iniservices.com`. Set
   `DJANGO_CONTACT_RECIPIENT_EMAIL` to the existing destination inbox.
   The visitor's address goes in `Reply-To`.
3. Inject a sending-only key scoped to the verified domain as `RESEND_API_KEY`
   through protected deployment configuration. Keep the key out of Git, build
   arguments, logs, and non-production environments.
4. Allow outbound HTTPS to `api.resend.com` on TCP 443. The
   [Anymail Resend backend](https://anymail.dev/en/stable/esps/resend/)
   uses `DJANGO_EMAIL_TIMEOUT` (10 seconds by default) for HTTP requests.
   A successful connectivity check alone cannot verify authenticated sending.
5. Apply migrations through `0007_contactsubmission`. Keep
   `DJANGO_DISABLE_CONTACT_EMAIL=1` in staging. For an authorized live test,
   check the provider event and the recipient inbox separately.

### Trusted proxies

- `DJANGO_TRUSTED_PROXIES` — comma-separated proxy IPs or CIDRs (default
  `127.0.0.1,::1`) allowed to supply `X-Forwarded-For`. Ensure your reverse
  proxy appends the real client IP so rate limiting neither allows header
  spoofing nor triggers proxy-wide lockouts:
  - **Shared Caddy proxy** (`deploy/proxy/`, `compose.prod.yaml`,
    `compose.staging.yaml`): Caddy is assigned dedicated static IPs on isolated
    proxy networks (`172.30.251.2` for `ini-prod`, `172.30.252.2` for
    `ini-staging`) and each `web` service automatically sets
    `DJANGO_TRUSTED_PROXIES` to its corresponding Caddy-only address.
  - **Standalone Docker Compose behind a host reverse proxy** (`compose.yaml`):
    because Docker forwards host loopback traffic
    (`127.0.0.1:${APP_PORT:-8000}:8000`) across the bridge, the container sees
    the Compose network gateway IP (for example `172.18.0.1`), not `127.0.0.1`.
    Find the gateway with
    `docker network inspect <project>_default --format '{{(index .IPAM.Config 0).Gateway}}'`
    and set `DJANGO_TRUSTED_PROXIES` to that single IP. For safety, keep the
    published port bound to `127.0.0.1`, never trust broad private ranges (such
    as `172.16.0.0/12` or `0.0.0.0/0`), and ensure the host reverse proxy
    overwrites or appends `X-Forwarded-For` with the real client IP.

### Monitoring and admin inspection

- **Logs**: The `ini_app.contact` logger emits errors only (`ERROR` level) to
  stderr, recording `submission_id`, `stage` (`save`, `configuration`,
  `delivery`), and `exception_class` — never success logs,
  visitor PII, credentials, or raw exception text.
- **Admin inspection**: Open **Contact submissions** in Django Admin (read-only)
  to view, filter by creation time, and search saved leads by name, email, or
  message. Lead status tracking is deferred to a future dashboard.

### Local cache limitations

Contact rate limiting (5 submissions per trusted client IP per 10 minutes) uses
Django's default `LocMemCache`. Because `LocMemCache` is in-memory and
per-process, rate-limit counters reset on restart and are not shared across
multiple Gunicorn workers. Run a single worker or configure a shared cache
backend (such as Redis or Memcached) if strict cross-worker rate limiting is
required.
