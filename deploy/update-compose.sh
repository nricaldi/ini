#!/usr/bin/env bash
set -euo pipefail
umask 077

(( $# == 1 )) && [[ $1 == staging || $1 == prod ]] || { echo "Usage: $0 <staging|prod>" >&2; exit 2; }
env_name=$1

root_dir="${INI_BASE_DIR:-/srv/ini}"
base="$root_dir/$env_name"
project="ini-$env_name"
env_file="$base/.env"
compose_override="compose.${env_name}.yaml"
revision=$(cat revision)
image_tag="${revision:0:12}"
image_ref="ini-web:${image_tag}"
incoming="$PWD/app.tar"

for path in "$base/state" "$base/state/staticfiles" "$base/backups"; do test -d "$path"; done
test -f "$env_file"

exec 7>"$root_dir/.deploy.lock"
flock -n 7 || { echo "Host deploy lock ($root_dir/.deploy.lock) is held by another operation." >&2; exit 1; }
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
previous_release=$([[ -L $base/current ]] && readlink -f "$base/current" || true)
backup_file="" probe_body="" probe_hdrs="" static_stage="" stopped_writer=false

compose() {
    (cd "$release" && APP_IMAGE_TAG="$image_tag" docker compose --project-name "$project" \
        --env-file "$env_file" -f compose.yaml -f "$compose_override" "$@")
}

running_web_ids() {
    docker ps -q \
        --filter "label=com.docker.compose.project=$project" \
        --filter "label=com.docker.compose.service=web"
}

on_error() {
    local rc=$?
    rm -f -- "$probe_body" "$probe_hdrs"
    [[ -n $static_stage && -d $static_stage ]] && rm -rf -- "$static_stage"
    if (( rc == 0 )); then return; fi
    echo "Deploy failed for $env_name ($revision)." >&2
    if ! "$stopped_writer"; then
        rm -rf -- "$release"
        return
    fi
    echo "Database was NOT automatically overwritten. Inspect state before rolling back." >&2
    echo "  Attempted release: $release (image $image_ref)" >&2
    [[ -n $backup_file ]] && echo "  Predeploy SQLite backup: $backup_file" >&2
    if [[ -n $previous_release && -f $previous_release/revision ]]; then
        echo "  Last verified release: $previous_release (image ini-web:$(cut -c1-12 "$previous_release/revision"))" >&2
    fi
}
trap on_error EXIT
trap 'exit 1' HUP INT TERM

(umask 022 && tar -xf "$incoming" -C "$release")
chmod -R a+rX "$release"
printf '%s\n' "$revision" > "$release/revision"

compose config --quiet
if docker image inspect "$image_ref" >/dev/null 2>&1; then
    echo "Reusing existing image $image_ref."
else
    # Serialize host builds across staging and prod on the 1 GB / 1 vCPU Nanode.
    (
        exec 8>"$root_dir/.build.lock"
        flock 8
        docker image inspect "$image_ref" >/dev/null 2>&1 || compose build web
    )
fi

compose run -T --rm --no-deps web python - "$env_name" <<'PY'
import os, sys
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'ini_services.settings')
import django
from django.conf import settings
from django.core.management import call_command

django.setup()
call_command('check')
assert not settings.DEBUG, 'DJANGO_DEBUG must be disabled'
if sys.argv[1] == 'staging':
    assert settings.DISABLE_CONTACT_EMAIL and not settings.ANYMAIL.get('RESEND_API_KEY')
else:
    assert not settings.DISABLE_CONTACT_EMAIL
    assert settings.ANYMAIL.get('RESEND_API_KEY') and settings.DEFAULT_FROM_EMAIL and settings.CONTACT_RECIPIENT_EMAIL
PY

stopped_writer=true
running_ids=$(running_web_ids)
if [[ -n $running_ids ]]; then
    compose stop web
    running_ids=$(running_web_ids)
    [[ -z $running_ids ]] || { echo "Refusing to continue: $project web container is still running." >&2; exit 1; }
fi

if [[ -s $db_path ]]; then
    backup_file="$base/backups/db.${timestamp}.${image_tag}.sqlite3"
    python3 - "$db_path" "${backup_file}.new" <<'PY'
import sqlite3, sys
from contextlib import closing
with closing(sqlite3.connect(sys.argv[1])) as src, closing(sqlite3.connect(sys.argv[2])) as dst:
    src.backup(dst)
PY
    mv -- "${backup_file}.new" "$backup_file"
fi

compose run -T --rm --no-deps web python manage.py migrate --noinput
static_stage=$(mktemp -d "${APP_STATE_DIR%/}/.staticfiles-stage.XXXXXX")
if [[ $(id -u) -eq 0 ]]; then
    chown "${APP_UID:-1000}:${APP_GID:-1000}" "$static_stage"
fi
chmod 0700 "$static_stage"
compose run -T --rm --no-deps -e "DJANGO_STATIC_ROOT=/state/$(basename "$static_stage")" \
    web python manage.py collectstatic --clear --noinput --verbosity 0
python3 - "$static_stage" "${APP_STATE_DIR%/}/staticfiles" <<'PY'
import os, shutil, sys

src_root, dst_root = sys.argv[1], sys.argv[2]
for entry in os.listdir(dst_root):
    p = os.path.join(dst_root, entry)
    if os.path.isdir(p) and not os.path.islink(p):
        shutil.rmtree(p)
    else:
        os.unlink(p)
for entry in os.listdir(src_root):
    src = os.path.join(src_root, entry)
    dst = os.path.join(dst_root, entry)
    if os.path.isdir(src):
        shutil.copytree(src, dst)
    else:
        shutil.copy2(src, dst)
PY
rm -rf -- "$static_stage"
static_stage=""
chmod -R a+rX "${APP_STATE_DIR%/}/staticfiles"
compose up -d --no-build web

wait_container() {
    for _ in {1..20}; do
        if compose exec -T web python - "$health_host" <<'PY'
import sys, urllib.request
req = urllib.request.Request('http://127.0.0.1:8000/', headers={'Host': sys.argv[1], 'X-Forwarded-Proto': 'https'})
with urllib.request.urlopen(req, timeout=2) as resp:
    assert resp.status == 200 and '<title>INI Services</title>' in resp.read().decode('utf-8', errors='replace')
PY
        then return 0; fi
        sleep 1
    done
    echo "$env_name did not pass its container health check." >&2
    return 1
}

if [[ ${INI_SKIP_PUBLIC_TLS:-0} == 1 ]]; then
    wait_container
else
    curl_args=(--silent --show-error --max-time 5 --resolve "${health_host}:443:127.0.0.1")
    [[ -n ${HEALTHCHECK_CACERT:-} ]] && curl_args+=(--cacert "$HEALTHCHECK_CACERT")
    probe_body=$(mktemp)
    probe_hdrs=$(mktemp)

    if [[ $env_name == prod ]]; then
        curl --fail --retry 15 --retry-all-errors --retry-max-time 30 "${curl_args[@]}" "https://${health_host}/" -o "$probe_body"
        grep -Fq '<title>INI Services</title>' "$probe_body"
        curl --fail "${curl_args[@]}" "https://${health_host}/static/style/index.css" -o /dev/null
    else
        wait_container
        for path in / /static/style/index.css; do
            status=$(curl --retry 5 --retry-connrefused "${curl_args[@]}" -D "$probe_hdrs" -o /dev/null -w '%{http_code}' "https://${health_host}${path}")
            test "$status" = 401
            grep -iFq 'x-robots-tag: noindex, nofollow' "$probe_hdrs"
        done
    fi
fi

ln -sfn -- "$release" "$base/current"
printf 'Deployed %s (%s, image %s).%s\n' "$env_name" "$revision" "$image_ref" \
    "${backup_file:+ Predeploy SQLite backup: $backup_file}"
