#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
# Installed as az-awg2-update. Parse the whole function before updating this file.
set -euo pipefail

update() {
    (( EUID == 0 )) || { echo "Запустите от root" >&2; exit 1; }
    (( $# <= 1 )) || { echo "Укажите только ветку обновления" >&2; exit 2; }
    branch=${1:-}
    if [[ -z "$branch" ]]; then
        branch=$(cat /opt/antizapret-awg/.layer-branch)
    fi
    git check-ref-format --branch "$branch" >/dev/null
    work=$(mktemp -d)
    trap 'rm -rf -- "$work"' EXIT
    git clone --depth 1 --branch "$branch" https://github.com/blindtechnique/az-awg2.git "$work/repo"
    AWG_REPO_BRANCH="$branch" bash "$work/repo/install.sh" --safe-update </dev/null
}

update "$@"
