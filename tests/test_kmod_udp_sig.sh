#!/bin/bash
# SPDX-License-Identifier: GPL-3.0-or-later
# Патч сигнатуры setup_udp_tunnel_sock для ПАКЕТНОГО модуля.
#
# Зачем. Апстрим выбирает форму вызова по НОМЕРУ версии ядра
# (`#if LINUX_VERSION_CODE < KERNEL_VERSION(7, 1, 5)` в src/compat/compat.h), а
# Ubuntu внесла новую сигнатуру бэкпортом в 7.0.0-38 и в HWE-ядро 24.04, номер
# не тронув. Макрос срабатывает и сборка падает на «incompatible pointer type»
# — upstream issue #259. Положило это именно ЭТОТ слой: модуль не пересобрался
# после обновления ядра, оба юнита ушли в failed, 62 клиента остались без
# связи, а ваниль работала (ей нужен штатный wireguard) — и беда читалась как
# «сломался только AmneziaWG».
#
# Здесь модуль приходит ПАКЕТОМ из PPA, поэтому патчится дерево
# /usr/src/amneziawg-*, из которого DKMS пересобирает модуль на каждом новом
# ядре. Что меряется:
#
#   порядок   — патч накладывается ДО проверки загрузки, а пересборка только
#               ПОСЛЕ и только в ветке отказа. Пересборка на работающем
#               модуле гасила бы живые интерфейсы на ровном месте;
#   трубы     — в обеих функциях перебор каталогов идёт глобом, а не
#               `ls … | head -1`: под pipefail такая труба отдаёт 141, и
#               условие от 141 становится ложным. Класс в проекте уже ловили;
#   оговорка  — обновление пакета перезапишет /usr/src и смоет патч. Это
#               названо вслух в коде; если текст исчезнет, следующий читатель
#               будет считать проблему закрытой;
#   поведение — патчер идемпотентен и ГРОМКО отказывает без якоря.
#
# Раздел 4 требует рабочего python3; без него он пропускается, и пропуск
# объявляется вслух, в том числе аннотацией для CI.
#
#   bash tests/test_kmod_udp_sig.sh

fail=0
ROOT="$(cd "$(dirname "$(readlink -f "$0")")/.." && pwd)"
cd "$ROOT" || exit 1

ok()  { printf '  ✔ %s\n' "$1"; }
bad() { printf '  ✘ %s\n' "$1"; [ $# -gt 1 ] && printf '     %s\n' "$2"; fail=1; }
head_() { printf '\n\033[1m%s\033[0m\n' "$1"; }

SRCF=patches/antizapret-awg-integration.sh
PATCHER=patches/kmod-udp-tunnel-sig.py

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

# ═══════════════════════════════════════════════════════════════════════════
head_ "1. Патчер и функции на месте"
if [ ! -f "$PATCHER" ]; then
    bad "нет $PATCHER" "патч совместимости накладывать нечем"
    printf '\n'; echo "═══ ЕСТЬ ПАДЕНИЯ ═══"; exit 1
fi
ok "$PATCHER существует"
PK="$(sed -n '/^patch_kmod_src()/,/^}$/p' "$SRCF")"
RB="$(sed -n '/^rebuild_kmod()/,/^}$/p' "$SRCF")"
IA="$(sed -n '/^install_awg()/,/^}$/p' "$SRCF")"
miss=""
[ -n "$PK" ] || miss="$miss patch_kmod_src"
[ -n "$RB" ] || miss="$miss rebuild_kmod"
[ -n "$IA" ] || miss="$miss install_awg"
if [ -n "$miss" ]; then
    bad "не нашли в $SRCF:$miss" "мерить нечего"
    printf '\n'; echo "═══ ЕСТЬ ПАДЕНИЯ ═══"; exit 1
fi
ok "patch_kmod_src, rebuild_kmod и install_awg вырезаны из настоящего файла"
case "$PK" in
    *'$SIGPATCH'*) ok "patch_kmod_src зовёт патчер" ;;
    *) bad "patch_kmod_src не зовёт патчер" "модуль не соберётся на ядрах с бэкпортом (#259)" ;;
esac

# ═══════════════════════════════════════════════════════════════════════════
head_ "2. ПОРЯДОК: патч до проверки загрузки, пересборка — только после"
n_patch="$(printf '%s\n' "$IA" | grep -n 'patch_kmod_src' | head -1 | cut -d: -f1)"
n_probe="$(printf '%s\n' "$IA" | grep -n 'modprobe amneziawg' | head -1 | cut -d: -f1)"
n_rb="$(printf '%s\n'    "$IA" | grep -n 'rebuild_kmod'  | head -1 | cut -d: -f1)"
if [ -z "$n_patch" ] || [ -z "$n_probe" ] || [ -z "$n_rb" ]; then
    bad "не нашли все три шага" \
        "patch=${n_patch:-нет} modprobe=${n_probe:-нет} rebuild=${n_rb:-нет}"
else
    [ "$n_patch" -lt "$n_probe" ] && ok "патч накладывается до проверки загрузки" \
        || bad "патч после проверки загрузки" \
               "на рабочем модуле он не наложится вовсе — и следующее обновление ядра положит слой"
    [ "$n_rb" -gt "$n_probe" ] && ok "пересборка только после проверки" \
        || bad "пересборка раньше проверки загрузки" \
               "рабочий модуль будет пересобран на ровном месте, с гашением живых интерфейсов"
fi

# ═══════════════════════════════════════════════════════════════════════════
head_ "3. Труб с ls нет: перебор каталогов — глобом"
# `ls /usr/src/amneziawg-* | head -1` под pipefail отдаёт 141: head выходит по
# первой строке, ls получает SIGPIPE. Подстановка унесла бы 141 наружу, и
# «версия не определилась» выглядело бы как «каталога нет».
for pair in "patch_kmod_src:$PK" "rebuild_kmod:$RB"; do
    nm="${pair%%:*}"; body="${pair#*:}"
    # Сравниваем только КОД. Запрещённый приём законно упомянут в пояснении
    # рядом («глоб, а не ls … | head -1»), и проверка по всему тексту ловила
    # собственный комментарий — ложное падение на верном коде.
    code="$(printf '%s\n' "$body" | grep -v '^[[:space:]]*#')"
    case "$code" in
        *'ls '*'|'*) bad "в $nm осталась труба с ls" "под pipefail отдаст 141" ;;
        *) ok "в $nm труб с ls нет" ;;
    esac
    case "$body" in
        *'for d in /usr/src/amneziawg-*'*) ok "и каталоги перебираются глобом ($nm)" ;;
        *) bad "в $nm нет перебора глобом" "$body" ;;
    esac
done

# ═══════════════════════════════════════════════════════════════════════════
head_ "4. Поведение патчера"
PY_OK=0
if command -v python3 >/dev/null 2>&1 && [ "$(python3 -c 'print(1)' 2>/dev/null)" = "1" ]; then
    PY_OK=1
fi
if [ "$PY_OK" != 1 ]; then
    printf '  ⚠ ПРОПУЩЕНО: рабочего python3 нет — поведение патчера не проверено\n'
    printf '::notice title=test_kmod_udp_sig::раздел 4 пропущен: нет рабочего python3, поведение патчера НЕ проверено\n'
else
    S="$WORK/amneziawg-1.0.0"; mkdir -p "$S/compat"
    {
        echo '#if LINUX_VERSION_CODE < KERNEL_VERSION(5, 6, 0)'
        echo '#define something_else(x) (x)'
        echo '#endif'
        echo '#if LINUX_VERSION_CODE < KERNEL_VERSION(7, 1, 5)'
        echo '#include <net/udp_tunnel.h>'
        echo '#define setup_udp_tunnel_sock(net, sk, sock_cfg) setup_udp_tunnel_sock(net, sk->sk_socket, sock_cfg)'
        echo '#define udp_tunnel_sock_release(sk) udp_tunnel_sock_release(sk->sk_socket)'
        echo '#endif'
    } > "$S/compat/compat.h"
    printf 'ccflags-y := -DX\namneziawg-y := main.o\n' > "$S/Kbuild"

    if out="$(python3 "$PATCHER" "$S" 2>&1)"; then
        ok "патч применился к дереву вида /usr/src/amneziawg-*"
    else
        bad "патч не применился" "$out"
    fi
    grep -q 'AWG_UDP_TUNNEL_TAKES_SOCK' "$S/compat/compat.h" \
        && ok "метка в compat.h" || bad "метки в compat.h нет"
    grep -q 'AWG_UDP_TUNNEL_TAKES_SOCK' "$S/Kbuild" \
        && ok "метка в Kbuild" || bad "метки в Kbuild нет"
    grep -q 'KERNEL_VERSION(7, 1, 5)' "$S/compat/compat.h" \
        && ok "апстримный порог сохранён запасным путём" || bad "порог версии потерян"
    grep -q 'KERNEL_VERSION(5, 6, 0)' "$S/compat/compat.h" \
        && ok "посторонний #if по версии не тронут" || bad "задет чужой #if"

    cp "$S/compat/compat.h" "$WORK/c1"; cp "$S/Kbuild" "$WORK/k1"
    python3 "$PATCHER" "$S" >/dev/null 2>&1
    cmp -s "$WORK/c1" "$S/compat/compat.h" && cmp -s "$WORK/k1" "$S/Kbuild" \
        && ok "повторный запуск ничего не меняет" \
        || bad "патч не идемпотентен" "в compat.h окажется два guard'а"

    S2="$WORK/amneziawg-2.0.0"; mkdir -p "$S2/compat"
    printf '#define unrelated 1\n' > "$S2/compat/compat.h"
    printf 'ccflags-y := -DX\n' > "$S2/Kbuild"
    if python3 "$PATCHER" "$S2" >/dev/null 2>&1; then
        bad "без якоря патчер вышел с успехом" "апстрим перепишет блок — и мы не заметим"
    else
        ok "без якоря — громкий отказ"
    fi
fi

# ═══════════════════════════════════════════════════════════════════════════
head_ "5. Оговорка про обновление пакета названа вслух"
# Обновление amneziawg-linux-kmod перезапишет /usr/src и смоет патч.
# Установщик кладёт его заново на каждом прогоне, но между обновлением пакета
# и следующим прогоном дерево апстримное. Если этот текст исчезнет, следующий
# читатель будет считать беду закрытой — а она закрыта лишь до `apt upgrade`.
# Ищем по всему файлу, а не в теле функции: оговорка живёт в пояснении НАД
# patch_kmod_src, а sed-вырезка тела до него не достаёт. Первая версия этой
# проверки падала именно так — на верном коде.
if grep -qF 'перезапишет' "$SRCF" && grep -qF 'смоет патч' "$SRCF"; then
    ok "сказано, что обновление пакета смывает патч"
else
    bad "оговорка про обновление пакета исчезла" \
        "проблема будет считаться закрытой, а она закрыта лишь до apt upgrade"
fi
for s in '#259' 'триггер dpkg'; do
    grep -qF "$s" "$SRCF" && ok "в установщике упомянут «$s»" \
        || bad "из установщика исчезло упоминание «$s»" "непонятно, чего не хватает для полного решения" ;
done

printf '\n'
[ "$fail" = 0 ] && echo "═══ ВСЁ ЗЕЛЁНОЕ ═══" || echo "═══ ЕСТЬ ПАДЕНИЯ ═══"
exit $fail
