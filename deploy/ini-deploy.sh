#!/usr/bin/env bash
set -euo pipefail
umask 077

# Sanitize execution environment before touching arguments, locks, or Docker.
export PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
export LC_ALL="C"
IFS=$' \t\n'
unset BASH_ENV ENV CDPATH
for _var in $(compgen -v DOCKER_ || true) $(compgen -v COMPOSE_ || true); do
    unset "$_var"
done
unset _var

usage() {
    echo "Usage: $0 <staging|prod> -- <image-ref> <commit-sha> [release-tag]" >&2
    exit 2
}

(( $# == 3 )) || usage
env_name=$1
[[ $env_name == staging || $env_name == prod ]] || usage
[[ $2 == -- ]] || usage
raw_cmd=$3

if [[ $raw_cmd == *$'\n'* || $raw_cmd == *$'\r'* ]]; then
    echo "Invalid deploy command: embedded newline rejected." >&2
    exit 2
fi

cmd_re='^(ghcr\.io/nricaldi/ini@sha256:[0-9a-f]{64}) ([0-9a-f]{40})( ([0-9A-Za-z._-]{1,64}))?$'
if [[ ! $raw_cmd =~ $cmd_re ]]; then
    echo "Invalid deploy command: expected 'ghcr.io/nricaldi/ini@sha256:<64-hex> <40-hex> [tag]'." >&2
    exit 2
fi

image_ref="${BASH_REMATCH[1]}"
revision="${BASH_REMATCH[2]}"
release_tag="${BASH_REMATCH[4]:-}"
short_sha="${revision:0:12}"

skip_tls="${INI_SKIP_PUBLIC_TLS:-0}"
case "$skip_tls" in
    0|1) ;;
    *)
        echo "INI_SKIP_PUBLIC_TLS must be '0' or '1' (got '$skip_tls')." >&2
        exit 2
        ;;
esac

pull_timeout="${INI_DOCKER_PULL_TIMEOUT:-180}"
lock_timeout="${INI_LOCK_TIMEOUT:-300}"
disk_reserve_bytes="${INI_DISK_RESERVE_BYTES:-1073741824}"
for _num_name in pull_timeout lock_timeout disk_reserve_bytes; do
    if [[ ! ${!_num_name} =~ ^[0-9]+$ ]]; then
        echo "Invalid numeric configuration for ${_num_name}: '${!_num_name}'." >&2
        exit 2
    fi
done
unset _num_name

image_repo="ghcr.io/nricaldi/ini"
pull_ref="$image_ref"
test_registry="${INI_TEST_REGISTRY:-}"
if [[ -n $test_registry ]]; then
    if [[ ! $test_registry =~ ^(127\.0\.0\.1|localhost):[0-9]{1,5}$ ]]; then
        echo "INI_TEST_REGISTRY must be a loopback host:port (got '$test_registry')." >&2
        exit 2
    fi
    image_repo="${test_registry}/nricaldi/ini"
    pull_ref="${image_repo}@${image_ref#*@}"
fi

map_image_ref_to_pull_ref() {
    local ref=$1
    if [[ -n $test_registry && $ref == ghcr.io/nricaldi/ini@sha256:* ]]; then
        printf '%s@%s\n' "$image_repo" "${ref#*@}"
    else
        printf '%s\n' "$ref"
    fi
}

root_dir="${INI_BASE_DIR:-/srv/ini}"
compose_dir="${INI_COMPOSE_DIR:-$root_dir/compose}"
base="$root_dir/$env_name"
project="ini-$env_name"
env_file="$base/.env"
compose_override="compose.${env_name}.yaml"

test -d "$root_dir" || { echo "Missing base directory: $root_dir" >&2; exit 1; }
test -d "$compose_dir" || { echo "Missing compose directory: $compose_dir" >&2; exit 1; }
test -f "$compose_dir/compose.yaml" || { echo "Missing $compose_dir/compose.yaml" >&2; exit 1; }
test -f "$compose_dir/$compose_override" || { echo "Missing $compose_dir/$compose_override" >&2; exit 1; }
test -f "$env_file" || { echo "Missing environment file: $env_file" >&2; exit 1; }
for path in "$base/state" "$base/state/staticfiles"; do
    test -d "$path" || { echo "Missing required directory: $path" >&2; exit 1; }
done

# Acquire host-wide deploy lock across both staging and prod.
exec 9>"$root_dir/.deploy.lock"
flock -w "$lock_timeout" 9 || {
    echo "Timed out waiting for host deploy lock ($root_dir/.deploy.lock)." >&2
    exit 1
}

read_env_value() {
    python3 - "$1" "$2" <<'PY'
import sys

path, target = sys.argv[1], sys.argv[2]
val = ""
with open(path, "r", encoding="utf-8") as fh:
    for raw in fh:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        if k.startswith("export "):
            k = k[7:].strip()
        if k != target:
            continue
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
            v = v[1:-1]
        val = v
print(val)
PY
}

read_meta_value() {
    local meta_file=$1 key=$2
    [[ -f $meta_file ]] || return 0
    awk -F= -v k="$key" '$1 == k { sub(/^[^=]*=/, ""); print; exit }' "$meta_file"
}

app_state_dir=$(read_env_value "$env_file" APP_STATE_DIR)
allowed_hosts=$(read_env_value "$env_file" DJANGO_ALLOWED_HOSTS)
app_uid=$(read_env_value "$env_file" APP_UID)
app_gid=$(read_env_value "$env_file" APP_GID)
app_uid="${app_uid:-1000}"
app_gid="${app_gid:-1000}"

test -n "$app_state_dir" || { echo "APP_STATE_DIR must be set in $env_file." >&2; exit 1; }
test -n "$allowed_hosts" || { echo "DJANGO_ALLOWED_HOSTS must be set in $env_file." >&2; exit 1; }
test -d "$app_state_dir" || { echo "APP_STATE_DIR does not exist: $app_state_dir" >&2; exit 1; }
test -d "${app_state_dir%/}/staticfiles" || { echo "Missing staticfiles directory: ${app_state_dir%/}/staticfiles" >&2; exit 1; }

db_path="${app_state_dir%/}/db.sqlite3"
static_dir="${app_state_dir%/}/staticfiles"
health_host="${allowed_hosts%%,*}"

staging_hc_user=""
staging_hc_pass=""
if [[ $env_name == staging ]]; then
    staging_hc_user=$(read_env_value "$env_file" STAGING_HEALTHCHECK_USER)
    staging_hc_pass=$(read_env_value "$env_file" STAGING_HEALTHCHECK_PASSWORD)
    if [[ ( -n $staging_hc_user && -z $staging_hc_pass ) || ( -z $staging_hc_user && -n $staging_hc_pass ) ]]; then
        echo "Both STAGING_HEALTHCHECK_USER and STAGING_HEALTHCHECK_PASSWORD must be set together in $env_file." >&2
        exit 1
    fi
fi

mkdir -p -m 0755 "$base/releases"
mkdir -p -m 0700 "$base/backups"
chmod 0700 "$base/backups"

previous_release=$([[ -L $base/current ]] && readlink -f "$base/current" || true)
previous_image_ref=""
if [[ -n $previous_release && -f $previous_release/metadata ]]; then
    previous_image_ref=$(read_meta_value "$previous_release/metadata" IMAGE_REF)
fi

timestamp=$(date -u +%Y%m%dT%H%M%SZ)
release=""
backup_file=""
predeploy_max_contact_id="0"
phase="init"
promoted=false
probe_body=""
probe_hdrs=""
probe_auth=""
static_stage_host=""
target_image_id=""

write_metadata() {
    [[ -n $release && -d $release ]] || return 0
    local tmp_meta="$release/.metadata.tmp.$$"
    {
        printf 'IMAGE_REF=%s\n' "$image_ref"
        printf 'REVISION=%s\n' "$revision"
        printf 'RELEASE_TAG=%s\n' "$release_tag"
        printf 'BACKUP_FILE=%s\n' "$backup_file"
        printf 'PREDEPLOY_MAX_CONTACT_ID=%s\n' "$predeploy_max_contact_id"
        printf 'PHASE=%s\n' "$phase"
    } > "$tmp_meta"
    mv -f -- "$tmp_meta" "$release/metadata"
}

set_phase() {
    phase=$1
    write_metadata
}

compose_with_image() {
    local img=$1
    shift
    (
        cd "$compose_dir" &&
        APP_IMAGE="$img" docker compose \
            --project-name "$project" \
            --env-file "$env_file" \
            -f compose.yaml -f "$compose_override" \
            "$@"
    )
}

compose() {
    compose_with_image "$pull_ref" "$@"
}

running_web_ids() {
    docker ps -q \
        --filter "label=com.docker.compose.project=$project" \
        --filter "label=com.docker.compose.service=web"
}

check_disk_space() {
    local stage_label=$1
    local db_bytes=0 f size static_bytes=0 avail_bytes required_bytes
    for f in "$db_path" "${db_path}-wal" "${db_path}-shm"; do
        if [[ -f $f ]]; then
            size=$(stat -c '%s' "$f")
            db_bytes=$((db_bytes + size))
        fi
    done
    if [[ -d $static_dir ]]; then
        static_bytes=$(du -sb "$static_dir" | awk '{print $1}')
    fi
    avail_bytes=$(df -B1 --output=avail "$base" | tail -n 1 | tr -d '[:space:]')
    required_bytes=$((2 * db_bytes + static_bytes + disk_reserve_bytes))
    if (( avail_bytes < required_bytes )); then
        echo "Insufficient disk space (${stage_label}) on $base: available=${avail_bytes}B, required=${required_bytes}B (2*db=${db_bytes}B + static=${static_bytes}B + reserve=${disk_reserve_bytes}B)." >&2
        return 1
    fi
}

on_error() {
    local rc=$?
    rm -f -- "${probe_body:-}" "${probe_hdrs:-}" "${probe_auth:-}"
    if [[ -n $backup_file ]]; then
        rm -f -- "${backup_file}.new"
    fi
    if [[ -n $static_stage_host && -d $static_stage_host ]]; then
        rm -rf -- "$static_stage_host"
    fi
    if (( rc == 0 )); then
        return 0
    fi

    local failed_phase="$phase"
    echo "Deploy failed for $env_name ($revision, $image_ref) during phase '$failed_phase'." >&2

    case "$failed_phase" in
        init|preflight)
            if [[ -n $release && -d $release ]]; then
                rm -rf -- "$release"
            fi
            echo "Live container and database were not modified." >&2
            return "$rc"
            ;;
        stopping_writer|backing_up|backed_up)
            phase="failed_${failed_phase}"
            write_metadata || true
            echo "Failure occurred before migrate; database was not modified." >&2
            if [[ -n $previous_image_ref ]]; then
                local prev_pull_ref
                prev_pull_ref=$(map_image_ref_to_pull_ref "$previous_image_ref")
                if docker image inspect "$prev_pull_ref" >/dev/null 2>&1; then
                    echo "Attempting automatic restart of previous verified image $previous_image_ref..." >&2
                    if compose_with_image "$prev_pull_ref" up -d --no-build --pull never web; then
                        echo "Restored previous verified container ($previous_image_ref)." >&2
                    else
                        echo "Automatic restart of previous verified image ($previous_image_ref) failed; manual intervention required." >&2
                    fi
                else
                    echo "Previous verified image ($previous_image_ref) is not present locally; manual restart required." >&2
                fi
            fi
            echo "  Failed release dir (preserved): $release" >&2
            echo "  BACKUP_FILE=${backup_file:-<none>}" >&2
            echo "  PREDEPLOY_MAX_CONTACT_ID=$predeploy_max_contact_id" >&2
            if [[ -n $previous_release ]]; then
                echo "  Current (last verified) release: $previous_release${previous_image_ref:+ (image $previous_image_ref)}" >&2
            fi
            return "$rc"
            ;;
        *)
            phase="failed_${failed_phase}"
            write_metadata || true
            echo "Database was NOT automatically overwritten. Inspect state before rolling back." >&2
            echo "  Failed phase: $failed_phase" >&2
            echo "  Failed release dir: $release (metadata: $release/metadata)" >&2
            echo "  Attempted image: $image_ref ($revision)" >&2
            echo "  BACKUP_FILE=${backup_file:-<none>}" >&2
            echo "  PREDEPLOY_MAX_CONTACT_ID=$predeploy_max_contact_id" >&2
            if [[ $promoted == true ]]; then
                echo "  Current release (already promoted): $release" >&2
                if [[ -n $previous_release ]]; then
                    echo "  Previous verified release: $previous_release${previous_image_ref:+ (image $previous_image_ref)}" >&2
                fi
            elif [[ -n $previous_release ]]; then
                echo "  Current (last verified) release: $previous_release" >&2
                echo "  Current (last verified) image: ${previous_image_ref:-<unknown>}" >&2
                echo "  Note: '$base/current' still points to the last verified release; read BACKUP_FILE and PREDEPLOY_MAX_CONTACT_ID from '$release/metadata'." >&2
            fi
            if [[ $failed_phase == starting || $failed_phase == verifying || $failed_phase == promoting ]]; then
                echo "  WARNING: 'up -d' already ran; live traffic may have written new ContactSubmission rows. Export leads > $predeploy_max_contact_id before restoring any backup." >&2
            fi
            return "$rc"
            ;;
    esac
}
trap on_error EXIT
trap 'exit 1' HUP INT TERM

# 1. Pre-pull disk preflight and bounded image pull (live container untouched on failure).
check_disk_space "pre-pull"
echo "Pulling $image_ref..."
timeout "$pull_timeout" docker pull "$pull_ref"
check_disk_space "post-pull"

target_image_id=$(docker image inspect --format '{{.Id}}' "$pull_ref")
test -n "$target_image_id" || { echo "Failed to resolve image ID for $pull_ref." >&2; exit 1; }

# 2. Validate Compose configuration and run pre-stop Django preflight.
compose config --quiet
compose run -T --rm --no-deps --pull never web python - "$env_name" <<'PY'
import os, sys

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "ini_services.settings")
import django
from django.conf import settings
from django.core.management import call_command

django.setup()
call_command("check")
assert not settings.DEBUG, "DJANGO_DEBUG must be disabled"
if sys.argv[1] == "staging":
    assert settings.DISABLE_CONTACT_EMAIL and not settings.ANYMAIL.get("RESEND_API_KEY"), (
        "Staging must disable contact email and omit RESEND_API_KEY"
    )
    assert not getattr(settings, "ALLOW_INDEXING", False), (
        "Staging must disable search indexing and sitemap publication"
    )
else:
    assert not settings.DISABLE_CONTACT_EMAIL, "Prod must enable contact email"
    assert (
        settings.ANYMAIL.get("RESEND_API_KEY")
        and settings.DEFAULT_FROM_EMAIL
        and settings.CONTACT_RECIPIENT_EMAIL
    ), "Prod must configure RESEND_API_KEY, DEFAULT_FROM_EMAIL, and CONTACT_RECIPIENT_EMAIL"
    if hasattr(settings, "ALLOW_INDEXING"):
        assert settings.ALLOW_INDEXING, (
            "Prod must enable search indexing and sitemap publication"
        )
PY

# 3. Create collision-resistant release dir with durable phase state.
release=$(mktemp -d "$base/releases/${timestamp}-${short_sha}.XXXXXX")
set_phase "preflight"

# 4. Stop writers and assert zero running web containers.
set_phase "stopping_writer"
running_ids=$(running_web_ids)
if [[ -n $running_ids ]]; then
    compose stop web
    running_ids=$(running_web_ids)
    [[ -z $running_ids ]] || {
        echo "Refusing to continue: $project web container is still running ($running_ids)." >&2
        exit 1
    }
fi

# 5. Atomic SQLite backup and PREDEPLOY_MAX_CONTACT_ID capture.
set_phase "backing_up"
if [[ -s $db_path ]]; then
    backup_file="$base/backups/db.${timestamp}.${short_sha}.sqlite3"
    python3 - "$db_path" "${backup_file}.new" <<'PY'
import sqlite3, sys
from contextlib import closing

with closing(sqlite3.connect(sys.argv[1])) as src, closing(sqlite3.connect(sys.argv[2])) as dst:
    src.backup(dst)
PY
    mv -- "${backup_file}.new" "$backup_file"
    predeploy_max_contact_id=$(python3 - "$backup_file" <<'PY'
import sqlite3, sys
from contextlib import closing

with closing(sqlite3.connect(sys.argv[1])) as conn:
    cur = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='ini_app_contactsubmission'"
    )
    if cur.fetchone() is None:
        print(0)
    else:
        row = conn.execute("SELECT COALESCE(MAX(id), 0) FROM ini_app_contactsubmission").fetchone()
        print(int(row[0]) if row and row[0] is not None else 0)
PY
    )
else
    backup_file=""
    predeploy_max_contact_id="0"
fi
set_phase "backed_up"

# 6. Run migrations.
set_phase "migrating"
compose run -T --rm --no-deps --pull never web python manage.py migrate --noinput

# 7. Symlink-safe static publish into a temporary staging dir, validated on host,
#    then synced in-place into $APP_STATE_DIR/staticfiles (preserving bind-mount inode).
set_phase "collecting_static"
static_stage_host=$(mktemp -d "${app_state_dir%/}/.staticfiles-stage.XXXXXX")
if [[ $(id -u) -eq 0 ]]; then
    chown "${app_uid}:${app_gid}" "$static_stage_host"
fi
chmod 0700 "$static_stage_host"
stage_basename=$(basename "$static_stage_host")

compose run -T --rm --no-deps --pull never \
    -e "DJANGO_STATIC_ROOT=/state/${stage_basename}" \
    web python manage.py collectstatic --clear --noinput --verbosity 0

python3 - "$static_stage_host" "$static_dir" <<'PY'
import os
import shutil
import stat
import sys

stage_root = os.path.abspath(sys.argv[1])
target_root = os.path.abspath(sys.argv[2])
is_root = os.geteuid() == 0

def reject(msg: str) -> None:
    print(f"Static publish validation failed: {msg}", file=sys.stderr)
    sys.exit(1)

# Phase 1: Strictly validate staged tree without following symlinks.
st_root = os.lstat(stage_root)
if not stat.S_ISDIR(st_root.st_mode):
    reject(f"staging root is not a directory: {stage_root}")

staged_dirs = []
staged_files = []

def scan_dir(rel_dir: str) -> None:
    abs_dir = os.path.join(stage_root, rel_dir) if rel_dir else stage_root
    with os.scandir(abs_dir) as it:
        entries = sorted(it, key=lambda e: e.name)
    for entry in entries:
        rel_path = os.path.join(rel_dir, entry.name) if rel_dir else entry.name
        abs_path = os.path.join(stage_root, rel_path)
        st = os.lstat(abs_path)
        mode = st.st_mode
        if stat.S_ISLNK(mode):
            reject(f"symlink rejected in static output: {rel_path}")
        if mode & (stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX):
            reject(f"special permission bits rejected in static output: {rel_path}")
        if stat.S_ISDIR(mode):
            staged_dirs.append(rel_path)
            scan_dir(rel_path)
        elif stat.S_ISREG(mode):
            staged_files.append(rel_path)
        else:
            reject(f"non-regular file rejected in static output: {rel_path} (mode={oct(mode)})")

scan_dir("")
if not staged_files:
    reject("staged static directory contains no regular files")

# Phase 2: Sync in-place into target_root, preserving target_root's inode for Caddy.
st_target = os.lstat(target_root)
if not stat.S_ISDIR(st_target.st_mode):
    reject(f"target staticfiles path is not a directory: {target_root}")

if is_root:
    os.chown(target_root, 0, 0)
os.chmod(target_root, 0o755)

staged_dir_set = set(staged_dirs)
staged_file_set = set(staged_files)

# Create/fix directories first.
for rel_dir in staged_dirs:
    dst_dir = os.path.join(target_root, rel_dir)
    if os.path.lexists(dst_dir):
        st_dst = os.lstat(dst_dir)
        if not stat.S_ISDIR(st_dst.st_mode):
            os.unlink(dst_dir)
            os.mkdir(dst_dir, 0o755)
    else:
        os.mkdir(dst_dir, 0o755)
    if is_root:
        os.chown(dst_dir, 0, 0)
    os.chmod(dst_dir, 0o755)

# Copy regular files atomically using O_NOFOLLOW on source.
o_nofollow = getattr(os, "O_NOFOLLOW", 0)
for rel_file in staged_files:
    src_file = os.path.join(stage_root, rel_file)
    dst_file = os.path.join(target_root, rel_file)
    if os.path.lexists(dst_file) and stat.S_ISDIR(os.lstat(dst_file).st_mode):
        shutil.rmtree(dst_file)
    tmp_dst = f"{dst_file}.tmp.{os.getpid()}"
    src_fd = os.open(src_file, os.O_RDONLY | o_nofollow)
    try:
        st_src = os.fstat(src_fd)
        if not stat.S_ISREG(st_src.st_mode):
            reject(f"source changed to non-regular file during copy: {rel_file}")
        dst_fd = os.open(tmp_dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL | o_nofollow, 0o644)
        try:
            with os.fdopen(src_fd, "rb", closefd=False) as sf, os.fdopen(dst_fd, "wb", closefd=False) as df:
                shutil.copyfileobj(sf, df, length=65536)
            if is_root:
                os.fchown(dst_fd, 0, 0)
            os.fchmod(dst_fd, 0o644)
        finally:
            os.close(dst_fd)
    finally:
        os.close(src_fd)
    os.replace(tmp_dst, dst_file)

# Remove stale files/symlinks/directories from target_root (bottom-up).
for root, dirs, files in os.walk(target_root, topdown=False, followlinks=False):
    rel_root = os.path.relpath(root, target_root)
    if rel_root == ".":
        rel_root = ""
    for name in files:
        rel_path = os.path.join(rel_root, name) if rel_root else name
        if rel_path not in staged_file_set:
            os.unlink(os.path.join(root, name))
    for name in dirs:
        rel_path = os.path.join(rel_root, name) if rel_root else name
        abs_d = os.path.join(root, name)
        if os.path.islink(abs_d):
            os.unlink(abs_d)
        elif rel_path not in staged_dir_set:
            shutil.rmtree(abs_d)
PY

rm -rf -- "$static_stage_host"
static_stage_host=""

# 8. Start updated web container without building or pulling.
set_phase "starting"
compose up -d --no-build --pull never web

# 9. Health checks: container image ID + Django + SQLite readability, then Caddy HTTPS.
set_phase "verifying"

wait_container() {
    local attempt cid actual_image_id
    for attempt in {1..20}; do
        cid=$(running_web_ids | head -n 1)
        if [[ -n $cid ]]; then
            actual_image_id=$(docker inspect --format '{{.Image}}' "$cid" 2>/dev/null || true)
            if [[ $actual_image_id == "$target_image_id" ]]; then
                if compose exec -T web python - "$health_host" <<'PY'
import os, sqlite3, sys, urllib.request
from contextlib import closing

HOME_TITLES = (
    "<title>Gainesville, VA and Northern Virginia Handyman | INI Services</title>",
    "<title>INI Services</title>",
)
req = urllib.request.Request(
    "http://127.0.0.1:8000/",
    headers={"Host": sys.argv[1], "X-Forwarded-Proto": "https"},
)
with urllib.request.urlopen(req, timeout=2) as resp:
    body = resp.read().decode("utf-8", errors="replace")
    assert resp.status == 200 and any(title in body for title in HOME_TITLES)

db_path = os.environ.get("DJANGO_DB_PATH", "/state/db.sqlite3")
with closing(sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)) as conn:
    row = conn.execute("SELECT COUNT(*) FROM ini_app_contactsubmission").fetchone()
    assert row is not None and row[0] >= 0
PY
                then
                    return 0
                fi
            fi
        fi
        sleep 1
    done
    echo "$env_name did not pass its container health probe (expected image ID $target_image_id)." >&2
    return 1
}

wait_container

if [[ $skip_tls != 1 ]]; then
    curl_args=(--silent --show-error --max-time 5 --resolve "${health_host}:443:127.0.0.1")
    [[ -n ${HEALTHCHECK_CACERT:-} ]] && curl_args+=(--cacert "$HEALTHCHECK_CACERT")
    probe_body=$(mktemp)
    probe_hdrs=$(mktemp)

    if [[ $env_name == prod ]]; then
        curl --fail --retry 15 --retry-all-errors --retry-max-time 30 \
            "${curl_args[@]}" -D "$probe_hdrs" "https://${health_host}/" -o "$probe_body"
        grep -Eq '<title>(Gainesville, VA and Northern Virginia Handyman \| INI Services|INI Services)</title>' "$probe_body"
        if grep -iFq 'x-robots-tag:' "$probe_hdrs"; then
            echo "Unexpected X-Robots-Tag header on production response." >&2
            exit 1
        fi
        curl --fail "${curl_args[@]}" "https://${health_host}/gallery" -o /dev/null
        curl --fail "${curl_args[@]}" "https://${health_host}/static/style/index.css" -o /dev/null
    else
        for path in / /static/style/index.css; do
            status=$(curl --retry 5 --retry-connrefused "${curl_args[@]}" \
                -D "$probe_hdrs" -o /dev/null -w '%{http_code}' "https://${health_host}${path}")
            test "$status" = 401
            grep -iFq 'x-robots-tag: noindex, nofollow' "$probe_hdrs"
        done
        if [[ -n $staging_hc_user ]]; then
            probe_auth=$(mktemp)
            chmod 0600 "$probe_auth"
            python3 - "$probe_auth" "$staging_hc_user" "$staging_hc_pass" <<'PY'
import sys
path, user, password = sys.argv[1:4]
esc = f"{user}:{password}".replace("\\", "\\\\").replace('"', '\\"')
with open(path, "w", encoding="utf-8") as fh:
    fh.write(f'user = "{esc}"\n')
PY
            status=$(curl --fail --retry 15 --retry-all-errors --retry-max-time 30 \
                "${curl_args[@]}" -K "$probe_auth" -D "$probe_hdrs" \
                -o "$probe_body" -w '%{http_code}' "https://${health_host}/")
            test "$status" = 200
            grep -Eq '<title>(Gainesville, VA and Northern Virginia Handyman \| INI Services|INI Services)</title>' "$probe_body"
            grep -iFq 'x-robots-tag: noindex, nofollow' "$probe_hdrs"

            status=$(curl --fail "${curl_args[@]}" -K "$probe_auth" -D "$probe_hdrs" \
                -o "$probe_body" -w '%{http_code}' "https://${health_host}/static/style/index.css")
            test "$status" = 200
            test -s "$probe_body"
            grep -iFq 'x-robots-tag: noindex, nofollow' "$probe_hdrs"

            rm -f -- "$probe_auth"
            probe_auth=""
        fi
    fi
fi

# 10. Atomic promotion and verified-digests audit log.
#     Persist verified-digests and PHASE=deployed before swapping current so
#     current never points at a release whose metadata is not finalized.
set_phase "promoting"
printf '%s\n' "$image_ref" >> "$base/verified-digests"
set_phase "deployed"

if [[ -n $previous_release && $previous_release != "$release" && -d $previous_release ]]; then
    tmp_prev=$(mktemp -u "$base/.previous.XXXXXX")
    ln -s -- "$previous_release" "$tmp_prev"
    mv -Tf -- "$tmp_prev" "$base/previous"
fi
tmp_curr=$(mktemp -u "$base/.current.XXXXXX")
ln -s -- "$release" "$tmp_curr"
mv -Tf -- "$tmp_curr" "$base/current"
promoted=true

# 11. Safe post-success retention (warning-only on failure).
run_retention() {
    python3 - "$root_dir" "$env_name" "$image_repo" "$test_registry" <<'PY'
import os
import re
import shutil
import subprocess
import sys

root_dir, env_name, image_repo, test_registry = sys.argv[1:5]
base = os.path.join(root_dir, env_name)
releases_dir = os.path.join(base, "releases")
backups_dir = os.path.join(base, "backups")

def read_metadata(rel_dir: str) -> dict:
    meta = {}
    meta_path = os.path.join(rel_dir, "metadata")
    if not os.path.isfile(meta_path):
        return meta
    with open(meta_path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.rstrip("\n")
            if "=" in line:
                k, v = line.split("=", 1)
                meta[k] = v
    return meta

def resolve_link(path: str) -> str:
    if os.path.islink(path):
        return os.path.realpath(path)
    return ""

# 1. Release directory retention for this env:
#    Keep 5 newest deployed releases + current + previous + any failed/unresolved release.
current_real = resolve_link(os.path.join(base, "current"))
previous_real = resolve_link(os.path.join(base, "previous"))

protected_releases = set()
if current_real:
    protected_releases.add(current_real)
if previous_real:
    protected_releases.add(previous_real)

deployed_releases = []
if os.path.isdir(releases_dir):
    for entry in sorted(os.listdir(releases_dir), reverse=True):
        full = os.path.realpath(os.path.join(releases_dir, entry))
        if not os.path.isdir(full):
            continue
        meta = read_metadata(full)
        if meta.get("PHASE") != "deployed":
            protected_releases.add(full)
        else:
            deployed_releases.append(full)

kept_releases = set(protected_releases)
kept_releases.update(deployed_releases[:5])

for rel in deployed_releases:
    if rel not in kept_releases:
        shutil.rmtree(rel)

# 2. Predeploy backup retention for this env:
#    Keep 14 newest db.<ts>.<short_sha>.sqlite3 + any backup referenced by a kept/protected release.
#    Never touch db.rollback.* or post-cutover-leads.*.
referenced_backups = set()
for rel in kept_releases:
    meta = read_metadata(rel)
    bf = meta.get("BACKUP_FILE", "").strip()
    if bf:
        referenced_backups.add(os.path.realpath(bf))

predeploy_re = re.compile(r"^db\.\d{8}T\d{6}Z\.[0-9a-f]{12}\.sqlite3$")
if os.path.isdir(backups_dir):
    predeploy_files = []
    for entry in sorted(os.listdir(backups_dir), reverse=True):
        if predeploy_re.match(entry):
            full = os.path.realpath(os.path.join(backups_dir, entry))
            if os.path.isfile(full):
                predeploy_files.append(full)
    kept_backups = set(predeploy_files[:14]) | referenced_backups
    for bf in predeploy_files:
        if bf not in kept_backups:
            os.unlink(bf)

# 3. Docker image retention across BOTH staging and prod:
#    Prune only unused image_repo images not referenced by current, previous,
#    in-progress/unresolved releases, or running containers across both envs.
def map_ref(ref: str) -> str:
    if test_registry and ref.startswith("ghcr.io/nricaldi/ini@sha256:"):
        return f"{image_repo}@{ref.split('@', 1)[1]}"
    return ref

protected_refs = set()
for env in ("staging", "prod"):
    env_base = os.path.join(root_dir, env)
    for link_name in ("current", "previous"):
        target = resolve_link(os.path.join(env_base, link_name))
        if target and os.path.isdir(target):
            ref = read_metadata(target).get("IMAGE_REF", "").strip()
            if ref:
                protected_refs.add(map_ref(ref))
    env_rel_dir = os.path.join(env_base, "releases")
    if os.path.isdir(env_rel_dir):
        for entry in os.listdir(env_rel_dir):
            full = os.path.realpath(os.path.join(env_rel_dir, entry))
            if not os.path.isdir(full):
                continue
            meta = read_metadata(full)
            if meta.get("PHASE") != "deployed":
                ref = meta.get("IMAGE_REF", "").strip()
                if ref:
                    protected_refs.add(map_ref(ref))

protected_image_ids = set()
for ref in protected_refs:
    res = subprocess.run(
        ["docker", "image", "inspect", "--format", "{{.Id}}", ref],
        capture_output=True,
        text=True,
    )
    if res.returncode == 0 and res.stdout.strip():
        protected_image_ids.add(res.stdout.strip())

ps_res = subprocess.run(["docker", "ps", "-q"], capture_output=True, text=True, check=True)
running_cids = [c for c in ps_res.stdout.split() if c]
if running_cids:
    insp = subprocess.run(
        ["docker", "inspect", "--format", "{{.Image}}", *running_cids],
        capture_output=True,
        text=True,
        check=True,
    )
    for img_id in insp.stdout.splitlines():
        img_id = img_id.strip()
        if img_id:
            protected_image_ids.add(img_id)

imgs_res = subprocess.run(
    [
        "docker", "images", "--no-trunc", "--digests",
        "--format", "{{.ID}}\t{{.Repository}}\t{{.Tag}}\t{{.Digest}}",
        image_repo,
    ],
    capture_output=True,
    text=True,
    check=True,
)
for line in imgs_res.stdout.splitlines():
    if not line.strip():
        continue
    parts = line.split("\t")
    if len(parts) < 4:
        continue
    img_id, repo, tag, digest = (p.strip() for p in parts[:4])
    if not img_id or img_id in protected_image_ids:
        continue
    if digest and digest != "<none>":
        target_to_remove = f"{repo}@{digest}"
    elif tag and tag != "<none>":
        target_to_remove = f"{repo}:{tag}"
    else:
        target_to_remove = img_id
    subprocess.run(["docker", "rmi", target_to_remove], check=False, capture_output=True, text=True)
PY
}

if ! run_retention; then
    echo "Warning: post-deploy retention encountered an error for $env_name; deployment remains active." >&2
fi

printf 'Deployed %s (%s, image %s%s).%s\n' \
    "$env_name" \
    "$revision" \
    "$image_ref" \
    "${release_tag:+, tag $release_tag}" \
    "${backup_file:+ Predeploy SQLite backup: $backup_file (PREDEPLOY_MAX_CONTACT_ID=$predeploy_max_contact_id)}"
