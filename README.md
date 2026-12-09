# INI Services

The site uses Django 5.2 LTS templates, SQLite, and Gmail SMTP. Docker Compose
provides the same Python environment locally and on the server.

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
image after editing source. Set `EMAIL_USER` and `EMAIL_PASS` in `.env` only
when intentionally testing delivery. The legacy contact form sends to the
recipient configured in the application.

For a native development setup, use Python 3.11, create a virtual environment,
install `requirements.txt`, and use `manage.py` directly. Set
`DJANGO_DB_PATH` to a local path such as `state/db.sqlite3` before migrating
so you don't modify the database tracked in Git. Set environment variables in
your shell for native runs.

## Private staging preview

See the [staging preview runbook](deploy/preview/README.md) for a private
HTTPS preview of `staging` with its own test data.

## Deploy on Linode

Before migrating the live site, identify the running release, proxy, SQLite
file and media directory. Use SQLite's backup API or stop writes while taking
the database backup. Back up uploaded media and rehearse restoring both in a
restricted recovery environment. Use production data from the server rather
than the SQLite file in the repo. When upgrading from Django 3.0, plan to sign in to the admin
again because the old session format is unsupported.

On a host with Docker Compose, check out a specific Git revision. Create a
persistent state directory outside the checkout and set its owner to the
numeric UID/GID used by the container. Set these in the deploy shell or in
the checkout's `.env`:

- `APP_STATE_DIR` — absolute path to the persistent directory.
- `APP_UID` and `APP_GID` — IDs of its owner.
- `APP_PORT` — loopback port for the proxy, default `8000`.
- `DJANGO_DEBUG=0`, `DJANGO_ALLOWED_HOSTS` (comma-separated public hostnames),
  and a fresh, private `DJANGO_SECRET_KEY`.
- `EMAIL_USER` and `EMAIL_PASS` — current SMTP credentials.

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
