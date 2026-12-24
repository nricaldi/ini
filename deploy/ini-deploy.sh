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
[[ $skip_tls == 0 || $skip_tls == 1 ]] || { echo "INI_SKIP_PUBLIC_TLS must be 0 or 1." >&2; exit 2; }
pull_timeout="${INI_DOCKER_PULL_TIMEOUT:-180}"
lock_timeout="${INI_LOCK_TIMEOUT:-300}"
[[ $pull_timeout =~ ^[0-9]+$ && $lock_timeout =~ ^[0-9]+$ ]] || { echo "Invalid numeric timeout config." >&2; exit 2; }

image_repo="ghcr.io/nricaldi/ini"
pull_ref="$image_ref"
test_registry="${INI_TEST_REGISTRY:-}"
if [[ -n $test_registry ]]; then
    [[ $test_registry =~ ^(127\.0\.0\.1|localhost):[0-9]{1,5}$ ]] || { echo "Invalid INI_TEST_REGISTRY." >&2; exit 2; }
    image_repo="${test_registry}/nricaldi/ini"
    pull_ref="${image_repo}@${image_ref#*@}"
fi

map_ref() {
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

for p in "$root_dir" "$compose_dir" "$base/state" "$base/state/staticfiles"; do
    test -d "$p" || { echo "Missing directory: $p" >&2; exit 1; }
done
for f in "$compose_dir/compose.yaml" "$compose_dir/$compose_override" "$env_file"; do
    test -f "$f" || { echo "Missing file: $f" >&2; exit 1; }
done

exec 9>>"$root_dir/.deploy.lock"
flock -w "$lock_timeout" 9 || { echo "Timed out waiting for deploy lock ($root_dir/.deploy.lock)." >&2; exit 1; }

read_env() {
    python3 - "$env_file" "$1" <<'PY'
import sys
val = ""
with open(sys.argv[1], encoding="utf-8") as fh:
    for line in fh:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip().removeprefix("export ").strip()
        if k == sys.argv[2]:
            v = v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
                v = v[1:-1]
            val = v
print(val)
PY
}

app_state_dir=$(read_env APP_STATE_DIR)
allowed_hosts=$(read_env DJANGO_ALLOWED_HOSTS)
app_uid=$(read_env APP_UID); app_uid="${app_uid:-1000}"
app_gid=$(read_env APP_GID); app_gid="${app_gid:-1000}"
test -n "$app_state_dir" -a -n "$allowed_hosts" || { echo "APP_STATE_DIR and DJANGO_ALLOWED_HOSTS are required in $env_file." >&2; exit 1; }

db_path="${app_state_dir%/}/db.sqlite3"
static_dir="${app_state_dir%/}/staticfiles"
health_host="${allowed_hosts%%,*}"
staging_hc_user=""; staging_hc_pass=""
if [[ $env_name == staging ]]; then
    staging_hc_user=$(read_env STAGING_HEALTHCHECK_USER)
    staging_hc_pass=$(read_env STAGING_HEALTHCHECK_PASSWORD)
    if [[ ( -n $staging_hc_user && -z $staging_hc_pass ) || ( -z $staging_hc_user && -n $staging_hc_pass ) ]]; then
        echo "STAGING_HEALTHCHECK_USER and STAGING_HEALTHCHECK_PASSWORD must be set together." >&2
        exit 1
    fi
fi

mkdir -p -m 0755 "$base/releases"
mkdir -p -m 0700 "$base/backups"

previous_release=$([[ -L $base/current ]] && readlink -f "$base/current" || true)
previous_image_ref=""
if [[ -n $previous_release && -f $previous_release/metadata ]]; then
    previous_image_ref=$(awk -F= '$1=="IMAGE_REF"{sub(/^[^=]*=/,""); print; exit}' "$previous_release/metadata")
fi

timestamp=$(date -u +%Y%m%dT%H%M%SZ)
release="" backup_file="" predeploy_max_contact_id="0" phase="init"
probe_body="" probe_hdrs="" probe_auth="" static_stage_host=""

write_metadata() {
    [[ -n $release && -d $release ]] || return 0
    local tmp="$release/.metadata.tmp.$$"
    printf 'IMAGE_REF=%s\nREVISION=%s\nRELEASE_TAG=%s\nBACKUP_FILE=%s\nPREDEPLOY_MAX_CONTACT_ID=%s\nPHASE=%s\n' \
        "$image_ref" "$revision" "$release_tag" "$backup_file" "$predeploy_max_contact_id" "$phase" > "$tmp"
    mv -f -- "$tmp" "$release/metadata"
}
set_phase() { phase=$1; write_metadata; }

compose_img() {
    local img=$1; shift
    ( cd "$compose_dir" && APP_IMAGE="$img" docker compose --project-name "$project" --env-file "$env_file" -f compose.yaml -f "$compose_override" "$@" )
}
compose() { compose_img "$pull_ref" "$@"; }
running_web_ids() { docker ps -q --filter "label=com.docker.compose.project=$project" --filter "label=com.docker.compose.service=web"; }

on_error() {
    local rc=$?
    rm -f -- "${probe_body:-}" "${probe_hdrs:-}" "${probe_auth:-}" "${backup_file:+${backup_file}.new}"
    [[ -n $static_stage_host && -d $static_stage_host ]] && rm -rf -- "$static_stage_host"
    (( rc == 0 )) && return 0

    local failed_phase="$phase"
    echo "Deploy failed for $env_name ($revision) during phase '$failed_phase'." >&2
    case "$failed_phase" in
        init|preflight)
            [[ -n $release && -d $release ]] && rm -rf -- "$release"
            echo "Live container and database were not modified." >&2
            ;;
        stopping_writer|backing_up|backed_up)
            phase="failed_${failed_phase}"; write_metadata || true
            if [[ -n $previous_image_ref ]]; then
                local prev_pull; prev_pull=$(map_ref "$previous_image_ref")
                docker image inspect "$prev_pull" >/dev/null 2>&1 && compose_img "$prev_pull" up -d --no-build --pull never web || true
            fi
            echo "Failure occurred before migrate. BACKUP_FILE=${backup_file:-<none>}" >&2
            ;;
        *)
            phase="failed_${failed_phase}"; write_metadata || true
            echo "Database was NOT overwritten. Release dir: $release | BACKUP_FILE=${backup_file:-<none>} | PREDEPLOY_MAX_CONTACT_ID=$predeploy_max_contact_id" >&2
            ;;
    esac
    return "$rc"
}
trap on_error EXIT
trap 'exit 1' HUP INT TERM

# 1. Pull digest-pinned image and run pre-stop config/Django check.
echo "Pulling $image_ref..."
timeout "$pull_timeout" docker pull "$pull_ref"
target_image_id=$(docker image inspect --format '{{.Id}}' "$pull_ref")
test -n "$target_image_id"

compose config --quiet
compose run -T --rm --no-deps --pull never web python - "$env_name" <<'PY'
import os, sys, django
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "ini_services.settings")
django.setup()
from django.conf import settings
from django.core.management import call_command

call_command("check")
assert not settings.DEBUG, "DJANGO_DEBUG must be disabled"
if sys.argv[1] == "staging":
    assert settings.DISABLE_CONTACT_EMAIL and not settings.ANYMAIL.get("RESEND_API_KEY"), "Staging must disable email and omit RESEND_API_KEY"
else:
    assert not settings.DISABLE_CONTACT_EMAIL, "Prod must enable contact email"
    assert settings.ANYMAIL.get("RESEND_API_KEY") and settings.DEFAULT_FROM_EMAIL and settings.CONTACT_RECIPIENT_EMAIL, "Prod Resend email settings missing"
PY

# 2. Stop writer, take consistent SQLite backup, migrate, and publish static files.
release=$(mktemp -d "$base/releases/${timestamp}-${short_sha}.XXXXXX")
set_phase "stopping_writer"
if [[ -n $(running_web_ids) ]]; then
    compose stop web
    [[ -z $(running_web_ids) ]] || { echo "Refusing to continue: web container still running." >&2; exit 1; }
fi

set_phase "backing_up"
if [[ -s $db_path ]]; then
    backup_file="$base/backups/db.${timestamp}.${short_sha}.sqlite3"
    predeploy_max_contact_id=$(python3 - "$db_path" "${backup_file}.new" <<'PY'
import sqlite3, sys
from contextlib import closing
with closing(sqlite3.connect(sys.argv[1])) as src, closing(sqlite3.connect(sys.argv[2])) as dst:
    src.backup(dst)
with closing(sqlite3.connect(sys.argv[2])) as conn:
    exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ini_app_contactsubmission'").fetchone()
    row = conn.execute("SELECT COALESCE(MAX(id), 0) FROM ini_app_contactsubmission").fetchone() if exists else (0,)
    print(int(row[0] or 0))
PY
    )
    mv -- "${backup_file}.new" "$backup_file"
fi
set_phase "backed_up"

set_phase "migrating"
compose run -T --rm --no-deps --pull never web python manage.py migrate --noinput

set_phase "collecting_static"
static_stage_host=$(mktemp -d "${app_state_dir%/}/.staticfiles-stage.XXXXXX")
[[ $(id -u) -eq 0 ]] && chown "${app_uid}:${app_gid}" "$static_stage_host"
chmod 0700 "$static_stage_host"
compose run -T --rm --no-deps --pull never -e "DJANGO_STATIC_ROOT=/state/$(basename "$static_stage_host")" \
    web python manage.py collectstatic --clear --noinput --verbosity 0

python3 - "$static_stage_host" "$static_dir" <<'PY'
import os, shutil, stat, sys
src_root, dst_root = os.path.abspath(sys.argv[1]), os.path.abspath(sys.argv[2])
is_root = os.geteuid() == 0
if is_root:
    os.chown(dst_root, 0, 0)
os.chmod(dst_root, 0o755)
seen_dirs, seen_files = set(), set()
for root, dirs, files in os.walk(src_root, followlinks=False):
    rel_root = "" if root == src_root else os.path.relpath(root, src_root)
    for d in dirs:
        p = os.path.join(root, d)
        assert not os.path.islink(p), f"Symlink rejected in static output: {p}"
        rel = os.path.join(rel_root, d) if rel_root else d
        seen_dirs.add(rel)
        dst_d = os.path.join(dst_root, rel)
        os.makedirs(dst_d, mode=0o755, exist_ok=True)
        if is_root:
            os.chown(dst_d, 0, 0)
        os.chmod(dst_d, 0o755)
    for f in files:
        p = os.path.join(root, f)
        st = os.lstat(p)
        assert not stat.S_ISLNK(st.st_mode) and stat.S_ISREG(st.st_mode), f"Non-regular file rejected: {p}"
        rel = os.path.join(rel_root, f) if rel_root else f
        seen_files.add(rel)
        dst_f = os.path.join(dst_root, rel)
        tmp_f = f"{dst_f}.tmp.{os.getpid()}"
        shutil.copyfile(p, tmp_f)
        if is_root:
            os.chown(tmp_f, 0, 0)
        os.chmod(tmp_f, 0o644)
        os.replace(tmp_f, dst_f)
assert seen_files, "collectstatic produced no files"
for root, dirs, files in os.walk(dst_root, topdown=False, followlinks=False):
    rel_root = "" if root == dst_root else os.path.relpath(root, dst_root)
    for f in files:
        rel = os.path.join(rel_root, f) if rel_root else f
        if rel not in seen_files:
            os.unlink(os.path.join(root, f))
    for d in dirs:
        rel = os.path.join(rel_root, d) if rel_root else d
        if rel not in seen_dirs:
            shutil.rmtree(os.path.join(root, d))
PY
rm -rf -- "$static_stage_host"; static_stage_host=""

# 3. Start container and verify HTTP 200, SQLite readability, and Caddy HTTPS (no title/copy coupling).
set_phase "starting"
compose up -d --no-build --pull never web

set_phase "verifying"
verified=0
for _ in {1..20}; do
    cid=$(running_web_ids | head -n 1)
    if [[ -n $cid && $(docker inspect --format '{{.Image}}' "$cid" 2>/dev/null || true) == "$target_image_id" ]]; then
        if compose exec -T web python - "$health_host" <<'PY'
import os, sqlite3, sys, urllib.request
from contextlib import closing

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args): return None

req = urllib.request.Request("http://127.0.0.1:8000/", headers={"Host": sys.argv[1], "X-Forwarded-Proto": "https"})
with urllib.request.build_opener(NoRedirect()).open(req, timeout=2) as resp:
    assert resp.status == 200 and (resp.headers.get("Content-Type") or "").lower().startswith("text/html")

db = os.environ.get("DJANGO_DB_PATH", "/state/db.sqlite3")
with closing(sqlite3.connect(f"file:{db}?mode=ro", uri=True)) as conn:
    assert conn.execute("SELECT COUNT(*) FROM ini_app_contactsubmission").fetchone()[0] >= 0
PY
        then
            verified=1
            break
        fi
    fi
    sleep 1
done
(( verified == 1 )) || { echo "$env_name failed container health check." >&2; exit 1; }

if [[ $skip_tls != 1 ]]; then
    curl_args=(--silent --show-error --max-time 5 --resolve "${health_host}:443:127.0.0.1")
    [[ -n ${HEALTHCHECK_CACERT:-} ]] && curl_args+=(--cacert "$HEALTHCHECK_CACERT")
    probe_body=$(mktemp); probe_hdrs=$(mktemp)

    if [[ $env_name == prod ]]; then
        status=$(curl --fail --retry 15 --retry-all-errors --retry-max-time 30 "${curl_args[@]}" -D "$probe_hdrs" -o "$probe_body" -w '%{http_code}' "https://${health_host}/")
        test "$status" = 200 && test -s "$probe_body"
        if grep -iFq 'x-robots-tag:' "$probe_hdrs"; then
            echo "Unexpected X-Robots-Tag header on production response." >&2
            exit 1
        fi
        status=$(curl --fail "${curl_args[@]}" -o "$probe_body" -w '%{http_code}' "https://${health_host}/static/style/index.css")
        test "$status" = 200 && test -s "$probe_body"
    else
        status=$(curl --retry 5 --retry-connrefused "${curl_args[@]}" -D "$probe_hdrs" -o /dev/null -w '%{http_code}' "https://${health_host}/")
        test "$status" = 401
        grep -iFq 'x-robots-tag: noindex, nofollow' "$probe_hdrs"
        if [[ -n $staging_hc_user ]]; then
            probe_auth=$(mktemp); chmod 0600 "$probe_auth"
            python3 - "$probe_auth" "$staging_hc_user" "$staging_hc_pass" <<'PY'
import sys
esc = f"{sys.argv[2]}:{sys.argv[3]}".replace("\\", "\\\\").replace('"', '\\"')
open(sys.argv[1], "w", encoding="utf-8").write(f'user = "{esc}"\n')
PY
            for path in / /static/style/index.css; do
                status=$(curl --fail --retry 15 --retry-all-errors --retry-max-time 30 "${curl_args[@]}" -K "$probe_auth" -D "$probe_hdrs" -o "$probe_body" -w '%{http_code}' "https://${health_host}${path}")
                test "$status" = 200 && test -s "$probe_body"
                grep -iFq 'x-robots-tag: noindex, nofollow' "$probe_hdrs"
            done
            rm -f -- "$probe_auth"; probe_auth=""
        fi
    fi
fi

# 4. Promote current/previous symlinks and run lightweight retention.
printf '%s\n' "$image_ref" >> "$base/verified-digests"
set_phase "deployed"
if [[ -n $previous_release && $previous_release != "$release" && -d $previous_release ]]; then
    tmp_prev=$(mktemp -u "$base/.previous.XXXXXX"); ln -s -- "$previous_release" "$tmp_prev"; mv -Tf -- "$tmp_prev" "$base/previous"
fi
tmp_curr=$(mktemp -u "$base/.current.XXXXXX"); ln -s -- "$release" "$tmp_curr"; mv -Tf -- "$tmp_curr" "$base/current"

python3 - "$root_dir" "$env_name" "$image_repo" "$test_registry" <<'PY' || echo "Warning: retention error; deploy remains active." >&2
import os, re, shutil, subprocess, sys
root, env_name, repo, test_reg = sys.argv[1:5]
base = os.path.join(root, env_name)
link = lambda p: os.path.realpath(p) if os.path.islink(p) else ""
read_meta = lambda d: dict(l.rstrip("\n").split("=", 1) for l in open(os.path.join(d, "metadata")) if "=" in l) if os.path.isfile(os.path.join(d, "metadata")) else {}

protected = {p for p in (link(f"{base}/current"), link(f"{base}/previous")) if p}
deployed = []
for e in sorted(os.listdir(f"{base}/releases"), reverse=True):
    full = os.path.realpath(f"{base}/releases/{e}")
    if not os.path.isdir(full):
        continue
    if read_meta(full).get("PHASE") == "deployed":
        deployed.append(full)
    else:
        protected.add(full)
kept = protected | set(deployed[:5])
for d in deployed:
    if d not in kept:
        shutil.rmtree(d)

ref_backups = {os.path.realpath(read_meta(d)["BACKUP_FILE"]) for d in kept if read_meta(d).get("BACKUP_FILE")}
pre_re = re.compile(r"^db\.\d{8}T\d{6}Z\.[0-9a-f]{12}\.sqlite3$")
backups = [os.path.realpath(f"{base}/backups/{e}") for e in sorted(os.listdir(f"{base}/backups"), reverse=True) if pre_re.match(e)]
for b in backups:
    if b not in (set(backups[:14]) | ref_backups) and os.path.isfile(b):
        os.unlink(b)

prot_ids = set()
for e in ("staging", "prod"):
    for ln in ("current", "previous"):
        t = link(f"{root}/{e}/{ln}")
        ref = read_meta(t).get("IMAGE_REF", "") if t else ""
        if ref:
            if test_reg and ref.startswith("ghcr.io/nricaldi/ini@sha256:"):
                ref = f"{repo}@{ref.split('@', 1)[1]}"
            r = subprocess.run(["docker", "image", "inspect", "--format", "{{.Id}}", ref], capture_output=True, text=True)
            if r.returncode == 0 and r.stdout.strip():
                prot_ids.add(r.stdout.strip())
cids = subprocess.run(["docker", "ps", "-q"], capture_output=True, text=True, check=True).stdout.split()
if cids:
    prot_ids.update(subprocess.run(["docker", "inspect", "--format", "{{.Image}}", *cids], capture_output=True, text=True, check=True).stdout.split())
for line in subprocess.run(["docker", "images", "--no-trunc", "--digests", "--format", "{{.ID}}\t{{.Repository}}\t{{.Tag}}\t{{.Digest}}", repo], capture_output=True, text=True, check=True).stdout.splitlines():
    img_id, r, tag, dig = (line.split("\t") + ["", "", "", ""])[:4]
    if img_id and img_id not in prot_ids:
        target = f"{r}@{dig}" if dig and dig != "<none>" else (f"{r}:{tag}" if tag and tag != "<none>" else img_id)
        subprocess.run(["docker", "rmi", target], check=False, capture_output=True)
PY

printf 'Deployed %s (%s, image %s%s).\n' "$env_name" "$revision" "$image_ref" "${release_tag:+, tag $release_tag}"
