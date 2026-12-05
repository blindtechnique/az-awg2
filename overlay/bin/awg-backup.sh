#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
# awg-backup.sh — резервные копии и восстановление
# awg-backup backup [файл.tar.gz] [--encrypt]
# awg-backup restore файл [--plan] [--accept-clients] [--restore-bot]
# Перед откатом проверьте состав слоёв и клиентов. Все параметры в restore --help.
# Старые доверенные .tar.gz и OpenSSL .enc импортируются через SSH.
set -euo pipefail
umask 077
AWG_DIR="/etc/amnezia/amneziawg"
DEST="/opt/antizapret-awg"
AWG_LOCK="${AWG_LOCK:-/run/antizapret-awg.lock}"
case "${1:-}" in
    backup|restore) ;;
    *) awk 'NR==1||/^# *SPDX-/{next} /^#/{sub(/^# ?/,"");print;next} {exit}' "$0"; exit 0 ;;
esac
if [[ " $* " == *" --encrypt "* || ( "$1" == restore && " $* " == *".enc "* ) ]]; then
    if [[ -z ${BACKUP_PASS:-} && -t 0 ]]; then
        read -rsp "Пароль архива: " BACKUP_PASS || exit 2
        echo >&2
    fi
    [[ -n ${BACKUP_PASS:-} ]] || { echo "Нужен непустой пароль" >&2; exit 2; }
    export BACKUP_PASS
fi
helper="$(dirname "$(readlink -f "$0")")/awg_archive.py"
# The descriptor stays open through validation, application and service checks.
{ exec 9>"$AWG_LOCK"; }
flock -w 120 9 || { echo "Другая операция не завершилась" >&2; exit 1; }
exec python3 "$helper" "$AWG_DIR" "$DEST" "$@"
