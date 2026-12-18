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
install `requirements.txt`, and use `manage.py` directly. Set
`DJANGO_DB_PATH` to a local path such as `state/db.sqlite3` before migrating
so you don't modify the database tracked in Git. Set environment variables in
your shell for native runs.

## Private staging preview

The [staging preview](https://staging.iniservices.com/) runs on the Linode as
`brok`. Gunicorn listens on `127.0.0.1:18000`, and Apache provides HTTPS and
the preview password. Staging has its own SQLite database and uploads, and
contact submissions skip email delivery.

1. From your checkout, make sure you can run `ssh ini-staging`. Set up that
   alias in `~/.ssh/config` with `HostName 74.207.235.62`, `User brok`, and
   `IdentityFile` pointing to your authorized SSH key. If you already use
   another alias, pass it as `STAGING_SSH=your-alias` to the Make commands.
2. Merge the changes into `staging` and wait for the smoke checks to pass.
3. Run `make staging-deploy`. It fetches the latest `staging` commit, verifies
   email suppression, backs up the staging database, applies migrations,
   collects static files, and restarts the staging service. If migration or
   the localhost health check fails, it restores the previous release.
4. Open the staging URL and confirm it loads with the preview login. Use
   `make staging-status` for the deployed revision and service status, or
   `make staging-logs` for the last 50 journal entries.

Routine deploys assume the Linode already has `ini-staging.service` enabled
for `brok`, Python 3.11 in `~/ini-staging/runtime/python`, and the preview
settings in `~/ini-staging/staging.env`. Releases and their database backups
are kept under `~/ini-staging/releases/`. If you need an isolated preview on
a different host, see the [Docker Compose setup](deploy/preview/README.md).

## Deploy on Linode

Before migrating the live site, identify the running release, proxy, SQLite
file and media directory. Use SQLite's backup API or stop writes while taking
the database backup. Back up uploaded media and rehearse restoring both in a
restricted recovery environment. Use production data from the server rather
than the SQLite file in the repo. When upgrading from Django 3.0, plan to sign
in to the admin again because the old session format is unsupported.

On a host with Docker Compose, check out a specific Git revision. Create a
persistent state directory outside the checkout and set its owner to the
numeric UID/GID used by the container. Set these in the deploy shell or in
the checkout's `.env`:

- `APP_STATE_DIR` — absolute path to the persistent directory.
- `APP_UID` and `APP_GID` — IDs of its owner.
- `APP_PORT` — loopback port for the proxy, default `8000`.
- `DJANGO_DEBUG=0`, `DJANGO_ALLOWED_HOSTS` (comma-separated public hostnames),
  and a fresh, private `DJANGO_SECRET_KEY`.
- `DJANGO_CONTACT_RECIPIENT_EMAIL` — destination inbox for contact leads.
- `DJANGO_DEFAULT_FROM_EMAIL` and `RESEND_API_KEY` for Resend over HTTPS.
  Follow the setup below before enabling notifications.
- `DJANGO_TRUSTED_PROXIES` — comma-separated proxy IPs/CIDRs (defaults to
  `127.0.0.1,::1`) trusted for `X-Forwarded-For` client IP resolution. When
  running `compose.yaml` behind a reverse proxy on the Docker host, Django sees
  the Compose bridge gateway IP as `REMOTE_ADDR` instead of `127.0.0.1`; set
  `DJANGO_TRUSTED_PROXIES` to that exact gateway IP (see [Environment
  variables](#environment-variables) below).

Keep `.env` private. Restore the database as `db.sqlite3` and the uploads
under `media/` inside the state directory.

```sh
docker compose build web
docker compose run --rm web python manage.py check
docker compose run --rm web python manage.py migrate --plan
docker compose run --rm web python manage.py migrate
docker compose run --rm web python manage.py collectstatic --noinput
docker compose up -d --no-build web
docker compose logs --tail=50 web
```

Stop writes during a migration that could be incompatible with the running
release. Configure the host reverse proxy to terminate TLS, preserve the
public Host header, overwrite `X-Forwarded-Proto` with the actual scheme, and
proxy to the loopback port. Serve `/static/` and `/media/` from the state's
`staticfiles/` and `media/` directories with read access for the proxy.
Verify the homepage, gallery, CSS, and admin over HTTPS before switching
traffic from the old service.

Record the previous revision before deploying. For a code-only rollback,
rebuild it and recollect its static assets. For incompatible schema changes,
stop writes and plan a reverse migration or restore the matching database
backup, accounting for any data written since the backup.

When rolling back this upgrade to Django 3.0.5, pause traffic and take a
fresh backup before changing state. Clear all database sessions before
starting the old release so it can accept requests from browsers with
Django 5.2 session cookies. This signs everyone out. After rebuilding the
old image, run these commands against the same persistent state:

```sh
docker compose run --rm web python manage.py shell -c 'from django.contrib.sessions.models import Session; Session.objects.all().delete()'
docker compose run --rm web python manage.py collectstatic --clear --noinput
```

The second command clears the generated `STATIC_ROOT` before copying the old
assets. Keep traffic paused until collection and any schema rollback are complete.

## Contact form reliability & operations

Valid contact submissions are committed to SQLite (`ContactSubmission`) before
email delivery is attempted, and every notification attempt is recorded in
`ContactNotificationAttempt`. If email delivery fails or is misconfigured, the
lead is retained in the database as `failed` and the visitor still receives a
confirmation response (`Your message has been received.`). When
`DJANGO_DISABLE_CONTACT_EMAIL=1` (as in staging preview), submissions are saved
with status `disabled` without contacting Resend.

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
   arguments, logs and preview environments. Remove legacy SMTP credentials
   from the app environment after cutover.
4. Allow outbound HTTPS to `api.resend.com` on TCP 443. The
   [Anymail Resend backend](https://anymail.dev/en/stable/esps/resend/)
   uses `DJANGO_EMAIL_TIMEOUT` (10 seconds by default) for HTTP requests.
   A successful connectivity check alone cannot verify authenticated sending.
5. Apply migrations through `0008_resend_acceptance`. Keep
   `DJANGO_DISABLE_CONTACT_EMAIL=1` in preview. For an authorized live test,
   check the provider event and the recipient inbox separately.

### Trusted proxies

- `DJANGO_TRUSTED_PROXIES` — comma-separated proxy IPs or CIDRs (default
  `127.0.0.1,::1`) allowed to supply `X-Forwarded-For`. Ensure your reverse
  proxy appends the real client IP so rate limiting neither allows header
  spoofing nor triggers proxy-wide lockouts:
  - **Native host proxy** (such as staging with Gunicorn on `127.0.0.1:18000`
    behind host Apache): the default `127.0.0.1,::1` matches the loopback peer.
  - **Docker Compose behind a host reverse proxy** (`compose.yaml`): because
    Docker forwards host loopback traffic (`127.0.0.1:${APP_PORT:-8000}:8000`)
    across the bridge, the container sees the Compose network gateway IP (for
    example `172.18.0.1`), not `127.0.0.1`. Find the gateway with
    `docker network inspect <project>_default --format '{{(index .IPAM.Config 0).Gateway}}'`
    and set `DJANGO_TRUSTED_PROXIES` to that single IP. For safety, keep the
    published port bound to `127.0.0.1`, never trust broad private ranges (such
    as `172.16.0.0/12` or `0.0.0.0/0`), and ensure the host reverse proxy
    overwrites or appends `X-Forwarded-For` with the real client IP.
  - **Compose HTTPS preview** (`compose.preview.yaml`): Caddy is assigned a
    dedicated static IP on the internal `app` network (`PREVIEW_PROXY_IP`,
    default `172.30.250.2`) and `web` automatically sets
    `DJANGO_TRUSTED_PROXIES` to that Caddy-only address.

### Monitoring and recovery

The stored value `sent` means **Accepted by provider**. Look up the attempt's
provider message ID in Resend to investigate subsequent delivery or bounce
events. The app does not track inbox delivery. A timeout can leave acceptance
uncertain, so check provider history before retrying to avoid duplicates.

- **Logs**: The `ini_app.contact` logger records only `submission_id`,
  `stage` (`configuration`, `construction`, `delivery`, `status_update`),
  `outcome`, and `exception_class` (never visitor PII or raw exception text).
- **Admin inspection**: Open **Contact submissions** in Django Admin (read-only)
  to search leads, filter by status (`pending`, `sent`, `failed`, `disabled`),
  and inspect inline notification attempt history.
- **Retrying failed leads**: After resolving a provider or configuration issue,
  select failed submissions in Django Admin and run **Retry failed
  notifications**. Only superusers or staff with the
  `ini_app.retry_contact_notification` permission can run this action. Only
  `failed` submissions are retried, and an atomic status claim updates
  `updated_at` and prevents duplicate retries.
- **Recovering stale pending leads**: If a worker is interrupted after claiming
  a submission or a database status write fails after an attempt, a submission
  can remain `pending`. The `ini_app.contact` logger records the actual
  API result (`stage=delivery`, `outcome=sent` or `outcome=failed`) before
  persisting status so you can verify what happened. Once a `pending`
  submission is older than 15 minutes (`updated_at`), an operator with
  `ini_app.retry_contact_notification` can select it in Django Admin and run
  **Mark stale pending submissions as failed (15+ min)**. The confirmation
  screen warns about duplicate emails and requires explicit verification that
  you checked Resend, the recipient inbox and `ini_app.contact` logs first. Recovery
  never sends email automatically and skips fresh `pending` submissions; run
  **Retry failed notifications** afterward if delivery is still needed.

### Local cache limitations

Contact rate limiting (5 submissions per trusted client IP per 10 minutes) uses
Django's default `LocMemCache`. Because `LocMemCache` is in-memory and
per-process, rate-limit counters reset on restart and are not shared across
multiple Gunicorn workers. Run a single worker or configure a shared cache
backend (such as Redis or Memcached) if strict cross-worker rate limiting is
required.
