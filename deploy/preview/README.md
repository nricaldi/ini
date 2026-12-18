# Private HTTPS staging preview

Use a small, separate Linux VM with Docker Engine and Docker Compose 2.24.4
or later. An existing isolated VM is suitable if it has a dedicated public
hostname, inbound TCP 80 and 443 for Caddy, and outbound HTTPS for images and
certificate issuance. A new VM keeps the preview's listeners, storage, and
failures away from the live Linode. Start with 1 vCPU and 1 GB RAM for light
review traffic, and check memory and disk use during the first build.

Confirm the preview VM, hostname, and authorization for the deployment and
any DNS changes before activating it. Point a DNS A record at the preview VM.
Add an AAAA record only if the VM accepts connections over IPv6. Allow SSH
through your normal management access. Caddy handles public TLS and redirects
HTTP to HTTPS. Browsers on both Wi-Fi and mobile data can sign in with the
same preview credentials.

## Configure the preview

From a trusted checkout, fetch `staging` and select a reviewed commit whose
deployment smoke tests passed. Export only the files the preview needs. The
bundle excludes Git history, the tracked legacy SQLite database, and Python
bytecode.

```sh
git fetch origin staging
revision=$(git rev-parse origin/staging)
git archive --format=tar --output="ini-preview-$revision.tar" "$revision" -- \
  .dockerignore .env.preview.example Dockerfile compose.yaml compose.preview.yaml \
  deploy/preview manage.py requirements.txt requirements-deploy.txt ini_app ini_services \
  ':(exclude,glob)**/__pycache__/**' ':(exclude,glob)**/*.pyc'
```

Transfer the tar archive to the preview VM. As a non-root deployment user
with Docker access, set `revision` to the exported commit SHA and extract
the archive into its own release directory.

```sh
sudo install -d -m 0755 -o "$(id -u)" -g "$(id -g)" /srv/ini-preview
mkdir -p "/srv/ini-preview/releases/$revision"
tar -xf "ini-preview-$revision.tar" -C "/srv/ini-preview/releases/$revision"
cd "/srv/ini-preview/releases/$revision"
```

Use this wrapper from the release directory for all preview operations.

```sh
preview() {
  docker compose --project-name ini-preview --env-file /srv/ini-preview/.env.preview \
    -f compose.yaml -f compose.preview.yaml "$@"
}

umask 077
test -e /srv/ini-preview/.env.preview || cp .env.preview.example /srv/ini-preview/.env.preview
chmod 600 /srv/ini-preview/.env.preview
sudo install -d -m 0755 -o "$(id -u)" -g "$(id -g)" \
  /srv/ini-preview/state /srv/ini-preview/state/media /srv/ini-preview/state/staticfiles
```

Edit `/srv/ini-preview/.env.preview` locally on the VM. Set `PREVIEW_HOST` to the DNS hostname
alone, `PREVIEW_STATE_DIR` to the dedicated absolute state path, and `APP_UID`
and `APP_GID` to `id -u` and `id -g`. Generate a fresh `PREVIEW_SECRET_KEY`
with `openssl rand -hex 32`. Choose a preview username and a long random
password. Run `docker run --rm -it caddy:2-alpine caddy hash-password` and
enter the password at the prompt. Paste the hash inside single quotes in
`PREVIEW_PASSWORD_HASH` to preserve the bcrypt dollar signs. Share the
plaintext preview password through a password manager. Keep the password,
hash, and Django secret out of Git and shell history.

Start with empty state. Migrations create a fresh SQLite database. Use an
admin account unique to the preview and add only synthetic reviews and
uploads. The application handles contact submissions without connecting to
Resend. The app container uses an internal network, and only the proxy publishes
ports. Caddy gets a dedicated static address on the internal `app` network
(`PREVIEW_PROXY_IP`, default `172.30.250.2`), and `web` sets
`DJANGO_TRUSTED_PROXIES` to that Caddy-only IP so per-visitor contact rate
limiting works without trusting a broad subnet. Override `PREVIEW_APP_SUBNET`,
`PREVIEW_APP_IP_RANGE`, `PREVIEW_APP_GATEWAY`, and `PREVIEW_PROXY_IP` in
`.env.preview` only if `172.30.250.0/28` conflicts with an existing network on
the host. Caddy requires the preview login for Django, static assets, and
uploads. Django admin has its own sign-in behind that login.

## Deploy and verify

```sh
preview config --quiet
preview build web
preview run --rm --no-deps web python manage.py check
preview run --rm --no-deps web python manage.py migrate --noinput
preview run --rm --no-deps web python manage.py collectstatic --noinput
preview run --rm --no-deps web python manage.py createsuperuser
preview run --rm --no-deps proxy caddy validate --config /etc/caddy/Caddyfile
preview up -d --no-build
preview ps
preview logs --tail=50 proxy web
```

1. From the laptop, open the HTTP URL and confirm it redirects to HTTPS with
   a trusted certificate. In a private window, confirm `/`, `/gallery`,
   `/admin/`, `/static/style/index.css`, and a known synthetic `/media/` file
   all prompt for the preview password. Cancel the prompt and confirm no
   content is shown.
2. Sign in with the preview credentials. Confirm home, gallery, CSS, and the
   admin sign-in render. Sign in to Django admin, add a synthetic gallery
   image, and check that the gallery loads the uploaded image. Submit the
   contact form with synthetic details and confirm its success state.
3. Turn off Wi-Fi on the phone and repeat the HTTPS and preview sign-in checks
   over mobile data. Confirm that `preview ps` lists published ports only for
   `proxy`, and review the web and proxy logs for errors.

## Update, rotate credentials, or stop

Record the running revision and export and extract the reviewed update from
`staging`. Run `preview down` from the current release before migrating, and
take a copy of the preview state directory while it is stopped if the test
data matters. From the new release directory, repeat the deploy commands,
skipping `createsuperuser` once the test admin exists. To roll back, stop
the preview, return to the previous release directory, restore its matching
state if the schema changed, rebuild, and repeat verification. For a code rollback, run
`collectstatic --clear --noinput` while the preview is stopped.

To rotate the preview password, update the bcrypt hash and run
`preview up -d --no-deps --force-recreate proxy`. Confirm the old password
fails in a new private window. `preview down` stops access and retains the test
state and Caddy certificate volumes.
