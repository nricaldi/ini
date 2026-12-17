#!/usr/bin/env bash
set -euo pipefail
umask 077

base="$HOME/ini-staging"
service=ini-staging.service
runtime="$base/runtime/python/bin/python3"
revision=$(cat revision)
incoming="$PWD/app.tar"

exec 9>"$base/deploy.lock"
flock -n 9 || { echo 'Another staging deploy is running.' >&2; exit 1; }

set -a
source "$base/staging.env"
set +a
test "${DJANGO_DISABLE_CONTACT_EMAIL:-}" = 1
test "$DJANGO_DB_PATH" = "$base/state/db.sqlite3"
test "$DJANGO_STATIC_ROOT" = "$base/state/staticfiles"
test -f "$DJANGO_DB_PATH"
test -d "$DJANGO_STATIC_ROOT"

mkdir -p "$base/releases"
release=$(mktemp -d "$base/releases/${revision:0:12}.XXXXXX")
previous="$release/previous"
mkdir "$release/app" "$previous"
started_update=false

copy_database() {
    "$runtime" - "$1" "$2" <<'PY'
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
    echo "Staging deploy failed for $revision." >&2
    if ! "$started_update"; then
        rm -rf -- "$release"
        return
    fi

    echo "Restoring the previous staging release from $previous." >&2
    systemctl --user stop "$service"
    if [[ -s $previous/db.sqlite3 ]]; then
        copy_database "$previous/db.sqlite3" "$DJANGO_DB_PATH"
    fi
    for item in app venv; do
        if [[ -e $previous/$item || -L $previous/$item ]]; then
            rm -f -- "$base/$item"
            mv -- "$previous/$item" "$base/$item"
        fi
    done
    if [[ -d $previous/staticfiles ]]; then
        if [[ -d $DJANGO_STATIC_ROOT ]]; then
            mv -- "$DJANGO_STATIC_ROOT" "$release/failed-staticfiles"
        fi
        mv -- "$previous/staticfiles" "$DJANGO_STATIC_ROOT"
    fi
    cp -- "$previous/revision" "$base/revision"
    systemctl --user start "$service"
}
trap rollback_on_error EXIT
trap 'exit 1' HUP INT TERM

tar -xf "$incoming" -C "$release/app"
"$runtime" -m venv "$release/venv"
python="$release/venv/bin/python"
"$python" -m pip install --quiet --no-cache-dir -r "$release/app/requirements-deploy.txt"
cd "$release/app"
"$python" manage.py check
"$python" manage.py shell -c 'from django.conf import settings; assert settings.DISABLE_CONTACT_EMAIL'

# Copy the existing tree so Apache's default ACLs are inherited by new assets.
cp -a -- "$DJANGO_STATIC_ROOT" "$release/staticfiles"
DJANGO_STATIC_ROOT="$release/staticfiles" "$python" manage.py collectstatic --clear --noinput --verbosity 0

cp -- "$base/revision" "$previous/revision"
started_update=true
systemctl --user stop "$service"
copy_database "$DJANGO_DB_PATH" "$previous/db.sqlite3.new"
mv -- "$previous/db.sqlite3.new" "$previous/db.sqlite3"
"$python" manage.py migrate --noinput

for item in app venv; do
    mv -- "$base/$item" "$previous/$item"
    ln -s -- "$release/$item" "$base/$item"
done
mv -- "$DJANGO_STATIC_ROOT" "$previous/staticfiles"
mv -- "$release/staticfiles" "$DJANGO_STATIC_ROOT"
systemctl --user start "$service"

for attempt in {1..10}; do
    if curl --fail --silent --max-time 2 -H 'Host: staging.iniservices.com' \
        http://127.0.0.1:18000/ -o "$release/health.html" &&
        grep -Fq '<title>INI Services</title>' "$release/health.html"; then
        printf '%s\n' "$revision" > "$base/revision"
        printf 'Deployed %s. Previous release and database saved in %s.\n' "$revision" "$previous"
        exit 0
    fi
    sleep 1
done
echo 'Staging did not pass its localhost health check.' >&2
exit 1
