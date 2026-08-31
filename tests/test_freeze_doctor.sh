#!/bin/bash
# SPDX-License-Identifier: GPL-3.0-or-later
# Диагностика заморозки: свидетель обязан не врать в обе стороны.
#
# Заморозка наблюдаемо неотличима от беды: и там и там у клиента есть файлы, а
# пира на сервере нет. Поэтому у неё есть собственный свидетель — метка
# .frozen/<имя>. Гашение красного по метке — опасная операция: поверив метке,
# доктор перестаёт видеть настоящую потерю пира. Значит проверять надо не
# «метка есть», а согласие метки со всем остальным:
#
#   пир вернулся в конфиг      → bad  (доступ есть, хотя не должен; так
#                                      выглядит восстановление из архива,
#                                      снятого ДО заморозки)
#   пир жив в ЯДРЕ             → bad  (заморозка бумажная: конфиг чист, а
#                                      человек ходит прямо сейчас — и это
#                                      единственный способ такое увидеть)
#   нет клиентского конфига    → bad  (метка держит адрес, а размораживать
#                                      нечем: ключ существовал только там)
#   адрес метки ≠ адрес файла  → bad  (занятость считается по метке, человек
#                                      подключается по файлу — адрес уедет двоим)
#   state ≠ frozen             → bad  (операция оборвана на полпути)
#
# И обратная сторона: замороженный клиент не должен выпадать из проверок,
# которые к заморозке отношения не имеют, — дубликата адреса прежде всего.
#
#   bash tests/test_freeze_doctor.sh

fail=0
ROOT="$(cd "$(dirname "$(readlink -f "$0")")/.." && pwd)"
cd "$ROOT" || exit 1

ok()  { printf '  ✔ %s\n' "$1"; }
bad() { printf '  ✘ %s\n' "$1"; [ $# -gt 1 ] && printf '     %s\n' "$2"; fail=1; }
head_() { printf '\n\033[1m%s\033[0m\n' "$1"; }

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

DOC=overlay/bin/awg-doctor.sh
FRZ_FN="$(sed -n '/^check_frozen()/,/^}$/p' "$DOC")"
PEER_FN="$(sed -n '/^check_peers()/,/^}$/p' "$DOC")"
PLAN_FN="$(sed -n '/^check_plan()/,/^}$/p' "$DOC")"
for v in FRZ_FN PEER_FN PLAN_FN; do
    [ -n "${!v}" ] || { bad "не нашли ${v%_FN} в $DOC" "мерить нечего"; echo; exit 1; }
done

IFACE=antizapret-awg
S="$WORK/stub"; mkdir -p "$S"
KERNEL="$WORK/kernel"; : > "$KERNEL"
{
    echo '#!/bin/bash'
    echo 'case "${1:-}" in'
    echo '  pubkey) read -r k; printf "PUB-%s\n" "$k" ;;'
    echo '  show) [ "${3:-}" = peers ] && cat "${AWG_STUB_KERNEL:?}" ;;'
    echo 'esac'
    echo 'exit 0'
} > "$S/awg"
chmod +x "$S/awg"
# Интерфейс «поднят»: без этого проверка по ядру не выполняется вовсе, и набор
# зеленел бы, ничего не измеряя.
printf '#!/bin/bash\nexit 0\n' > "$S/ip"
chmod +x "$S/ip"

# ── стенд ───────────────────────────────────────────────────────────────────
mk() {  # mk <каталог>
    local d="$1"
    rm -rf "$d"; mkdir -p "$d/etc" "$d/clients/antizapret"
    printf '[Interface]\nPrivateKey = SRV\n' > "$d/etc/$IFACE.conf"
    : > "$KERNEL"
}
client() {  # client <каталог> <имя> <адрес>
    printf '[Interface]\nPrivateKey = K-%s\nAddress = %s/32\n\n[Peer]\nPublicKey = PUB-SRV\n' \
        "$2" "$3" > "$1/clients/antizapret/antizapret-$2-am.conf"
}
peer() {  # peer <каталог> <имя> <адрес>
    printf '\n[Peer]\n# %s\nPublicKey = PUB-K-%s\nAllowedIPs = %s/32\n' \
        "$2" "$2" "$3" >> "$1/etc/$IFACE.conf"
}
mark() {  # mark <каталог> <имя> <адрес> <состояние> [ключ]
    mkdir -p "$1/clients/antizapret/.frozen"
    printf 'name=%s\nsvc=antizapret\naddress=%s\npubkey=%s\nstate=%s\nsince=1\n' \
        "$2" "$3" "${5-PUB-K-$2}" "$4" > "$1/clients/antizapret/.frozen/$2"
}
kernel_has() { printf 'PUB-K-%s\n' "$1" >> "$KERNEL"; }

runfn() {  # runfn <функция> <каталог>
    ( PATH="$S:$PATH"; export AWG_STUB_KERNEL="$KERNEL"
      ok()   { printf 'OK %s\n' "$*"; }
      bad()  { printf 'BAD %s | %s\n' "$1" "${2:-}"; }
      warn() { printf 'WARN %s\n' "$*"; }
      eval "$FRZ_FN"; eval "$PEER_FN"
      "$1" "$2/etc/$IFACE.conf" "$2/clients/antizapret" "$IFACE" )
}

# ═══════════════════════════════════════════════════════════════════════════
head_ "1. Исправная заморозка: сказано ровно одно, и это не жалоба"
D="$WORK/a"; mk "$D"
client "$D" alice 10.29.9.2; mark "$D" alice 10.29.9.2 frozen
client "$D" bob 10.29.9.3;   peer "$D" bob 10.29.9.3; kernel_has bob
out="$(runfn check_frozen "$D")"
case "$out" in
    *BAD*) bad "исправная заморозка названа бедой" "$out" ;;
    *"1 клиентов заморожены"*) ok "заморозка названа вслух и не как поломка" ;;
    *) bad "о заморозке не сказано ничего" "отобранный доступ нигде не виден: «$out»" ;;
esac

head_ "2. …и check_peers не считает замороженного потерянным"
out="$(runfn check_peers "$D")"
case "$out" in
    *BAD*"ключа нет среди пиров"*) bad "замороженный назван потерянным" \
        "совет «заведи клиентов заново» уничтожил бы заморозку: $out" ;;
    *) ok "потерянным не назван" ;;
esac
case "$out" in
    *"1 из 2 клиентов есть среди пиров, 1 заморожены"*) ok "и знаменатель назван вслух" ;;
    *"все 2 клиентов есть среди пиров"*) bad "сказано «все 2 есть среди пиров»" \
        "у одного из них доступа нет — строка читается как «у всех всё хорошо»" ;;
    *) bad "непонятный итог" "$out" ;;
esac

# ═══════════════════════════════════════════════════════════════════════════
head_ "3. Пир вернулся в конфиг — доступ есть, хотя не должен"
D="$WORK/b"; mk "$D"
client "$D" alice 10.29.9.2; mark "$D" alice 10.29.9.2 frozen
peer "$D" alice 10.29.9.2
out="$(runfn check_frozen "$D")"
case "$out" in
    *BAD*"пир снова в конфиге"*) ok "найдено" ;;
    *) bad "воскресший доступ не замечен" "$out" ;;
esac
case "$out" in
    *freeze-sync*) ok "и сказано, чем чинить" ;;
    *) bad "совета нет" "$out" ;;
esac

head_ "4. Пир жив в ЯДРЕ, хотя из конфига убран — заморозка бумажная"
D="$WORK/c"; mk "$D"
client "$D" alice 10.29.9.2; mark "$D" alice 10.29.9.2 frozen
kernel_has alice
out="$(runfn check_frozen "$D")"
case "$out" in
    *BAD*"ЖИВ в интерфейсе"*) ok "найдено по ядру, а не по файлу" ;;
    *) bad "бумажная заморозка не замечена" \
        "конфиг чист, человек ходит прямо сейчас: $out" ;;
esac

head_ "5. Метка без клиентского конфига — бронь, по которой нечего вернуть"
D="$WORK/d"; mk "$D"
mark "$D" ghost 10.29.9.7 frozen
out="$(runfn check_frozen "$D")"
case "$out" in
    *BAD*"нет клиентского конфига"*) ok "найдено" ;;
    *) bad "осиротевшая метка не замечена" "адрес забронирован навсегда: $out" ;;
esac

head_ "6. Адрес метки разошёлся с адресом в конфиге клиента"
D="$WORK/e"; mk "$D"
client "$D" alice 10.29.9.2; mark "$D" alice 10.29.9.9 frozen
out="$(runfn check_frozen "$D")"
case "$out" in
    *BAD*"адрес в метке и в конфиге разный"*) ok "найдено" ;;
    *) bad "расхождение адресов не замечено" "адрес уедет двоим: $out" ;;
esac

head_ "7. Операция оборвана на полпути"
D="$WORK/f"; mk "$D"
client "$D" alice 10.29.9.2; mark "$D" alice 10.29.9.2 freezing
out="$(runfn check_frozen "$D")"
case "$out" in
    *BAD*"оборваны на полпути"*) ok "найдено" ;;
    *) bad "оборванная заморозка выдана за исправную" "$out" ;;
esac

head_ "8. Метка без ключа — проверить отзыв нечем"
D="$WORK/g"; mk "$D"
client "$D" alice 10.29.9.2; mark "$D" alice 10.29.9.2 frozen ""
out="$(runfn check_frozen "$D")"
case "$out" in
    *BAD*"нет ключа"*) ok "сказано, что проверять нечем" ;;
    *) bad "метка без ключа принята за исправную" "$out" ;;
esac

# ═══════════════════════════════════════════════════════════════════════════
head_ "9. Замороженные не выпадают из проверки дубликата адреса"
# Гашение красного по метке не должно уносить с собой проверки, к заморозке
# отношения не имеющие: на дубликате адреса стоит выдача следующего клиента.
D="$WORK/h"; mk "$D"
client "$D" alice 10.29.9.2; mark "$D" alice 10.29.9.2 frozen
client "$D" bob 10.29.9.2;   peer "$D" bob 10.29.9.2; kernel_has bob
out="$(runfn check_peers "$D")"
case "$out" in
    *BAD*"делят адрес"*) ok "дубликат адреса по-прежнему найден" ;;
    *) bad "дубликат адреса пропущен из-за метки" "$out" ;;
esac

# ═══════════════════════════════════════════════════════════════════════════
head_ "10. Пустой каталог меток не выдаёт снятый слой за неснятый"
D="$WORK/i"; mk "$D"
rm -f "$D/etc/$IFACE.conf"
mkdir -p "$D/clients/antizapret/.frozen"
# shellcheck disable=SC2034  # AWG_DIR читает вырезанная check_plan через eval
out="$( AWG_DIR="$D/etc"
        ok()   { printf 'OK %s\n' "$*"; }
        bad()  { printf 'BAD %s | %s\n' "$1" "${2:-}"; }
        warn() { printf 'WARN %s\n' "$*"; }
        eval "$PLAN_FN"
        check_plan 0 "$IFACE" "$D/clients/antizapret" "$IFACE" )"
case "$out" in
    *"каталог клиентов"*) bad "пустой .frozen выдан за остатки слоя" \
        "жалоба на исправно снятом слое: $out" ;;
    *) ok "пустой каталог меток слоя не воскрешает" ;;
esac
# …но непустой — воскрешает, иначе проверка перестала бы работать вовсе
mark "$D" alice 10.29.9.2 frozen
# shellcheck disable=SC2034  # AWG_DIR читает вырезанная check_plan через eval
out="$( AWG_DIR="$D/etc"
        ok()   { printf 'OK %s\n' "$*"; }
        bad()  { printf 'BAD %s | %s\n' "$1" "${2:-}"; }
        warn() { printf 'WARN %s\n' "$*"; }
        eval "$PLAN_FN"
        check_plan 0 "$IFACE" "$D/clients/antizapret" "$IFACE" )"
case "$out" in
    *"каталог клиентов"*) ok "а метка внутри — по-прежнему остаток слоя" ;;
    *) bad "непустой каталог меток не замечен" "$out" ;;
esac

printf '\n'
[ "$fail" = 0 ] && echo "═══ ВСЁ ЗЕЛЁНОЕ ═══" || echo "═══ ЕСТЬ ПАДЕНИЯ ═══"
exit $fail
