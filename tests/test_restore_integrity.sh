#!/usr/bin/env bash
# Run the real CLI against a temporary installation, also on hosts without unshare.
fail=0
ROOT="$(cd "$(dirname "$(readlink -f "$0")")/.." && pwd)"
cd "$ROOT" || exit 1

ok()  { printf '  ✔ %s\n' "$1"; }
bad() { printf '  ✘ %s\n' "$1"; [ $# -gt 1 ] && printf '     %s\n' "$2"; fail=1; }
head_() { printf '\n\033[1m%s\033[0m\n' "$1"; }
warn_() { printf '  · %s\n' "$1"; }

BK=overlay/bin/awg-backup.sh
DOC=overlay/bin/awg-doctor.sh

# ═══════════════════════════════════════════════════════════════════════════
head_ "1. Каталог слоя назван одинаково во всём репозитории"
# Инвариант, а не сверка с константой: расхождение и было дефектом, поэтому
# проверяем именно согласие файлов между собой.
declare -A seen=()
for f in install.sh patches/antizapret-awg-integration.sh "$DOC" "$BK"; do
    d="$(sed -n 's/^DEST=["'"'"']\?\([^"'"'"' ]*\).*/\1/p' "$f" 2>/dev/null | head -1)"
    [ -n "$d" ] && seen["$d"]="${seen[$d]:-} $f"
done
if [ "${#seen[@]}" = 1 ]; then
    ok "DEST один и тот же везде: ${!seen[*]}"
else
    for d in "${!seen[@]}"; do printf '     %-28s %s\n' "$d" "${seen[$d]}"; done
    bad "DEST разошёлся между файлами" "бэкап читает не тот каталог, в котором лежат данные"
fi

# ═══════════════════════════════════════════════════════════════════════════
# The CLI tests use redirected paths, fake services and a real SQLite WAL.
python3 tests/restore_cases.py || fail=1
exit "$fail"
