#!/usr/bin/env bash
set -euo pipefail

target=$1
git fetch origin refs/heads/staging:refs/remotes/origin/staging
revision=$(git rev-parse refs/remotes/origin/staging)

upload=$(mktemp -d)
trap 'rm -rf -- "$upload"' EXIT

git archive --format=tar --output="$upload/app.tar" "$revision" -- \
    manage.py requirements.txt requirements-deploy.txt ini_app ini_services \
    ':(exclude,glob)**/__pycache__/**' ':(exclude,glob)**/*.pyc'
printf '%s\n' "$revision" > "$upload/revision"
cp deploy/preview/update-native.sh "$upload/update-native.sh"

tar -cf - -C "$upload" app.tar revision update-native.sh |
    ssh -T -- "$target" 'set -eu
        umask 077
        upload=$(mktemp -d)
        trap '\''rm -rf -- "$upload"'\'' EXIT
        cd "$upload"
        tar -xf -
        bash update-native.sh'
