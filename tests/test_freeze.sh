#!/bin/bash
# SPDX-License-Identifier: GPL-3.0-or-later
# Заморозка клиента: доступ отобран, конфиг цел, адрес занят.
#
# Обещание заморозки: человек, у которого кончился срок, теряет доступ, но НЕ
# теряет конфиг. После оплаты доступ возвращается тем же файлом — ничего
# переимпортировать не нужно. Отсюда три свойства, каждое из которых ломается
# молча, и потому меряется здесь поведением, а не чтением кода:
#
#   доступ отобран  — [Peer] снят и с сервера, и из ядра. Проверять по одному
#                     серверному конфигу нельзя: его правит сама заморозка, а
#                     `awg set … remove` заглушен и может не доехать до демона.
#                     Такая «бумажная» заморозка выглядит удавшейся, а человек
#                     продолжает ходить, пока сервис не перезапустят;
#   конфиг цел      — клиентские файлы не тронуты вовсе. Они и есть источник
#                     разморозки: приватный ключ, preshared-key и адрес живут
#                     только там. Разморозка, потерявшая PSK, поднимет пира, у
#                     которого не сойдётся ни один handshake, — и это молчание
#                     ровно в момент оплаты;
#   адрес занят     — раньше занятость считалась ТОЛЬКО по AllowedIPs в
#                     серверном конфиге, то есть по строке, которую заморозка
#                     сама и снимает. Адрес замороженного немедленно уходил бы
#                     следующему покупателю, а разморозка сажала бы двух пиров
#                     на один /32: маршрут достаётся одному из них наугад, и
#                     пострадали бы оба заплативших.
#
# Стенд гоняет НАСТОЯЩИЙ диспетчер: берётся копия overlay/bin/client-awg.sh, в
# ней переписываются три строки путей, и подмена проверяется — иначе тест,
# промахнувшийся мимо строки, ушёл бы работать по боевым путям машины.
#
#   bash tests/test_freeze.sh

fail=0
ROOT="$(cd "$(dirname "$(readlink -f "$0")")/.." && pwd)"
cd "$ROOT" || exit 1

ok()  { printf '  ✔ %s\n' "$1"; }
bad() { printf '  ✘ %s\n' "$1"; [ $# -gt 1 ] && printf '     %s\n' "$2"; fail=1; }
head_() { printf '\n\033[1m%s\033[0m\n' "$1"; }

command -v flock >/dev/null 2>&1 || { echo "  ⚠ нет flock — набор пропущен"; exit 0; }

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

D="$WORK/stand"
BIN="$D/bin"
STUB="$D/stub"
mkdir -p "$BIN" "$STUB" "$D/etc" "$D/clients"

# ── подставные awg и ip ─────────────────────────────────────────────────────
# Ядро у заглушки настоящее по смыслу: список пиров живёт в файле, `awg set`
# его меняет, `awg show peers` его печатает. Заглушка, у которой `set` ничего
# не делает, а `show` печатает пустоту, зеленела бы на любой реализации —
# включая ту, что не отзывает доступ вообще.
KERNEL="$D/kernel.peers"
: > "$KERNEL"
cat > "$STUB/awg" <<'AWGEOF'
#!/bin/bash
K="${AWG_STUB_KERNEL:?}"
case "${1:-}" in
    genkey|genpsk)
        head -c 32 /dev/urandom | base64 | tr -d '\n' ;;
    pubkey)
        # Детерминированно и ровно 44 символа, как настоящий ключ WireGuard:
        # проверка годности ключа в разморозке смотрит и на длину.
        read -r k
        h="$(printf '%s' "$k" | md5sum | cut -c1-32)"
        printf '%s%s=' "$h" "${h:0:11}" ;;
    set)
        iface="$2"; shift 2
        [ "${1:-}" = peer ] || exit 0
        pub="$2"; shift 2
        if [ "${1:-}" = remove ]; then
            grep -vxF "$iface $pub" "$K" > "$K.t" || true
            mv -f "$K.t" "$K"
        else
            grep -qxF "$iface $pub" "$K" || printf '%s %s\n' "$iface" "$pub" >> "$K"
        fi ;;
    show)
        iface="$2"
        case "${3:-}" in
            peers) awk -v i="$iface" '$1==i {print $2}' "$K" ;;
            public-key) printf 'СЕРВЕР-КЛЮЧ' ;;
        esac ;;
esac
exit 0
AWGEOF
chmod +x "$STUB/awg"

cat > "$STUB/ip" <<'IPEOF'
#!/bin/bash
case "${1:-}" in
    # Публичный адрес: иначе server_host уходит в интернет за api.ipify.org.
    route) printf 'src 203.0.113.7\n' ;;
    link)  exit 0 ;;
    -4)    printf 'iface 10.29.9.1/24\n' ;;
esac
exit 0
IPEOF
chmod +x "$STUB/ip"

# ── копия слоя с путями, уведёнными на стенд ────────────────────────────────
cp overlay/bin/client-awg.sh overlay/bin/awg-export.py "$BIN/"
sed -i "s#^AWG_DIR=\"/etc/amnezia/amneziawg\"#AWG_DIR=\"$D/etc\"#" "$BIN/client-awg.sh"
sed -i "s#^CLIENT_DIR=\"/opt/antizapret-awg/clients\"#CLIENT_DIR=\"$D/clients\"#" "$BIN/client-awg.sh"
sed -i "s#^EXPIRY_FILE=\"/opt/antizapret-awg/expiry.tsv\"#EXPIRY_FILE=\"$D/expiry.tsv\"#" "$BIN/client-awg.sh"
chmod +x "$BIN/client-awg.sh"

# Подмена ОБЯЗАНА состояться. Промахнувшийся sed оставил бы боевые пути, и
# набор пошёл бы править /etc/amnezia на живой машине, выглядя при этом
# обычным зелёным тестом.
head_ "0. Стенд подменил пути, а не сделал вид"
miss=""
grep -q "^AWG_DIR=\"$D/etc\"$" "$BIN/client-awg.sh"        || miss="$miss AWG_DIR"
grep -q "^CLIENT_DIR=\"$D/clients\"$" "$BIN/client-awg.sh" || miss="$miss CLIENT_DIR"
grep -q "^EXPIRY_FILE=\"$D/expiry.tsv\"$" "$BIN/client-awg.sh" || miss="$miss EXPIRY_FILE"
if [ -n "$miss" ]; then
    bad "не подменены:$miss" "набор пошёл бы по боевым путям — прерываю"
    printf '\n'; exit 1
fi
ok "все три пути ведут в каталог стенда"

# ── состояние слоя ──────────────────────────────────────────────────────────
cat > "$D/etc/services.env" <<EOF
LAYER2=1
LAYER3=0
AZ_IFACE=antizapret-awg
AZ_SUBNET=10.29.9
AZ_PORT=51820
AZ_DNS=10.29.9.1
AZ_SPLIT=0
EOF
printf "AWG_Jc='4'\nAWG_S1='15'\n" > "$D/etc/obfuscation.env"
printf '[Interface]\nPrivateKey = СЕРВЕРСКИЙ-ПРИВАТНЫЙ-КЛЮЧ\nListenPort = 51820\n' \
    > "$D/etc/antizapret-awg.conf"

SRV="$D/etc/antizapret-awg.conf"
CLD="$D/clients/antizapret"
FRZ="$CLD/.frozen"

# Код возврата отдаётся своим кодом возврата, а не переменной: awgc зовут из
# подстановки команд, то есть из подоболочки, и присваивание наружу не выходит.
# На этом уже один набор был зелёным на непочиненном коде.
awgc() {  # awgc <аргументы client-awg.sh> → вывод; код возврата — свой
    PATH="$STUB:$PATH" AWG_STUB_KERNEL="$KERNEL" AWG_LOCK="$D/lock" \
        bash "$BIN/client-awg.sh" "$@" 2>&1
}
pub_of() {  # pub_of <клиентский conf> → публичный ключ клиента
    local k; k="$(sed -n 's/^PrivateKey *= *//p' "$1" | head -1)"
    PATH="$STUB:$PATH" AWG_STUB_KERNEL="$KERNEL" sh -c "printf '%s' '$k' | awg pubkey"
}
in_conf()   { grep -qF "PublicKey = $1" "$SRV"; }
in_kernel() { grep -qxF "antizapret-awg $1" "$KERNEL"; }

# ═══════════════════════════════════════════════════════════════════════════
head_ "1. Заморозка отбирает доступ и не трогает файлы клиента"
awgc add alice antizapret >/dev/null
CONF="$CLD/antizapret-alice-am.conf"
if [ ! -f "$CONF" ]; then
    bad "клиент не создался" "$(awgc add alice2 antizapret)"
    printf '\n'; exit 1
fi
PUB="$(pub_of "$CONF")"
BEFORE="$(md5sum "$CONF" | cut -d' ' -f1)"
in_conf "$PUB"   && ok "до заморозки пир есть в серверном конфиге" || bad "пира нет ещё до заморозки"
in_kernel "$PUB" && ok "и в ядре"                                  || bad "в ядре пира нет ещё до заморозки"

awgc freeze alice antizapret >/dev/null
in_conf "$PUB"   && bad "после заморозки [Peer] остался в серверном конфиге" || ok "[Peer] снят с сервера"
in_kernel "$PUB" && bad "после заморозки пир остался ЖИВ в ядре" \
                 || ok "и снят из ядра — заморозка не бумажная"
AFTER="$(md5sum "$CONF" | cut -d' ' -f1)"
[ "$BEFORE" = "$AFTER" ] && ok "клиентский конфиг не тронут байт в байт" \
    || bad "клиентский конфиг изменён" "переимпорт стал бы обязательным — обещание нарушено"
[ -f "$FRZ/alice" ] && ok "метка заморозки поставлена" || bad "метки нет" "заморозку нечем отличить от потери пира"
[ "$(sed -n 's/^state=//p' "$FRZ/alice")" = frozen ] && ok "и она объявлена завершённой" \
    || bad "состояние метки не frozen" "$(cat "$FRZ/alice" 2>/dev/null)"

# ═══════════════════════════════════════════════════════════════════════════
head_ "2. Адрес замороженного не уходит следующему клиенту"
ADDR="$(sed -n 's/^address=//p' "$FRZ/alice")"
awgc add bob antizapret >/dev/null
BADDR="$(sed -n 's/^Address *= *//p' "$CLD/antizapret-bob-am.conf" | head -1)"
BADDR="${BADDR%%/*}"
if [ "$BADDR" = "$ADDR" ]; then
    bad "новый клиент получил адрес замороженного ($ADDR)" \
        "после оплаты разморозка посадит двух пиров на один /32"
else
    ok "новому клиенту достался $BADDR, а не $ADDR"
fi

# ═══════════════════════════════════════════════════════════════════════════
head_ "3. Разморозка возвращает доступ ТЕМ ЖЕ конфигом"
awgc unfreeze alice antizapret >/dev/null
in_conf "$PUB"   && ok "пир вернулся в серверный конфиг" || bad "пир не вернулся" "человек заплатил, доступа нет"
in_kernel "$PUB" && ok "и в ядро"                        || bad "в ядро пир не загружен"
[ "$(md5sum "$CONF" | cut -d' ' -f1)" = "$BEFORE" ] && ok "клиентский конфиг по-прежнему тот же" \
    || bad "конфиг изменился за цикл заморозки" "переимпорт стал бы обязательным"
[ -e "$FRZ/alice" ] && bad "метка осталась после разморозки" "клиент числится замороженным, а ходит" \
    || ok "метка снята"

# PresharedKey — то самое поле, потеря которого не видна ничем: пир есть,
# доктор зелёный, а handshake невозможен.
CPSK="$(sed -n 's/^PresharedKey *= *//p' "$CONF" | head -1)"
SPSK="$(awk -v p="PublicKey = $PUB" '$0==p{f=1;next} f&&/^PresharedKey/{sub(/^PresharedKey *= */,"");print;exit}' "$SRV")"
[ -n "$CPSK" ] && [ "$CPSK" = "$SPSK" ] && ok "preshared-key вернулся тот же самый" \
    || bad "preshared-key потерян или другой" "у клиента «$CPSK», на сервере «$SPSK» — handshake не сойдётся"
# Строка «# имя» — по ней статистика и бот узнают, чей это пир.
grep -q "^# alice$" "$SRV" && ok "имя клиента вернулось в серверный конфиг" \
    || bad "пир вернулся безымянным" "клиент навсегда пропал бы из статистики и из бота"
[ "$(grep -cF "PublicKey = $PUB" "$SRV")" = 1 ] && ok "и ровно один [Peer], а не два" \
    || bad "пиров с этим ключом больше одного" "снятие потом уберёт оба"

# ═══════════════════════════════════════════════════════════════════════════
head_ "4. Повторные вызовы ничего не ломают"
awgc freeze alice antizapret >/dev/null
awgc freeze alice antizapret >/dev/null; rc1=$?
[ "$rc1" = 0 ] && ok "повторная заморозка не отказ" || bad "повторная заморозка вернула $rc1"
in_conf "$PUB" && bad "после двух заморозок пир на месте" || ok "и клиент по-прежнему заморожен"
awgc unfreeze alice antizapret >/dev/null
awgc unfreeze alice antizapret >/dev/null; rc2=$?
[ "$rc2" = 0 ] && ok "повторная разморозка не отказ" || bad "повторная разморозка вернула $rc2"
[ "$(grep -cF "PublicKey = $PUB" "$SRV")" = 1 ] && ok "дубликата [Peer] не появилось" \
    || bad "появился второй [Peer]" "$(grep -cF "PublicKey = $PUB" "$SRV") блоков"

# ═══════════════════════════════════════════════════════════════════════════
head_ "5. Воскресший доступ отзывается обратно"
# Так выглядит восстановление из архива, снятого ДО заморозки: серверный конфиг
# возвращается целиком, вместе с пирами замороженных, а метки остаются лежать.
# Без исполнителя заморозка была бы бумажкой: состояние есть, применить некому.
awgc freeze alice antizapret >/dev/null
printf '\n[Peer]\n# alice\nPublicKey = %s\nAllowedIPs = %s/32\n' "$PUB" "$ADDR" >> "$SRV"
PATH="$STUB:$PATH" AWG_STUB_KERNEL="$KERNEL" awg set antizapret-awg peer "$PUB" allowed-ips "$ADDR/32"
awgc freeze-sync antizapret >/dev/null; rc3=$?
[ "$rc3" = 0 ] && ok "freeze-sync отработал" || bad "freeze-sync вернул $rc3"
in_conf "$PUB"   && bad "воскресший [Peer] остался в конфиге" || ok "воскресший [Peer] снят снова"
in_kernel "$PUB" && bad "воскресший пир остался в ядре"       || ok "и из ядра тоже"

# ═══════════════════════════════════════════════════════════════════════════
head_ "6. Заморозка не выдаёт себя за удавшуюся, если пир остался в ядре"
# Отказ `awg set … remove` заглушается: без сверки по ядру команда отчиталась
# бы об успехе, а человек продолжал бы ходить до перезапуска сервиса.
awgc unfreeze alice antizapret >/dev/null
# Копия, а не обёртка: обёртка, зовущая «$STUB/awg», после подмены звала бы
# саму себя.
cp "$STUB/awg" "$STUB/awg.real"
cat > "$STUB/awg" <<EOF
#!/bin/bash
# «remove» молча не доезжает до демона — ровно то, что глушится в коде.
if [ "\${1:-}" = set ] && [ "\${5:-}" = remove ]; then exit 0; fi
exec "$STUB/awg.real" "\$@"
EOF
chmod +x "$STUB/awg"
out="$(awgc freeze alice antizapret)"; rc4=$?
[ "$rc4" != 0 ] && ok "команда завершилась отказом (код $rc4)" \
    || bad "заморозка отчиталась об успехе" "доступ при этом работает — это худший исход"
case "$out" in
    *"НЕ отозван"*) ok "и сказано, что доступ не отозван" ;;
    *) bad "молчание вместо объяснения" "$out" ;;
esac
[ "$(sed -n 's/^state=//p' "$FRZ/alice")" = freezing ] \
    && ok "метка осталась в состоянии «оборвана» — доктор это увидит" \
    || bad "метка объявлена завершённой" "оборванная заморозка выдана за исправную"
cp "$STUB/awg.real" "$STUB/awg"
awgc freeze-sync antizapret >/dev/null

# ═══════════════════════════════════════════════════════════════════════════
head_ "7. Удаление замороженного освобождает адрес"
awgc del alice antizapret >/dev/null
[ -e "$FRZ/alice" ] && bad "метка пережила удаление клиента" "адрес забронирован навсегда, а восстанавливать нечего" \
    || ok "метка снята вместе с клиентом"
awgc add carol antizapret >/dev/null
CADDR="$(sed -n 's/^Address *= *//p' "$CLD/antizapret-carol-am.conf" | head -1)"
[ "${CADDR%%/*}" = "$ADDR" ] && ok "освободившийся адрес $ADDR выдан заново" \
    || bad "адрес удалённого клиента остался занят" "получено ${CADDR%%/*}, ждали $ADDR"

# ═══════════════════════════════════════════════════════════════════════════
head_ "8. Опасные имена отвергаются"
# Имя уходит в путь метки, в комментарий серверного конфига и в поле expiry.tsv.
# Сегодня его набирает владелец, но по плану платной выдачи оно придёт снаружи.
for n in '../evil' 'a/b' '-rf' '..'; do
    out="$(awgc add "$n" antizapret)"; rcn=$?
    [ "$rcn" != 0 ] && ok "add '$n' отвергнуто" || bad "add '$n' принято" "$out"
done
out="$(awgc freeze '../evil' antizapret)"; rcn=$?
[ "$rcn" != 0 ] && ok "freeze '../evil' отвергнуто" || bad "freeze '../evil' принято" "$out"
out="$(awgc add 'Вася' antizapret)"; rcn=$?
[ "$rcn" != 0 ] && ok "add с кириллицей отвергнуто (новое имя обязано быть скучным)" \
    || bad "кириллица принята в новое имя" "$out"

# ═══════════════════════════════════════════════════════════════════════════
head_ "9. Сроки: что по истечении — удалить или заморозить"
EXP="$D/expiry.tsv"
awgc add temp1 antizapret --ttl 30m >/dev/null
[ "$(awk -F'\t' 'NR==1{print NF}' "$EXP")" = 3 ] \
    && ok "обычный временный клиент оставляет строку из трёх полей" \
    || bad "формат expiry.tsv изменился без просьбы" "$(cat "$EXP")"

awgc add temp2 antizapret --ttl 30m --on-expiry freeze >/dev/null
grep -q $'temp2\tantizapret\t[0-9]*\tfreeze$' "$EXP" \
    && ok "просьба заморозить записана четвёртой колонкой" || bad "четвёртой колонки нет" "$(cat "$EXP")"

out="$(awgc add temp3 antizapret --on-expiry freeze)"; rcn=$?
[ "$rcn" != 0 ] && ok "--on-expiry без --ttl отвергнуто" || bad "обещана заморозка, которая не наступит" "$out"

# Строка, у которой срок ЕЩЁ НЕ наступил, переписывается на каждом тике
# таймера. Потеряв на ней четвёртую колонку, слой удалил бы клиента вместо
# заморозки — и удалил бы через пять минут после первого же тика.
awgc expire-check >/dev/null
grep -q $'temp2\tantizapret\t[0-9]*\tfreeze$' "$EXP" \
    && ok "тик таймера не стёр просьбу заморозить" \
    || bad "четвёртая колонка стёрта на первом же тике" "$(cat "$EXP")"

# сроки в прошлое — и прогон таймера
awk -F'\t' 'BEGIN{OFS="\t"} {$3=1; print}' "$EXP" > "$EXP.t" && mv -f "$EXP.t" "$EXP"
T1PUB="$(pub_of "$CLD/antizapret-temp1-am.conf")"
T2PUB="$(pub_of "$CLD/antizapret-temp2-am.conf")"
awgc expire-check >/dev/null
[ -f "$CLD/antizapret-temp1-am.conf" ] && bad "клиент без --on-expiry не удалён" "прежнее поведение изменилось" \
    || ok "клиент без --on-expiry удалён, как и раньше"
if [ -f "$CLD/antizapret-temp2-am.conf" ]; then
    ok "клиент с --on-expiry freeze уцелел"
    [ -f "$FRZ/temp2" ] && ok "и заморожен" || bad "уцелел, но не заморожен" "срок прошёл, доступ остался"
    in_conf "$T2PUB" && bad "доступ у него остался" || ok "доступ отобран"
else
    bad "клиент с --on-expiry freeze УДАЛЁН" "заморозка обойдена, файлы стёрты, переимпорт неизбежен"
fi
: "$T1PUB"
[ -s "$EXP" ] && bad "строки сроков остались после обработки" "$(cat "$EXP")" \
    || ok "обработанные строки сняты"

# ═══════════════════════════════════════════════════════════════════════════
head_ "10. Неудачное действие по сроку не делает клиента бессрочным"
# Прежде строка снималась в любом случае: одна неудачная попытка — и о клиенте
# больше не вспоминал никто.
awgc add temp4 antizapret --ttl 30m --on-expiry freeze >/dev/null
awk -F'\t' 'BEGIN{OFS="\t"} {$3=1; print}' "$EXP" > "$EXP.t" && mv -f "$EXP.t" "$EXP"
chmod 000 "$CLD/antizapret-temp4-am.conf"
awgc expire-check >/dev/null
chmod 600 "$CLD/antizapret-temp4-am.conf"
grep -q '^temp4' "$EXP" && ok "срок остался — таймер попробует снова" \
    || bad "срок снят после неудачи" "клиент стал бессрочным молча"

# ═══════════════════════════════════════════════════════════════════════════
head_ "11. Серверный конфиг не обнуляется, когда записать его не удалось"
# Вычистка [Peer] шла через open(path,"w"), то есть усекала файл ДО того, как в
# него что-то записано. Смерть в этом окне оставляла нулевой конфиг — вместе с
# PrivateKey сервера и всеми остальными пирами, а восстановить его нечем.
# Здесь окно воспроизводится отказом записи: каталог только на чтение.
awgc add dave antizapret >/dev/null
DPUB="$(pub_of "$CLD/antizapret-dave-am.conf")"
SRVSUM="$(md5sum "$SRV" | cut -d' ' -f1)"
chmod 500 "$D/etc"
out="$(awgc freeze dave antizapret)"; rc5=$?
chmod 700 "$D/etc"
[ -s "$SRV" ] && ok "серверный конфиг не пуст" \
    || bad "серверный конфиг обнулён" "потерян ключ сервера и все пиры — восстановить нечем"
[ "$(md5sum "$SRV" | cut -d' ' -f1)" = "$SRVSUM" ] && ok "и не изменён вовсе" \
    || bad "конфиг изменён при неудачной записи" "правка прошла наполовину"
in_conf "$DPUB" && ok "пир на месте" || bad "пир потерян при неудачной записи"
[ "$rc5" != 0 ] && ok "и команда сказала об отказе (код $rc5)" \
    || bad "заморозка отчиталась об успехе" "$out"

# ═══════════════════════════════════════════════════════════════════════════
head_ "12. Клиент никогда не остаётся без пира И без метки разом"
# Это инвариант порядка операций. Метка пишется ПЕРВОЙ именно затем, чтобы
# отказ на полпути оставлял состояние «метка есть, пир жив» — заметное доктору
# и починяемое повтором. При обратном порядке (сначала снять пира, потом
# пометить) отказ записи метки оставил бы клиента без доступа и без единого
# следа о том, что это сделано намеренно: доктор назвал бы его потерянным и
# посоветовал бы «завести заново», то есть уничтожить ключ и адрес.
#
# Отказ воспроизводится честно: на месте каталога меток лежит обычный файл,
# поэтому создать метку физически нельзя. Правами это не воспроизвести —
# marker_write чинит их сам, и это правильно.
awgc add erin antizapret >/dev/null
EPUB="$(pub_of "$CLD/antizapret-erin-am.conf")"
rm -rf "$FRZ"; : > "$FRZ"
out="$(awgc freeze erin antizapret)"; rc6=$?
rm -f "$FRZ"
[ "$rc6" != 0 ] && ok "заморозка сказала об отказе (код $rc6)" \
    || bad "заморозка отчиталась об успехе" "$out"
if [ -f "$FRZ/erin" ] || in_conf "$EPUB"; then
    ok "клиент остался опознаваемым: есть либо метка, либо пир"
else
    bad "клиент остался без пира И без метки" \
        "доктор назовёт его потерянным и посоветует завести заново — ключ и адрес будут уничтожены"
fi

printf '\n'
[ "$fail" = 0 ] && echo "═══ ВСЁ ЗЕЛЁНОЕ ═══" || echo "═══ ЕСТЬ ПАДЕНИЯ ═══"
exit $fail
