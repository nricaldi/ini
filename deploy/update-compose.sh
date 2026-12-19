#!/usr/bin/env bash
set -euo pipefail
umask 077

if (( $# != 1 )); then
    echo "Usage: $0 <staging|prod>" >&2
    exit 2
fi

env_name=$1
case "$env_name" in
    staging|prod) ;;
    *)
        echo "Environment must be 'staging' or 'prod' (got '$env_name')." >&2
        exit 2
        ;;
esac

base="${INI_BASE_DIR:-/srv/ini}/$env_name"
project="ini-$env_name"
env_file="$base/.env"
compose_override="compose.${env_name}.yaml"
revision=$(cat revision)
image_tag="${revision:0:12}"
image_ref="ini-web:${image_tag}"
incoming="$PWD/app.tar"

test -f "$env_file"
test -d "$base/state"
test -d "$base/state/staticfiles"
test -d "$base/backups"

exec 9>"$base/deploy.lock"
flock -n 9 || { echo "Another $env_name deploy is running." >&2; exit 1; }

set -a
# shellcheck source=/dev/null
source "$env_file"
set +a

test -n "${APP_STATE_DIR:-}"
test -n "${DJANGO_ALLOWED_HOSTS:-}"
db_path="${APP_STATE_DIR%/}/db.sqlite3"
health_host="${DJANGO_ALLOWED_HOSTS%%,*}"

mkdir -p "$base/releases"
timestamp=$(date -u +%Y%m%dT%H%M%SZ)
release=$(mktemp -d "$base/releases/${timestamp}-${image_tag}.XXXXXX")
previous_release=""
if [[ -L $base/current ]]; then
    previous_release=$(readlink -f "$base/current" || true)
fi
backup_file=""
started_update=false
traffic_started=false

image_tag_for() {
    local dir=$1
    if [[ -f $dir/revision ]]; then
        local rev
        rev=$(cat "$dir/revision")
        printf '%s\n' "${rev:0:12}"
    else
        printf 'local\n'
    fi
}

compose_in() {
    local dir=$1
    shift
    local tag
    tag=$(image_tag_for "$dir")
    (
        cd "$dir"
        APP_IMAGE_TAG="$tag" docker compose --project-name "$project" --env-file "$env_file" \
            -f compose.yaml -f "$compose_override" "$@"
    )
}

copy_database() {
    python3 - "$1" "$2" <<'PY'
import sqlite3
import sys
from contextlib import closing

with closing(sqlite3.connect(sys.argv[1])) as source:
    with closing(sqlite3.connect(sys.argv[2])) as destination:
        source.backup(destination)
PY
}

no_new_user_writes() {
    python3 - "$1" "$2" <<'PY'
import os
import sqlite3
import sys
from contextlib import closing

before_path, after_path = sys.argv[1], sys.argv[2]
tables = ('ini_app_contactsubmission', 'ini_app_testimonial')

def snapshot_rows(path):
    if not path or not os.path.exists(path) or os.path.getsize(path) == 0:
        return {table: [] for table in tables}
    result = {}
    with closing(sqlite3.connect(f'file:{path}?mode=ro', uri=True)) as conn:
        for table in tables:
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                (table,),
            ).fetchone()
            if not exists:
                result[table] = []
            else:
                result[table] = conn.execute(f'SELECT * FROM "{table}" ORDER BY id').fetchall()
    return result

before = snapshot_rows(before_path)
after = snapshot_rows(after_path)
sys.exit(0 if before == after else 1)
PY
}

restore_previous_release() {
    if [[ -n $previous_release && -d $previous_release ]]; then
        local prev_tag
        prev_tag=$(image_tag_for "$previous_release")
        echo "Restoring previous release from $previous_release (image ini-web:${prev_tag})." >&2
        compose_in "$previous_release" run -T --rm --no-deps web \
            python manage.py collectstatic --clear --noinput --verbosity 0 || true
        compose_in "$previous_release" up -d --no-build web || true
    fi
}

rollback_on_error() {
    local result=$?
    if (( result == 0 )); then return; fi
    echo "Deploy failed for $env_name ($revision)." >&2
    if ! "$started_update"; then
        rm -rf -- "$release"
        return
    fi

    compose_in "$release" stop web || true

    if "$traffic_started"; then
        local poststart_backup=""
        if [[ -s $db_path ]]; then
            poststart_backup="$base/backups/db.failed-poststart.${timestamp}.${image_tag}.sqlite3"
            copy_database "$db_path" "${poststart_backup}.new"
            mv -- "${poststart_backup}.new" "$poststart_backup"
            echo "Saved post-start SQLite snapshot to $poststart_backup." >&2
        fi
        if [[ -n $poststart_backup ]] && ! no_new_user_writes "$backup_file" "$poststart_backup"; then
            echo "WARNING: New ContactSubmission or Testimonial rows were written after startup." >&2
            echo "Refusing to overwrite $db_path with predeploy backup ($backup_file) so no leads are lost." >&2
            echo "Export leads before restoring, e.g.:" >&2
            echo "  python3 -c \"import sqlite3; print(sqlite3.connect('$poststart_backup').execute('SELECT * FROM ini_app_contactsubmission').fetchall())\"" >&2
            return
        fi
    fi

    if [[ -n $backup_file && -s $backup_file ]]; then
        echo "Restoring SQLite database from $backup_file." >&2
        copy_database "$backup_file" "$db_path"
    fi
    restore_previous_release
}
trap rollback_on_error EXIT
trap 'exit 1' HUP INT TERM

(umask 022 && tar -xf "$incoming" -C "$release")
chmod -R a+rX "$release"
printf '%s\n' "$revision" > "$release/revision"

compose_in "$release" config --quiet
if docker image inspect "$image_ref" >/dev/null 2>&1; then
    echo "Reusing existing image $image_ref."
else
    compose_in "$release" build web
fi

compose_in "$release" run -T --rm --no-deps web python - "$env_name" <<'PY'
import os
import sys

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'ini_services.settings')
import django
from django.conf import settings
from django.core.management import call_command

django.setup()
call_command('check')

env_name = sys.argv[1]
assert not settings.DEBUG, 'DJANGO_DEBUG must be disabled'
if env_name == 'staging':
    assert settings.DISABLE_CONTACT_EMAIL, 'staging must disable contact email'
    assert not settings.ANYMAIL.get('RESEND_API_KEY'), 'staging must not receive RESEND_API_KEY'
else:
    assert not settings.DISABLE_CONTACT_EMAIL, 'prod must enable contact email'
    assert settings.ANYMAIL.get('RESEND_API_KEY'), 'prod requires RESEND_API_KEY'
    assert settings.DEFAULT_FROM_EMAIL, 'prod requires DJANGO_DEFAULT_FROM_EMAIL'
    assert settings.CONTACT_RECIPIENT_EMAIL, 'prod requires DJANGO_CONTACT_RECIPIENT_EMAIL'
PY

started_update=true
compose_in "$release" stop web || true

if [[ -s $db_path ]]; then
    backup_file="$base/backups/db.${timestamp}.${image_tag}.sqlite3"
    copy_database "$db_path" "${backup_file}.new"
    mv -- "${backup_file}.new" "$backup_file"
fi

compose_in "$release" run -T --rm --no-deps web python manage.py migrate --noinput
compose_in "$release" run -T --rm --no-deps web python manage.py collectstatic --clear --noinput --verbosity 0

# Pre-traffic boot check on container loopback port 18080 (unreachable from Caddy)
# so failures here roll back cleanly before any live writes are possible.
compose_in "$release" run -T --rm --no-deps web python - "$health_host" <<'PY'
import subprocess
import sys
import time
import urllib.request

host = sys.argv[1]
proc = subprocess.Popen([
    'gunicorn',
    '--workers', '1',
    '--bind', '127.0.0.1:18080',
    'ini_services.wsgi:application',
])
try:
    deadline = time.monotonic() + 15
    last_error = None
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f'gunicorn exited early with code {proc.returncode}')
        try:
            req = urllib.request.Request(
                'http://127.0.0.1:18080/',
                headers={'Host': host, 'X-Forwarded-Proto': 'https'},
            )
            with urllib.request.urlopen(req, timeout=2) as resp:
                body = resp.read().decode('utf-8', errors='replace')
                if resp.status == 200 and '<title>INI Services</title>' in body:
                    sys.exit(0)
                last_error = f'status={resp.status}'
        except Exception as exc:
            last_error = exc
        time.sleep(0.5)
    raise RuntimeError(f'pre-traffic boot check failed: {last_error}')
finally:
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
PY

traffic_started=true
compose_in "$release" up -d --no-build web

for _ in {1..20}; do
    if compose_in "$release" exec -T web python - "$health_host" <<'PY'
import sys
import urllib.request

req = urllib.request.Request(
    'http://127.0.0.1:8000/',
    headers={'Host': sys.argv[1], 'X-Forwarded-Proto': 'https'},
)
with urllib.request.urlopen(req, timeout=2) as resp:
    body = resp.read().decode('utf-8', errors='replace')
    assert resp.status == 200 and '<title>INI Services</title>' in body
PY
    then
        ln -sfn -- "$release" "$base/current"
        printf '%s\n' "$revision" > "$base/revision"
        if [[ -n $backup_file ]]; then
            printf 'Deployed %s (%s, image %s). Predeploy SQLite backup: %s\n' "$env_name" "$revision" "$image_ref" "$backup_file"
        else
            printf 'Deployed %s (%s, image %s).\n' "$env_name" "$revision" "$image_ref"
        fi
        exit 0
    fi
    sleep 1
done

echo "$env_name did not pass its post-start container health check." >&2
exit 1
