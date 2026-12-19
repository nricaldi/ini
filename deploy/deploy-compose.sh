#!/usr/bin/env bash
set -euo pipefail

if (( $# < 2 || $# > 3 )); then
    echo "Usage: $0 <staging|prod> <ssh-target> [git-ref]" >&2
    exit 2
fi

env_name=$1
target=$2
ref=${3:-}

case "$env_name" in
    staging)
        if [[ -z $ref ]]; then
            git fetch origin refs/heads/staging:refs/remotes/origin/staging
            ref=refs/remotes/origin/staging
        fi
        ;;
    prod)
        if [[ -z $ref ]]; then
            git fetch origin refs/heads/master:refs/remotes/origin/master
            ref=refs/remotes/origin/master
        fi
        ;;
    *)
        echo "Environment must be 'staging' or 'prod' (got '$env_name')." >&2
        exit 2
        ;;
esac

revision=$(git rev-parse --verify "${ref}^{commit}")
compose_override="compose.${env_name}.yaml"
skip_tls="${INI_SKIP_PUBLIC_TLS:-0}"
case "$skip_tls" in
    0|1) ;;
    *)
        echo "INI_SKIP_PUBLIC_TLS must be '0' or '1' (got '$skip_tls')." >&2
        exit 2
        ;;
esac

upload=$(mktemp -d)
trap 'rm -rf -- "$upload"' EXIT

git archive --format=tar --output="$upload/app.tar" "$revision" -- \
    .dockerignore Dockerfile compose.yaml "$compose_override" \
    manage.py requirements.txt requirements-deploy.txt ini_app ini_services \
    ':(exclude,glob)**/__pycache__/**' ':(exclude,glob)**/*.pyc'
printf '%s\n' "$revision" > "$upload/revision"
printf '%s\n' "$env_name" > "$upload/environment"
printf '%s\n' "$skip_tls" > "$upload/skip_public_tls"
cp deploy/update-compose.sh "$upload/update-compose.sh"

tar -cf - -C "$upload" app.tar revision environment skip_public_tls update-compose.sh |
    ssh -T -- "$target" 'set -eu
        umask 077
        upload=$(mktemp -d)
        trap '\''rm -rf -- "$upload"'\'' EXIT
        cd "$upload"
        tar -xf -
        INI_SKIP_PUBLIC_TLS="$(cat skip_public_tls)" bash update-compose.sh "$(cat environment)"'
