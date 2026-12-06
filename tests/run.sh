#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
# tests/run.sh — вся приёмка одним прогоном.
#
#   bash tests/run.sh            # всё
#   bash tests/run.sh obf        # только наборы, чьё имя содержит «obf»
#
# Ничего не устанавливает и не трогает систему: наборы работают на подставных
# systemctl/ip/python3 во временных каталогах и разбирают НАСТОЯЩИЕ файлы
# репозитория, а не свои копии. Поэтому прогон безопасен и на боевой машине.
set -uo pipefail

ROOT="$(cd "$(dirname "$(readlink -f "$0")")/.." && pwd)"
cd "$ROOT" || exit 1
PY="${PYTHON:-python3}"
FILTER="${1:-}"

pass=0; fail=0; skipped=0
FAILED=""

ok()   { printf '  \033[1;32m✔\033[0m %s\n' "$1"; pass=$((pass+1)); }
bad()  { printf '  \033[1;31m✘\033[0m %s\n' "$1"; fail=$((fail+1)); FAILED="$FAILED $1"; }
head_() { printf '\n\033[1m%s\033[0m\n' "$1"; }

# Логи GitHub Actions открываются только после входа, а аннотации публичны.
# Поэтому причину отказа дублируем аннотацией: она видна и в pull request,
# и снаружи, без доступа к логам.
annotate() {  # annotate <набор> <вывод>
    [ -n "${GITHUB_ACTIONS:-}" ] || return 0
    printf '::error title=%s::%s\n' "$1" \
        "$(printf '%s' "$2" | sed 's/%/%25/g; s/\r/%0D/g' | awk '{printf "%s%%0A", $0}')"
}

run() {  # run <имя> <команда…>
    local name="$1"; shift
    case "$name" in
        *"$FILTER"*) ;;
        *) skipped=$((skipped+1)); return 0 ;;
    esac
    local out rc
    out="$(timeout 300 "$@" 2>&1)"; rc=$?
    # Аннотации из вывода набора переиздаём ВСЕГДА, а не только при падении.
    # run() захватывает stdout, поэтому `::notice` от набора, который успешно
    # пропустил свою главную часть (нет unshare), до раннера не доходил — и
    # пропуск выглядел пройденной проверкой. Это ровно та ложная зелень, ради
    # которой наборы и писались.
    if [ -n "${GITHUB_ACTIONS:-}" ]; then
        printf '%s\n' "$out" | grep '^::notice' || true
    fi
    if [ "$rc" = 0 ]; then
        ok "$name"
    else
        [ "$rc" = 124 ] && out="$out"$'\n'"(превышен лимит 300 с)"
        bad "$name"
        printf '%s\n' "$out" | tail -25 | sed 's/^/      /'
        annotate "$name" "$(printf '%s\n' "$out" | tail -25)"
    fi
}

head_ "Синтаксис"
syn=0
while IFS= read -r f; do
    bash -n "$f" 2>/dev/null || { printf '  ✘ %s\n' "$f"; syn=1; }
done < <(git ls-files '*.sh' 2>/dev/null || find . -name '*.sh' -not -path './.git/*')
[ "$syn" = 0 ] && ok "bash -n по всем .sh" || bad "bash -n по всем .sh"

pyc="$("$PY" -m compileall -q bot overlay tests vless 2>&1)"
if [ -z "$pyc" ]; then ok "py_compile по всем .py"; else bad "py_compile по всем .py"; printf '%s\n' "$pyc" | sed 's/^/      /'; fi

head_ "Установщик"
run "alpha installer" bash tests/test_alpha_install.sh
run "Выбор AWG и VLESS при первой установке" "$PY" tests/test_install_components.py
run "Full VPN DNS and compact AWG QR" "$PY" tests/test_dns_qr.py
run "VLESS: профили, изоляция, подписки и откат" "$PY" tests/test_vless.py
run "askyn: ответ на вопрос про бота не теряется" \
    bash tests/test_install_askyn.sh install.sh
run "слои: раздельные пресеты и порты 2.0/3.0" \
    bash tests/test_install_layers.sh install.sh patches/antizapret-awg-integration.sh
run "выбор заголовков ядра и проверка DKMS перед перезагрузкой" \
    bash tests/test_kernel_headers.sh
run "модуль: «не собрался» и «собран не под это ядро» звучат по-разному" \
    bash tests/test_kmod_kernel.sh
run "метка поколения модуля: порядок объявления, разбор версии PPA, формат" \
    bash tests/test_kmod_stamp.sh
run "пины апстрима: установщик и проверка говорят одно и то же" \
    bash tests/test_upstream_pins.sh
run "патч сигнатуры setup_udp_tunnel_sock: порядок, трубы, оговорка про apt" \
    bash tests/test_kmod_udp_sig.sh

head_ "Обфускация"
run "приоритет явных флагов над сохранённым профилем" \
    bash tests/test_obf_preset.sh overlay/bin/awg-obfuscation.sh
run "перезапуск после --apply и код возврата" \
    bash tests/test_obf_restart.sh overlay/bin/awg-obfuscation.sh
run "AWG2: цели, живой профиль, сохранность ключей и поставка verifier" \
    "$PY" tests/test_awg2_profile.py
run "--preset не затирает ответы, которых не спрашивал" \
    bash tests/test_state_preserve.sh
run "regen-all: пропущенный слой слышен и виден по коду" \
    bash tests/test_regen_skip.sh
run "приватные ключи клиентов закрыты, и старые конфиги чинятся" \
    bash tests/test_secret_perms.sh
run "--help печатает справку, а не все комментарии файла" \
    bash tests/test_help.sh

head_ "Диагностика"
run "deep: DNS до namespace, ошибки этапов, очистка и userspace AWG3" \
    "$PY" tests/test_doctor_deep.py
run "слой 3.0: оба интерфейса и разные причины отказа" \
    bash tests/test_doctor_v3.sh overlay/bin/awg-doctor.sh

head_ "Матрица переходов"
run "из какого состояния каким действием и что при этом сохраняется" \
    bash tests/test_transitions.sh

head_ "Обфускация: границы"
run "окно junk-пакетов и неизменность на рабочем MTU" "$PY" tests/test_junk_range.py

head_ "Модель согласованности"
run "CONSISTENCY.md сверен с кодом в обе стороны" \
    bash tests/test_consistency_doc.sh

head_ "Согласованность состояния"
run "ключи и пиры: клиент без пира, сирота, дубликат адреса, чужой ключ сервера" \
    bash tests/test_consistency.sh

head_ "Апстрим"
run "блокеры переезда в ядро: отчёт честен в обе стороны, кэш бережёт лимит" \
    bash tests/test_upstream_blockers.sh

head_ "Адрес сервера"
run "сверка хоста у клиентов и угаданный приватный адрес" \
    bash tests/test_endpoint.sh

head_ "Бэкап и восстановление"
run "архив содержит клиентские ключи, а отказ доезжает до кода возврата" \
    bash tests/test_restore_integrity.sh
run "доктор целиком: исправный сервер молчит, сломанный говорит" \
    bash tests/test_doctor_e2e.sh
run "DNS-view пишутся в формате ванили, а отказ слышен" \
    bash tests/test_knot_view.sh

head_ "Прерывание reconfigure"
run "сервер на новом профиле, клиенты на старом — и это видно" \
    bash tests/test_reconfigure_interrupt.sh

head_ "Прерывание настоящей миграции"
run "прерванная миграция доделывается повторным запуском" \
    bash tests/test_migrate_interrupt.sh

head_ "Инвариант портов"
run "порт объявленный, записанный и у клиентов — один" bash tests/test_ports.sh

head_ "Прерывание операций"
run "повторный запуск после смерти посередине приводит к согласованному состоянию" \
    bash tests/test_interrupt.sh

head_ "Аудит shell-паттернов"
run "новых мест того же класса не появилось" "$PY" tests/audit_shell_patterns.py

head_ "Ловушки bash"
run "занятые порты и адреса, конфиг без ключа"     bash tests/test_bash_traps.sh

head_ "Сухой прогон"
run "--plan показывает то, что будет, и не трогает диск" \
    bash tests/test_plan.sh

head_ "Переход между ветками"
run "конфиги слоя 2.0 переживают переход с main" \
    bash tests/test_migration_main_to_beta.sh

head_ "Проверка обновлений"
run "таблица компонентов сравнивает со своей веткой" \
    bash tests/test_upstream_branch.sh overlay/bin/awg-upstream-check.sh
run "кнопка в боте сравнивает со своей веткой" \
    "$PY" tests/test_update_branch.py

run "AmneziaWG 3.1, совместимость и откат" "$PY" tests/test_awg31.py
run "Independent parallel 3.1" "$PY" tests/test_parallel31.py
run "TestA, TestB и TestC — выбор профиля в боте" "$PY" tests/test_bot_testa.py

head_ "Бот"
run "меню обфускации: предупреждение, фон, исход" "$PY" tests/test_bot_obfuscation.py
run "постраничный список клиентов"                "$PY" tests/test_bot_paging.py
run "пояснение про «version 3.1» у слоя 3.0"      "$PY" tests/test_bot_v3_note.py

head_ "Статистика"
run "карточка клиента суммирует его интерфейсы" "$PY" tests/test_stats_client.py
run "VLESS: общая история, сбросы счётчиков и диагностика" "$PY" tests/test_vless_stats.py
run "VLESS: обновление инструментов без изменения AWG" "$PY" tests/test_vless_management.py
run "счётчик считает людей, а не конфиги"       "$PY" tests/test_stats_overview.py

run "Безопасное обновление из меню и Telegram" python3 tests/test_update_ui.py
run "Восстановление после SIGKILL" python3 tests/test_sigkill.py
run "Обновление с проверкой" python3 tests/test_safe_update.py
run "Архивы и сроки" python3 tests/test_release.py

printf '\n\033[1m%s\033[0m\n' "Итог"
printf '  прошло %d, упало %d' "$pass" "$fail"
[ "$skipped" -gt 0 ] && printf ', пропущено по фильтру %d' "$skipped"
printf '\n'
if [ "$fail" != 0 ]; then
    printf '  упавшие:%s\n' "$FAILED"
    exit 1
fi
