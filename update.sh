#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
# Installed as az-awg2-update. Parse the whole function before updating this file.
set -euo pipefail

update() {
    (( EUID == 0 )) || { echo "Запустите от root" >&2; exit 1; }
    if [[ $# == 1 && $1 == --recover ]]; then
        local runner=/var/lib/az-awg2-update/bin/safe_update.py
        [[ -f "$runner" ]] || { echo "Нет локального журнала обновления" >&2; exit 1; }
        exec python3 -EsB "$runner" --recover
    fi
    (( $# <= 1 )) || { echo "Укажите только ветку обновления" >&2; exit 2; }
    menu=0
    if [[ ${1:-} == --menu ]]; then
        [[ -t 0 && -f /etc/amnezia/amneziawg/services.env ]] || {
            echo "Меню доступно в терминале на настроенном сервере AWG" >&2
            exit 1
        }
        menu=1
        shift
    fi
    branch=${1:-}
    if [[ -z "$branch" ]]; then
        branch=$(cat /opt/antizapret-awg/.layer-branch)
    fi
    git check-ref-format --branch "$branch" >/dev/null
    work=$(mktemp -d)
    trap 'rm -rf -- "$work"' EXIT
    git clone --depth 1 --branch "$branch" https://github.com/blindtechnique/az-awg2.git "$work/repo"
    [[ -f "$work/repo/overlay/bin/safe_update.py" && -f "$work/repo/overlay/bin/awg_rollback.py" ]] || {
        echo "Ветка $branch не поддерживает безопасное обновление с откатом" >&2
        exit 1
    }
    if [[ $menu == 1 ]]; then
        AWG_REPO_BRANCH="$branch" bash "$work/repo/install.sh"
        return
    fi
    AWG_REPO_BRANCH="$branch" bash "$work/repo/install.sh" --safe-update </dev/null
}

update "$@"
