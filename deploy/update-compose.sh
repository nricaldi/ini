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

base="/srv/ini/$env_name"
project="ini-$env_name"
env_file="$base/.env"
compose_override="compose.${env_name}.yaml"
revision=$(cat revision)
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
release=$(mktemp -d "$base/releases/${timestamp}-${revision:0:12}.XXXXXX")
previous_release=""
if [[ -L $base/current ]]; then
    previous_release=$(readlink -f "$base/current" || true)
fi
backup_file=""
started_update=false

compose_in() {
    local dir=$1
    shift
    (
        cd "$dir"
        docker compose --project-name "$project" --env-file "$env_file" \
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

rollback_on_error() {
    local result=$?
    if (( result == 0 )); then return; fi
    echo "Deploy failed for $env_name ($revision)." >&2
    if ! "$started_update"; then
        rm -rf -- "$release"
        return
    fi

    compose_in "$release" stop web || true
    if [[ -n $backup_file && -s $backup_file ]]; then
        echo "Restoring SQLite database from $backup_file." >&2
        copy_database "$backup_file" "$db_path"
    fi
    if [[ -n $previous_release && -d $previous_release ]]; then
        echo "Restoring previous release from $previous_release." >&2
        compose_in "$previous_release" run --rm --no-deps web \
            python manage.py collectstatic --clear --noinput --verbosity 0 || true
        compose_in "$previous_release" up -d --no-build web || true
    fi
}
trap rollback_on_error EXIT
trap 'exit 1' HUP INT TERM

tar -xf "$incoming" -C "$release"

compose_in "$release" config --quiet
compose_in "$release" build web
compose_in "$release" run --rm --no-deps web python manage.py check

if [[ $env_name == staging ]]; then
    compose_in "$release" run --rm --no-deps web python manage.py shell -c '
from django.conf import settings
assert not settings.DEBUG
assert settings.DISABLE_CONTACT_EMAIL
assert not settings.ANYMAIL.get("RESEND_API_KEY")
'
else
    compose_in "$release" run --rm --no-deps web python manage.py shell -c '
from django.conf import settings
assert not settings.DEBUG
assert not settings.DISABLE_CONTACT_EMAIL
assert settings.ANYMAIL.get("RESEND_API_KEY")
assert settings.DEFAULT_FROM_EMAIL
assert settings.CONTACT_RECIPIENT_EMAIL
'
fi

started_update=true
compose_in "$release" stop web || true

if [[ -s $db_path ]]; then
    backup_file="$base/backups/db.${timestamp}.${revision:0:12}.sqlite3"
    copy_database "$db_path" "${backup_file}.new"
    mv -- "${backup_file}.new" "$backup_file"
fi

compose_in "$release" run --rm --no-deps web python manage.py migrate --noinput
compose_in "$release" run --rm --no-deps web python manage.py collectstatic --clear --noinput --verbosity 0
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
            printf 'Deployed %s (%s). Predeploy SQLite backup: %s\n' "$env_name" "$revision" "$backup_file"
        else
            printf 'Deployed %s (%s).\n' "$env_name" "$revision"
        fi
        exit 0
    fi
    sleep 1
done

echo "$env_name did not pass its container health check." >&2
exit 1
