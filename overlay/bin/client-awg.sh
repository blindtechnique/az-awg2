#!/usr/bin/env bash
# client-awg.sh — генерация клиента AmneziaWG для AntiZapret-AWG.
# Делает: ключи (awg) → выбор свободного IP → добавление peer в серверный
# интерфейс (awg set + запись в .conf) → рендер клиентского .conf с ЕДИНЫМ
# профилем обфускации → QR (сырой .conf) + vpn:// URI + QR URI.
#
# Использование:
#   client-awg.sh add   <name> [antizapret|vpn] [--ttl 2h] [--on-expiry freeze]
#                                                  # создать (TTL: 30m/2h/7d)
#   client-awg.sh del   <name> [antizapret|vpn]    # удалить клиента насовсем
#   client-awg.sh list  [antizapret|vpn]           # список
#   client-awg.sh freeze   <name> [antizapret|vpn] # отобрать доступ, конфиг сохранить
#   client-awg.sh unfreeze <name> [antizapret|vpn] # вернуть доступ тем же конфигом
#   client-awg.sh frozen [antizapret|vpn]          # список замороженных
#   client-awg.sh freeze-sync [antizapret|vpn]     # привести сервер к меткам заморозки
#   client-awg.sh regen-all                        # пересоздать конфиги всех
#                                                    (после смены обфускации)
#   client-awg.sh expire-check                     # истёкшие сроки (по таймеру)
#
# Заморозка отбирает доступ, НЕ трогая ни одного клиентского файла: снимается
# только [Peer] на сервере. Поэтому разморозка возвращает доступ тем же самым
# конфигом — человеку не нужно ничего переимпортировать. Адрес замороженного
# клиента остаётся занятым: его держит метка в ${CLIENT_DIR}/<svc>/.frozen/,
# и её читает next_ip. Без этого следующий выданный клиент забрал бы адрес
# замороженного, а разморозка посадила бы двух пиров на один /32.
# Профиль обфускации берётся из /etc/amnezia/amneziawg/obfuscation.env
# (единый источник, тот же, что применён к серверу — иначе туннель не встанет).
set -euo pipefail

AWG_DIR="/etc/amnezia/amneziawg"
STATE_ENV="${AWG_DIR}/obfuscation.env"
CLIENT_DIR="/opt/antizapret-awg/clients"
SELF_DIR="$(dirname "$(readlink -f "$0")")"
EXPORT="${SELF_DIR}/awg-export.py"
[ -f "$EXPORT" ] || EXPORT="${SELF_DIR}/../bin/awg-export.py"

log() { printf '\033[1;36m[client-awg]\033[0m %s\n' "$*"; }
err() { printf '\033[1;31m[client-awg]\033[0m %s\n' "$*" >&2; }
die() { err "$*"; exit 1; }

# ── имя клиента ──────────────────────────────────────────────────────────────
# Имя приезжает в четыре места: путь клиентского файла, путь метки заморозки,
# комментарий `# имя` в СЕРВЕРНОМ конфиге и поле в expiry.tsv. Каждое из них
# ломается своим символом, и ни одно не ломается заметно:
#   перевод строки  → в серверном конфиге рождается [Peer], которого никто не
#                     заводил, и он переживает и заморозку, и удаление;
#   `/` и `..`      → путь метки уезжает куда угодно, а `del` от root удаляет
#                     по нему любой файл на сервере;
#   табуляция       → разъезжаются колонки expiry.tsv, срок читается как мусор;
#   ведущий `-`     → имя подставляется как ключ команды.
# Сегодня имя набирает владелец, поэтому вреда нет. Но заморозка добавляет
# ПЯТЫЙ путь из имени в файловую систему, а по плану биллинга имя придёт
# снаружи — значит проверять надо здесь, до всех пяти, а не в каждом по разу.
#
# Проверок две, и разница между ними намеренная. Новое имя обязано быть
# скучным. Ссылка на СУЩЕСТВУЮЩЕГО клиента запрещает только опасное: иначе
# владелец, у которого с прежних версий живёт клиент «Вася Пупкин», не смог бы
# его ни удалить, ни заморозить — правило безопасности отняло бы у него
# управление вместо того, чтобы дать.
name_ok_new() {  # name_ok_new <имя> — годится ли для СОЗДАНИЯ
    case "$1" in
        ""|.|..) return 1 ;;
        -*|.*)   return 1 ;;
        *[!A-Za-z0-9._-]*) return 1 ;;
    esac
    [ "${#1}" -le 64 ]
}
name_ok_ref() {  # name_ok_ref <имя> — годится ли как ССЫЛКА на существующего
    case "$1" in
        ""|.|..) return 1 ;;
        -*)      return 1 ;;
        # Разделителя пути достаточно: `..` целиком отсечено выше, а любой
        # выход из каталога без '/' невозможен.
        */*)     return 1 ;;
    esac
    # Управляющие символы целиком, включая перевод строки и табуляцию. Через
    # case их не выразить: диапазон [[:cntrl:]] в bash-шаблоне не работает.
    case "$1" in *[[:cntrl:]]*) return 1 ;; esac
    [ "${#1}" -le 64 ]
}
need_name_new() {  # need_name_new <имя>
    name_ok_new "$1" || die "Недопустимое имя '$1': латиница, цифры, точка, дефис и подчёркивание, до 64 символов, не с дефиса и не с точки"
}
need_name_ref() {  # need_name_ref <имя>
    name_ok_ref "$1" || die "Недопустимое имя '$1': без '/', без '..', без управляющих символов, не с дефиса"
}

# ── замок на состояние слоя ────────────────────────────────────────────────
# Под ним: серверные конфиги, каталог клиентов, expiry.tsv, stats.db. Берётся
# внутри самих скриптов, а не в юнитах, — тогда под него попадают сразу все
# входы: бот, меню, ssh и оба таймера (awg-stats раз в минуту, awg-expire раз
# в пять). Образец — flock в bot/awg_bot.py, но там обёртка `flock файл cmd`,
# а здесь нужен ДЕСКРИПТОР: замок обязан быть отпущен до перезапуска сервисов.
#
# Файл отдельный от /run/antizapret-client.lock: тот принадлежит ванильному
# client.sh и защищает /etc/wireguard — другой объект и другое время удержания.
#
# /run, а не /tmp: у бота в юните PrivateTmp=true, его /tmp отдельный, и замок
# в /tmp не сериализовал бы ничего, при этом выглядя рабочим. И не в $DEST —
# этот каталог переписывает само восстановление, а смена inode у файла замка
# означала бы две стороны, держащие РАЗНЫЕ замки, без единого признака беды.
AWG_LOCK="${AWG_LOCK:-/run/antizapret-awg.lock}"

# Возвращает 0 (открыт), 2 (нет flock), 3 (не открыть файл) — разные беды,
# и путать их нельзя: «нет flock» там, где flock есть, отправляет искать не то.
_lock_open() {
    command -v flock >/dev/null 2>&1 || return 2
    # Фигурные скобки обязательны. `exec 9>файл` с неудачной перенаправкой
    # завершает неинтерактивную оболочку ЦЕЛИКОМ — `|| return` до неё не
    # доходит; а `2>/dev/null`, приписанное к самому exec, применяется уже
    # после открытия и сообщения не прячет. Без скобок восстановление на
    # машине с недоступным на запись /run обрывалось посреди работы.
    { exec 9>"$AWG_LOCK"; } 2>/dev/null || return 3
}
_lock_excuse() {  # _lock_excuse <код _lock_open> <что защищаем>
    case "$1" in
        2) err "нет flock (пакет util-linux): $2 идёт без защиты от таймеров" ;;
        *) err "не открыть замок $AWG_LOCK: $2 идёт без защиты от таймеров" ;;
    esac
}
# Для ручных операций: ждём. Отдельный код 1 именно на «не дождались» — у
# `flock -w` на команде код 1 неотличим от отказа самой команды.
lock_wait() {  # lock_wait <секунд> <что защищаем>
    local o=0
    _lock_open || o=$?
    [ "$o" = 0 ] || { _lock_excuse "$o" "$2"; return 0; }
    flock -w "$1" 9 && return 0
    err "$2: за $1 с не удалось взять $AWG_LOCK — идёт другая операция"
    return 1
}
# Для таймеров: не ждём ни секунды. У oneshot-юнитов TimeoutStartSec по
# умолчанию 90 с, и ожидание кончилось бы SIGTERM посреди правки файлов.
lock_try() {  # lock_try <что защищаем>
    local o=0
    _lock_open || o=$?
    [ "$o" = 0 ] || { _lock_excuse "$o" "$1"; return 0; }
    flock -n 9
}
# Скобки и здесь обязательны, но по другой причине, чем в _lock_open:
# `exec` БЕЗ команды применяет перенаправления к самой оболочке НАВСЕГДА,
# так что `exec 9>&- 2>/dev/null` тихо уводил в /dev/null весь дальнейший
# stderr скрипта — вместе с сообщениями о неподнявшихся сервисах.
lock_drop() { { exec 9>&-; } 2>/dev/null || true; }


# ── определить сервис/интерфейс/подсеть/порт ─────────────────────────────────
# параметры сервисов пишет integration в services.env (зависят от режима replace/keep)
SERVICES="${AWG_DIR}/services.env"
resolve_service() {
    local svc="${1:-antizapret}"
    # Имя сервиса нужно не только здесь: по нему next_ip находит каталог меток
    # заморозки. Раньше оно нигде не сохранялось, и каждый вызывающий носил
    # его отдельной переменной — разойтись им было где.
    SVC="$svc"
    [ -f "$SERVICES" ] && . "$SERVICES"
    # LAYER=2 — kernel-модуль (обычные сервисы), LAYER=3 — userspace-датапас.
    # От него зависят и профиль обфускации, и MTU, и способ перезагрузки peers.
    LAYER=2
    case "$svc" in
        antizapret)
            IFACE="${AZ_IFACE:-antizapret}"; SUBNET="${AZ_SUBNET:-10.29.8}"
            PORT="${AZ_PORT:-51443}"; DNS_SRV="${AZ_DNS:-10.29.8.1}"; SPLIT="${AZ_SPLIT:-1}" ;;
        vpn)
            IFACE="${VPN_IFACE:-vpn}"; SUBNET="${VPN_SUBNET:-10.28.8}"
            PORT="${VPN_PORT:-51080}"; DNS_SRV="${VPN_DNS:-10.29.8.1}"; SPLIT="${VPN_SPLIT:-0}" ;;
        antizapret3)
            [ "${LAYER3:-0}" = 1 ] || die "Слой 3.0 не установлен (install.sh --awg both)"
            IFACE="${AZ3_IFACE:-antizapret-awg3}"; SUBNET="${AZ3_SUBNET:-10.29.10}"
            PORT="${AZ3_PORT:-0}"; DNS_SRV="${AZ3_DNS:-10.29.8.1}"; SPLIT="${AZ3_SPLIT:-1}"
            LAYER=3; MTU="${MTU3:-1380}" ;;
        vpn3)
            [ "${LAYER3:-0}" = 1 ] || die "Слой 3.0 не установлен (install.sh --awg both)"
            IFACE="${VPN3_IFACE:-vpn-awg3}"; SUBNET="${VPN3_SUBNET:-10.28.10}"
            PORT="${VPN3_PORT:-0}"; DNS_SRV="${VPN3_DNS:-10.29.8.1}"; SPLIT="${VPN3_SPLIT:-0}"
            LAYER=3; MTU="${MTU3:-1380}" ;;
        *) die "Неизвестный сервис: $svc (antizapret|vpn|antizapret3|vpn3)" ;;
    esac
    SERVER_CONF="${AWG_DIR}/${IFACE}.conf"
    [ -f "$SERVER_CONF" ] || die "Нет серверного конфига $SERVER_CONF"
}

# ── единый профиль обфускации (как AWG_OBFUSCATION для рендера клиента) ───────
load_obfuscation() {
    # у слоя 3.0 свой профиль и свои параметры, которых нет в 2.0
    local keys="Jc Jmin Jmax S1 S2 S3 S4 H1 H2 H3 H4 I1 I2 I3 I4 I5"
    # STATE_ENV задаём явно в обеих ветках: regen-all перебирает сервисы обоих
    # слоёв в одном процессе, и «залипшее» значение указало бы на чужой профиль.
    STATE_ENV="${AWG_DIR}/obfuscation.env"
    if [ "${LAYER:-2}" = 3 ]; then
        STATE_ENV="${AWG_DIR}/obfuscation3.env"
        keys="$keys HeaderProtectionKey ContentPaddingAddition RekeyAfterTime"
        keys="$keys RekeyTimeout RejectAfterTime KeepaliveTimeout MaxHandshakeAttempts"
    fi
    [ -f "$STATE_ENV" ] || die "Нет $STATE_ENV — сначала запусти awg-obfuscation.sh"
    # shellcheck disable=SC1090
    . "$STATE_ENV"
    AWG_OBFUSCATION=""
    for k in $keys; do
        v="AWG_${k}"; val="${!v:-}"
        [ -n "$val" ] && AWG_OBFUSCATION+="${k} = ${val}"$'\n'
    done
    AWG_OBFUSCATION="${AWG_OBFUSCATION%$'\n'}"
}

server_pubkey() {
    # cut -d= -f2- сохраняет хвостовой '=' base64-ключа (awk -F' *= *' его обрезал!)
    # Читаем отдельно, а не одной трубой в awg pubkey: под pipefail grep без
    # совпадения отдаёт 1, и вся команда умирала молча — без единой строки о
    # том, что в серверном конфиге нет ключа. Пустой ключ здесь означает
    # ненастроенный сервер, и сказать это надо вслух.
    local priv
    priv="$(grep '^PrivateKey' "$SERVER_CONF" | head -1 | cut -d= -f2- | tr -d ' \t' || true)"
    [ -n "$priv" ] || die "в $SERVER_CONF нет PrivateKey — сервер не настроен"
    printf '%s' "$priv" | awg pubkey
}

# реальный внешний хост: домен из настроек AntiZapret или публичный IP сервера
server_host() {
    local h=""
    [ -f /root/antizapret/setup ] && h="$(. /root/antizapret/setup 2>/dev/null; echo "${WIREGUARD_HOST:-}")"
    # `|| true` внутри подстановки: правый операнд || — последняя команда
    # списка, поэтому set -e срабатывает на ней в полную силу, и отказ ip или
    # грепа без совпадения обрывал скрипт, не доходя до запасного варианта
    # через api.ipify.org ниже.
    if [ -z "$h" ]; then
        h="$(ip route get 1.2.3.4 2>/dev/null | grep -oP 'src \K\S+' || true)"
        # Фильтруем только УГАДАННОЕ. Объявленный WIREGUARD_HOST не оспариваем
        # никогда: 192.168.1.10 у домашнего сервера в той же локалке законен.
        # А вот приватный src за NAT, который скрипт угадал сам, уезжает прямо
        # в Endpoint клиента и делает конфиг мёртвым, называясь созданным.
        case "$h" in 10.*|192.168.*|172.1[6-9].*|172.2[0-9].*|172.3[01].*|100.6[4-9].*|100.[7-9][0-9].*|100.1[01][0-9].*|100.12[0-7].*|127.*|169.254.*|0.0.0.0|"") h="" ;; esac
    fi
    [ -n "$h" ] || h="$(curl -s https://api.ipify.org)"
    echo "$h"
}

# ── метки заморозки ──────────────────────────────────────────────────────────
# Замороженный клиент — это клиент, у которого НЕТ [Peer] на сервере, но есть
# всё остальное: файлы, ключ, адрес. Отличить его от клиента, у которого пир
# потерян бедой, по наблюдаемым признакам нельзя — состояния совпадают
# побайтно. Поэтому заморозка обязана оставлять собственного свидетеля.
#
# Метка лежит ВНУТРИ каталога клиентов (${CLIENT_DIR}/<svc>/.frozen/<имя>), и
# место выбрано по измерению: awg-backup.sh кладёт клиентов в архив как
# `cp -r "$DEST/clients"`, поэтому вложенный скрытый каталог попадает в архив и
# возвращается из него без единой правки бэкапа. Отдельный файл рядом с
# expiry.tsv пришлось бы вносить в стейджинг руками, и любой архив, снятый до
# этой правки, восстанавливал бы заморозку молча наполовину.
#
# Метка НЕ пустая. Она несёт адрес и публичный ключ, и вот почему:
#   адрес — потому что для замороженного клиента серверный конфиг перестаёт
#           быть источником истины (пира там нет), и бронь держать больше
#           нечему. Читать адрес из клиентского .conf нельзя: тогда бронь
#           получал бы ЛЮБОЙ уцелевший файл, включая оставшийся от неудачного
#           удаления, и адреса утекали бы навсегда;
#   ключ  — потому что настоящий отзыв доступа проверяется по ЯДРУ, а не по
#           файлу. Проверка, которая выводит ключ из того же файла, из которого
#           его взяла заморозка, подтверждает сама себя.
# state — потому что оборванная заморозка и оборванная разморозка выглядят
#           одинаково, а чинить их надо в противоположные стороны.
# Границы функции — с `}` на отдельной строке: стенды вырезают функции из
# файла выражением /^имя()/,/^}$/, и однострочник склеил бы её со следующей.
frozen_dir() {  # frozen_dir <сервис>
    printf '%s/%s/.frozen' "$CLIENT_DIR" "${1:-antizapret}"
}

marker_get() {  # marker_get <файл> <ключ>
    [ -f "$1" ] || return 0
    sed -n "s/^$2=//p" "$1" 2>/dev/null | head -1
}

marker_write() {  # marker_write <файл> <имя> <сервис> <адрес> <ключ> <состояние>
    local f="$1" d; d="$(dirname "$f")"
    mkdir -p "$d"; chmod 700 "$d" 2>/dev/null || true
    # Через временный файл в том же каталоге: метка — единственный свидетель
    # заморозки, и обрыв на её перезаписи не должен оставить обрубок, по
    # которому нельзя понять ни адрес, ни направление операции.
    umask 077
    printf 'name=%s\nsvc=%s\naddress=%s\npubkey=%s\nstate=%s\nsince=%s\n' \
        "$2" "$3" "$4" "$5" "$6" "$(date +%s)" > "$f.tmp"
    mv -f "$f.tmp" "$f"
}

marker_drop() {  # marker_drop <файл>
    rm -f "$1"
    # Пустой .frozen делает СНЯТЫЙ слой «не до конца снятым»: check_plan
    # проверяет каталог клиентов через `ls -A`, а -A видит скрытое.
    rmdir "$(dirname "$1")" 2>/dev/null || true
}

frozen_names() {  # frozen_names <сервис> → имена, по одному в строке
    local d; d="$(frozen_dir "$1")"
    [ -d "$d" ] || return 0
    find "$d" -maxdepth 1 -type f -printf '%f\n' 2>/dev/null | sort || true
}

# ── выбор свободного IP в подсети ────────────────────────────────────────────
# Занятость считается по ДВУМ источникам, и второй появился вместе с
# заморозкой. Пока пир есть в серверном конфиге, адрес держит он. У
# замороженного клиента пира нет — адрес держит метка, и только она: ни
# клиентский .conf, ни каталог файлов бронью не считаются, иначе мёртвый файл
# от неудавшегося удаления съедал бы адрес навсегда, а восстановление из архива
# перестало бы выдавать адреса, законно освободившиеся после снимка.
next_ip() {
    local used; used="$(grep -oE "AllowedIPs = ${SUBNET//./\\.}\.[0-9]+" "$SERVER_CONF" \
        | grep -oE '[0-9]+$' || true)"
    local d n a
    d="$(frozen_dir "${SVC:-antizapret}")"
    # Через while, а не `for n in $(...)`: имя клиента с прежних версий может
    # содержать пробел, и разбиение на слова разорвало бы его на два несущест-
    # вующих имени — бронь исчезла бы молча, ровно у того клиента, у которого
    # её труднее всего заметить.
    while IFS= read -r n; do
        [ -n "$n" ] || continue
        a="$(marker_get "$d/$n" address)"
        # Только свои: после смены подсети сервиса старые метки несут чужой
        # префикс, и их октеты в этой подсети не значат ничего.
        case "$a" in
            "${SUBNET}."*) used="$used"$'\n'"${a##*.}" ;;
        esac
    done < <(frozen_names "${SVC:-antizapret}")
    # Ведущие нули срезаем у обоих источников. `AllowedIPs = 10.29.8.03` —
    # законная запись для ядра и для awg-quick, но в списке занятых она даёт
    # «03», а перебор ниже сравнивает с «3»: адрес считался бы свободным и
    # уехал бы второму клиенту. Сами мы так не пишем никогда, а вот правка
    # руками и чужой генератор — пишут.
    used="$(printf '%s\n' "$used" | sed 's/^0\{1,\}\([0-9]\)/\1/')"
    local i
    for i in $(seq 2 254); do
        # Без трубы: `echo | grep -q` под pipefail отдаёт 141 при совпадении в
        # начале списка, и занятый адрес выдавался бы как свободный — двум
        # клиентам достался бы один IP.
        case $'\n'"$used"$'\n' in
            *$'\n'"$i"$'\n'*) ;;              # занят — берём следующий
            *) echo "${SUBNET}.${i}"; return 0 ;;
        esac
    done
    die "Свободные IP в ${SUBNET}.0/24 закончились"
}

EXPIRY_FILE="/opt/antizapret-awg/expiry.tsv"

# ── парсинг длительности TTL (30m/2h/7d) → секунды ───────────────────────────
ttl_seconds() {
    local t="$1" n unit
    n="${t%[smhd]}"; unit="${t##*[0-9]}"
    case "$unit" in
        s) echo "$n" ;; m) echo $((n*60)) ;; h) echo $((n*3600)) ;;
        d) echo $((n*86400)) ;; *) echo "" ;;
    esac
}

# ── пир на сервере: постановка, снятие, сверка с ядром ───────────────────────
# Выделено из add_client/del_client, чтобы разморозка ставила пира ТЕМ ЖЕ
# кодом, каким его ставила выдача. Иначе два места разойдутся полями: у пира их
# три (ключ, preshared-key, адрес) плюс строка `# имя`, по которой статистика и
# бот узнают, кому он принадлежит, и потерять любое из них можно молча.
peer_kernel_add() {  # peer_kernel_add <имя> <pubkey> <psk> <адрес>
    awg set "$IFACE" peer "$2" preshared-key <(printf '%s' "$3") \
        allowed-ips "${4}/32" 2>/dev/null || \
        log "awg set пропущен (интерфейс не поднят?) — peer записан в конфиг"
}
peer_conf_add() {  # peer_conf_add <имя> <pubkey> <psk> <адрес>
    cat >> "$SERVER_CONF" <<EOF

[Peer]
# ${1}
PublicKey = ${2}
PresharedKey = ${3}
AllowedIPs = ${4}/32
EOF
}
peer_add() {  # peer_add <имя> <pubkey> <psk> <адрес>
    peer_kernel_add "$@"
    peer_conf_add "$@"
}

conf_drop_peer() {  # conf_drop_peer <конфиг> <pubkey> → печатает число снятых блоков
    python3 - "$1" "$2" <<'PY'
import os, re, sys, tempfile
path, pub = sys.argv[1], sys.argv[2]
# Пустой ключ сюда попасть уже не может, но цена ошибки — вычищенные из
# серверного конфига ВСЕ пиры: подстрока "PublicKey = " есть в каждом блоке.
if not pub:
    sys.exit("пустой PublicKey — фильтр совпал бы со всеми пирами")
txt = open(path, encoding="utf-8").read()
blocks = re.split(r'(?=\[Peer\])', txt)
keep = [b for b in blocks if "PublicKey = %s" % pub not in b]
# Через временный файл в том же каталоге и os.replace, а не open(path, "w").
# Прежняя правка усекала серверный конфиг ДО того, как в него что-то записано:
# смерть в этом окне (OOM, перезагрузка, kill) оставляла файл нулевым — вместе
# с PrivateKey сервера и со всеми остальными пирами. Восстановить его после
# этого нечем: ключ сервера существует только здесь.
d = os.path.dirname(path) or "."
fd, tmp = tempfile.mkstemp(dir=d, prefix=".awgconf.")
try:
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write("".join(keep))
        fh.flush()
        os.fsync(fh.fileno())
    os.chmod(tmp, os.stat(path).st_mode & 0o7777)
    os.replace(tmp, path)
except BaseException:
    try:
        os.unlink(tmp)
    except OSError:
        pass
    raise
print(len(blocks) - len(keep))
PY
}

peer_remove() {  # peer_remove <pubkey> → печатает число снятых блоков, 1 при отказе
    local pub="$1" n
    [ -n "$pub" ] || { err "peer_remove без ключа — серверный конфиг не трогаю"; return 1; }
    awg set "$IFACE" peer "$pub" remove 2>/dev/null || true
    n="$(conf_drop_peer "$SERVER_CONF" "$pub")" || return 1
    printf '%s' "$n"
}

# Спросить ЯДРО, а не файл. Заморозка, проверяющая себя по тому же конфигу,
# который сама и правила, подтверждает саму себя: пир может остаться жить в
# интерфейсе и раздавать доступ, пока его не перезапустят.
peer_live() {  # peer_live <pubkey> → 0 пир в ядре есть, 1 нет, 2 спросить не у кого
    command -v awg >/dev/null 2>&1 || return 2
    ip link show "$IFACE" >/dev/null 2>&1 || return 2
    local p; p="$(awg show "$IFACE" peers 2>/dev/null || true)"
    case $'\n'"$p"$'\n' in
        *$'\n'"$1"$'\n'*) return 0 ;;
        *) return 1 ;;
    esac
}

# ── добавить клиента ─────────────────────────────────────────────────────────
add_client() {
    local name="$1" svc="${2:-antizapret}" ttl="${3:-}" on_expiry="${4:-}"
    need_name_new "$name"
    resolve_service "$svc"; load_obfuscation
    # Всё, что создаётся дальше, — секрет: в .conf лежит приватный ключ клиента
    # и preshared-key, и то же самое целиком повторяется в QR-.png и в
    # vpn://-ссылке рядом. Без umask они получались 0644 в каталоге 0755, то
    # есть читались любым локальным пользователем. Ключи клиентов существуют
    # ТОЛЬКО здесь, поэтому утечка окончательна — закрыть её задним числом
    # нельзя, можно лишь перевыпустить всех. umask стоит ДО mkdir: иначе сам
    # каталог остаётся проходным.
    umask 077
    local outdir="${CLIENT_DIR}/${svc}"; mkdir -p "$outdir"
    chmod 700 "$outdir" 2>/dev/null || true   # каталог мог остаться с прежних версий
    local conf="${outdir}/${svc}-${name}-am.conf"
    [ -f "$conf" ] && die "Клиент '$name' ($svc) уже существует"

    local cpriv cpub cpsk cip host
    cpriv="$(awg genkey)"; cpub="$(printf '%s' "$cpriv" | awg pubkey)"
    cpsk="$(awg genpsk)"; cip="$(next_ip)"
    host="$(server_host)"

    local allowed dns
    if [ "$SPLIT" = 1 ]; then
        # split-routing: DNS = внутренний knot AntiZapret (из services.env);
        # AllowedIPs = своя подсеть + сам knot/32 (для keep-режима) + forward-подсети
        # AntiZapret (/etc/wireguard/ips) — ОСНОВА обхода блокировок
        dns="${DNS_SRV:-${SUBNET}.1}"
        # `|| true`: без файла ips подстановка вернула бы 1, и под set -e скрипт
        # умер бы молча, без единой строки в выводе — искать такое потом больно
        allowed="${SUBNET}.0/24, ${dns}/32$(cat /etc/wireguard/ips 2>/dev/null || true)"
    else
        # полный туннель: внутренний DNS сервера (стабильный, не зависит от смены
        # публичного IP); ::/0 добавлен чтобы IPv6 не утекал мимо туннеля
        dns="${DNS_SRV:-10.29.8.1}"; allowed="0.0.0.0/0, ::/0"
    fi

    # Ключ сервера берём ДО рендера, обычным присваиванием: die внутри $( ) в
    # heredoc убивает только подоболочку — cat дописал бы «PublicKey = »
    # пустым, и клиент получил бы заведомо нерабочий профиль со словом
    # «создан». Здесь отказ виден вызывающему.
    # `|| die` на самом присваивании: без него отказ `awg pubkey` (в отличие от
    # отсутствия ключа, которое ловит сама server_pubkey) убивал бы add_client
    # молча, и проверка на пустоту ниже стала бы недостижимой. Измерено:
    # plain-присваивание с упавшей подстановкой под set -e роняет скрипт.
    local spub
    spub="$(server_pubkey)" || die "не удалось получить публичный ключ сервера — клиент не создан"
    [ -n "$spub" ] || die "публичный ключ сервера пуст — клиент не создан"
    # рендер клиентского .conf
    cat > "$conf" <<EOF
[Interface]
PrivateKey = ${cpriv}
Address = ${cip}/32
DNS = ${dns}
MTU = ${MTU:-1320}
${AWG_OBFUSCATION}

[Peer]
PublicKey = ${spub}
PresharedKey = ${cpsk}
Endpoint = ${host}:${PORT}
AllowedIPs = ${allowed}
PersistentKeepalive = 15
EOF
    chmod 600 "$conf"

    # peer на сервере: в рантайме (awg set) + персистентно (в .conf)
    peer_add "$name" "$cpub" "$cpsk" "$cip"

    # QR (сырой conf) + vpn:// URI + QR URI
    # `|| log` обязателен: экспортёр возвращает 3, когда в системе нет ни segno,
    # ни qrcode. Клиент при этом создан полностью (.conf и vpn:// на месте), но
    # под `set -euo pipefail` ненулевой код убил бы add_client ровно здесь —
    # уже после того, как peer прописан и в рантайме, и в серверном конфиге.
    python3 "$EXPORT" "$conf" --name "${svc}-${name}" --outdir "$outdir" --all >/dev/null \
        || log "экспортёр: QR не собран (см. предупреждение выше) — .conf и vpn:// на месте"

    # временный клиент: записать срок удаления
    local expiry_note=""
    if [ -n "$ttl" ]; then
        local secs; secs="$(ttl_seconds "$ttl")"
        if [ -n "$secs" ]; then
            local when=$(( $(date +%s) + secs ))
            mkdir -p "$(dirname "$EXPIRY_FILE")"
            # Четвёртая колонка появляется, только если её просили. Иначе файл
            # остаётся трёхколоночным, каким был, — и слой прежней версии,
            # если владелец откатится, продолжит его понимать.
            if [ "$on_expiry" = freeze ]; then
                printf '%s\t%s\t%s\t%s\n' "$name" "$svc" "$when" freeze >> "$EXPIRY_FILE"
            else
                printf '%s\t%s\t%s\n' "$name" "$svc" "$when" >> "$EXPIRY_FILE"
            fi
            expiry_note=" · ⏳ до $(date -d "@$when" '+%Y-%m-%d %H:%M')"
            if [ "$on_expiry" = freeze ]; then
                expiry_note="$expiry_note (заморозка, не удаление)"
            fi
        else
            log "TTL '$ttl' не распознан (примеры: 30m, 2h, 7d) — клиент создан бессрочным"
        fi
    fi

    log "Клиент '$name' ($svc)${expiry_note} создан:"
    log "  conf : $conf"
    if [ -f "${outdir}/${svc}-${name}.png" ]; then
        log "  QR   : ${outdir}/${svc}-${name}.png        (AmneziaWG native / WireGuard)"
    else
        log "  QR   : (не создан — см. предупреждение экспортёра выше)"
    fi
    if [ -f "${outdir}/${svc}-${name}.vpn" ]; then
        log "  URI  : ${outdir}/${svc}-${name}.vpn        (Amnezia VPN app)"
    fi
    if [ -f "${outdir}/${svc}-${name}-vpn.png" ]; then
        log "  QR-URI: ${outdir}/${svc}-${name}-vpn.png"
    fi
    echo "$conf"
}

# ── удалить клиента ──────────────────────────────────────────────────────────
del_client() {
    local name="$1" svc="${2:-antizapret}"
    need_name_ref "$name"
    resolve_service "$svc"
    local outdir="${CLIENT_DIR}/${svc}" conf="${CLIENT_DIR}/${svc}/${svc}-${name}-am.conf"
    [ -f "$conf" ] || die "Клиент '$name' ($svc) не найден"
    # Раньше ключ читался одной трубой прямо в `awg pubkey`. Под pipefail
    # конфиг без PrivateKey ронял всю команду молча: grep отдавал 1, и до
    # сообщения дело не доходило. Читаем отдельно и говорим, что не так.
    local cpriv cpub
    cpriv="$(grep '^PrivateKey' "$conf" | head -1 | cut -d= -f2- | tr -d ' \t' || true)"
    [ -n "$cpriv" ] || die "в конфиге '$conf' нет PrivateKey — по ключу удалять нечего"
    # Проверять здесь обязательно, и вот почему. expire_check зовёт del_client
    # левым операндом ||, а в таком вызове errexit подавлен на ВСЁ тело
    # функции: отказ `awg pubkey` не остановил бы удаление, а оставил бы cpub
    # пустым. Фильтр ниже ищет вхождение подстроки, и пустая входит в любой
    # блок — серверный конфиг вычищался бы целиком, молча, из-под таймера.
    cpub="$(printf '%s' "$cpriv" | awg pubkey)" \
        || die "не удалось вывести публичный ключ клиента из '$conf'"
    [ -n "$cpub" ] || die "пустой публичный ключ клиента ('$conf') — серверный конфиг не трогаю"
    # снять пира: из рантайма и из серверного конфига по PublicKey
    peer_remove "$cpub" >/dev/null \
        || die "серверный конфиг не изменён — клиент '$name' НЕ удалён"
    rm -f "$conf" "${outdir}/${svc}-${name}"*.png "${outdir}/${svc}-${name}.vpn"
    # Метка заморозки переживать удаление не имеет права: она держит адрес, и
    # осиротевшая метка забронировала бы его навсегда, а восстанавливать по ней
    # было бы уже нечего — клиентских файлов больше нет.
    marker_drop "$(frozen_dir "$svc")/${name}"
    log "Клиент '$name' ($svc) удалён"
}

# ── заморозка: отобрать доступ, не тронув ни одного клиентского файла ────────
# Поля пира читаются из клиентского .conf — он при заморозке остаётся по
# построению, и в нём лежит всё, что нужно вернуть: приватный ключ (из него
# публичный), preshared-key и адрес. Хранить их отдельно не надо, а вот
# ПРОВЕРЯТЬ перед записью в серверный конфиг — обязательно: обрубленный или
# правленный руками клиентский файл иначе положит в конфиг [Peer] без ключа, и
# на ближайшем перезапуске не поднимется весь интерфейс — со всеми остальными
# клиентами заодно.
key_ok() {  # key_ok <ключ base64 wireguard>
    case "$1" in *[!A-Za-z0-9+/=]*) return 1 ;; esac
    [ "${#1}" = 44 ]
}

# Разбор клиентского файла — один на обе команды: разойтись им нельзя.
# Печатает три поля через табуляцию: pubkey, psk, адрес.
client_fields() {  # client_fields <клиентский conf>
    local conf="$1" cpriv cpub cpsk addr
    cpriv="$(sed -n 's/^PrivateKey *= *//p' "$conf" 2>/dev/null | head -1 | tr -d ' \t' || true)"
    [ -n "$cpriv" ] || { err "в '$conf' нет PrivateKey"; return 1; }
    cpub="$(printf '%s' "$cpriv" | awg pubkey)" \
        || { err "не удалось вывести публичный ключ из '$conf'"; return 1; }
    key_ok "$cpub" || { err "публичный ключ из '$conf' не похож на ключ WireGuard"; return 1; }
    cpsk="$(sed -n 's/^PresharedKey *= *//p' "$conf" 2>/dev/null | head -1 | tr -d ' \t' || true)"
    key_ok "$cpsk" || { err "в '$conf' нет годного PresharedKey — без него handshake не сойдётся"; return 1; }
    addr="$(sed -n 's/^Address *= *//p' "$conf" 2>/dev/null | head -1 || true)"
    addr="${addr%%,*}"; addr="${addr%%/*}"; addr="$(printf '%s' "$addr" | tr -d ' \t')"
    case "$addr" in
        "${SUBNET}."*) ;;
        *) err "адрес '$addr' из '$conf' не из подсети сервиса ${SUBNET}.0/24"; return 1 ;;
    esac
    printf '%s\t%s\t%s' "$cpub" "$cpsk" "$addr"
}

freeze_client() {  # freeze_client <имя> [сервис]
    local name="$1" svc="${2:-antizapret}"
    need_name_ref "$name"
    resolve_service "$svc"
    local conf="${CLIENT_DIR}/${svc}/${svc}-${name}-am.conf"
    [ -f "$conf" ] || die "Клиент '$name' ($svc) не найден"
    local mark; mark="$(frozen_dir "$svc")/${name}"

    local f cpub cpsk addr
    f="$(client_fields "$conf")" || die "клиент '$name' ($svc) не заморожен: разобрать его конфиг не удалось"
    IFS=$'\t' read -r cpub cpsk addr <<< "$f"
    : "$cpsk"   # заморозке не нужен, но разбор общий с разморозкой

    local was; was="$(marker_get "$mark" state)"
    # Метка пишется ПЕРВОЙ и это важно. Обрыв после неё оставляет «метка есть,
    # пир жив» — состояние, которое доктор видит и которое лечится повтором
    # freeze. При обратном порядке обрыв оставил бы клиента без пира и без
    # метки, то есть неотличимым от клиента с потерянным пиром, — а на это
    # состояние доктор советует «заведи клиентов заново», то есть уничтожить
    # ровно то, ради сохранения чего заморозка и делается.
    # Отказ записи метки обязан остановить всё ЗДЕСЬ, до снятия пира. Иначе
    # доступ окажется отобран, а свидетеля этого не будет — и такой клиент
    # неотличим от клиента с потерянным пиром, которому доктор советует
    # «заведи заново».
    marker_write "$mark" "$name" "$svc" "$addr" "$cpub" freezing \
        || die "не удалось записать метку $mark — доступ клиенту '$name' НЕ отозван"

    local n; n="$(peer_remove "$cpub")" \
        || die "серверный конфиг не изменён — доступ клиенту '$name' НЕ отозван"

    # Спрашиваем ЯДРО. Файл мы только что правили сами — его согласие ничего не
    # доказывает, а `awg set … remove` глушится и может не доехать до демона.
    local rc=0; peer_live "$cpub" || rc=$?
    case "$rc" in
        0) marker_write "$mark" "$name" "$svc" "$addr" "$cpub" freezing
           die "'$name' ($svc): пир остался в интерфейсе $IFACE — доступ НЕ отозван; повтори freeze или перезапусти сервис" ;;
        2) log "интерфейс $IFACE не поднят — в ядре отзывать нечего, в конфиге доступ снят" ;;
    esac

    marker_write "$mark" "$name" "$svc" "$addr" "$cpub" frozen
    if [ "$n" = 0 ] && [ "$was" = frozen ]; then
        log "Клиент '$name' ($svc) уже был заморожен — адрес $addr остаётся за ним"
    else
        log "Клиент '$name' ($svc) заморожен: доступ отозван, файлы и адрес $addr сохранены"
        log "  вернуть: awg-client unfreeze $name $svc"
    fi
}

unfreeze_client() {  # unfreeze_client <имя> [сервис]
    local name="$1" svc="${2:-antizapret}"
    need_name_ref "$name"
    resolve_service "$svc"
    local conf="${CLIENT_DIR}/${svc}/${svc}-${name}-am.conf"
    [ -f "$conf" ] || die "Клиент '$name' ($svc) не найден — размораживать нечего"
    local mark; mark="$(frozen_dir "$svc")/${name}"

    local f cpub cpsk addr
    f="$(client_fields "$conf")" || die "клиент '$name' ($svc) НЕ разморожен: разобрать его конфиг не удалось"
    IFS=$'\t' read -r cpub cpsk addr <<< "$f"

    # Чужой пир на том же адресе — беда, которую нельзя лечить молча: адрес
    # уехал бы двоим, и маршрут достался бы одному из них наугад.
    local owner
    owner="$(grep -B4 "^AllowedIPs = ${addr}/32\$" "$SERVER_CONF" 2>/dev/null \
        | sed -n 's/^PublicKey *= *//p' | head -1 || true)"
    if [ -n "$owner" ] && [ "$owner" != "$cpub" ]; then
        die "адрес $addr уже занят другим пиром — разморозка отменена (awg-doctor покажет обоих)"
    fi

    # Отдельным if, а не через &&: у AND-списка с `|| die` на конце отказ
    # самой проверки `[ -f ]` (метки нет — законный случай) уводил бы в die.
    if [ -f "$mark" ]; then
        marker_write "$mark" "$name" "$svc" "$addr" "$cpub" thawing \
            || die "не удалось пометить метку $mark как размораживаемую — пир не тронут"
    fi

    if grep -qF "PublicKey = $cpub" "$SERVER_CONF" 2>/dev/null; then
        # Пир в конфиге уже есть: второй такой же блок не добавит доступа, зато
        # сделает конфиг неремонтопригодным — снятие потом уберёт оба.
        peer_kernel_add "$name" "$cpub" "$cpsk" "$addr"
    else
        peer_add "$name" "$cpub" "$cpsk" "$addr"
    fi

    local rc=0; peer_live "$cpub" || rc=$?
    case "$rc" in
        1) err "'$name' ($svc): пир записан в конфиг, но в интерфейс $IFACE не загрузился"
           err "   доступ вернётся только после перезапуска сервиса — метка заморозки оставлена"
           return 1 ;;
        2) log "интерфейс $IFACE не поднят — доступ вернётся вместе с ним" ;;
    esac

    # Метка снимается ПОСЛЕДНЕЙ — по той же причине, по которой при заморозке
    # писалась первой: единственное промежуточное состояние обеих операций
    # должно быть одним и тем же, заметным и починяемым.
    marker_drop "$mark"
    log "Клиент '$name' ($svc) разморожен: доступ вернулся тем же конфигом, адрес $addr"
}

# ── привести сервер к меткам ────────────────────────────────────────────────
# У состояния должен быть исполнитель, иначе оно — бумажка. Восстановление из
# архива возвращает серверный конфиг целиком, вместе с пирами замороженных:
# доступ у неплательщиков появляется молча, а метки остаются лежать. Та же
# команда доводит до конца операцию, оборванную на полпути.
freeze_sync() {  # freeze_sync [сервис]
    local svc list n_ok=0 n_fix=0 n_bad=0
    if [ -n "${1:-}" ]; then
        list="$1"
    else
        list="antizapret vpn antizapret3 vpn3"
    fi
    # shellcheck disable=SC1090
    [ -f "$SERVICES" ] && . "$SERVICES"
    for svc in $list; do
        case "$svc" in
            *3) [ "${LAYER3:-0}" = 1 ] || continue ;;
            *)  [ "${LAYER2:-1}" = 1 ] || continue ;;
        esac
        [ -d "$(frozen_dir "$svc")" ] || continue
        # resolve_service завершается через die(), когда серверного конфига
        # нет, — а это законное состояние для выключенного сервиса. Спрашиваем
        # заранее, иначе один такой сервис оборвал бы сверку всем остальным.
        ( resolve_service "$svc" >/dev/null 2>&1 ) || {
            err "$svc: серверного конфига нет — метки заморозки не с чем сверять"
            n_bad=$((n_bad + 1)); continue
        }
        resolve_service "$svc"
        local name mark st pub live
        while IFS= read -r name; do
            [ -n "$name" ] || continue
            mark="$(frozen_dir "$svc")/${name}"
            st="$(marker_get "$mark" state)"
            pub="$(marker_get "$mark" pubkey)"
            if [ -z "$pub" ]; then
                err "$svc/$name: метка без ключа — что делать с этим клиентом, неизвестно"
                n_bad=$((n_bad + 1)); continue
            fi
            case "$st" in
                thawing)
                    # Разморозка оборвалась: доводим её до конца, а не отменяем.
                    # Человек уже заплатил, и правильный исход — доступ, а не
                    # откат к заморозке.
                    if ( unfreeze_client "$name" "$svc" >/dev/null ); then
                        log "$svc/$name: оборванная разморозка доведена до конца"
                        n_fix=$((n_fix + 1))
                    else
                        err "$svc/$name: оборванную разморозку довести не удалось"
                        n_bad=$((n_bad + 1))
                    fi ;;
                *)
                    live=0
                    grep -qF "PublicKey = $pub" "$SERVER_CONF" 2>/dev/null && live=1
                    peer_live "$pub" && live=1
                    if [ "$live" = 1 ]; then
                        if ( freeze_client "$name" "$svc" >/dev/null ); then
                            log "$svc/$name: доступ был возвращён мимо заморозки — отозван снова"
                            n_fix=$((n_fix + 1))
                        else
                            err "$svc/$name: доступ вернулся, а отозвать его не удалось"
                            n_bad=$((n_bad + 1))
                        fi
                    else
                        n_ok=$((n_ok + 1))
                    fi ;;
            esac
        done < <(frozen_names "$svc")
    done
    log "Заморозка: $n_ok в порядке, $n_fix приведено в соответствие, $n_bad не удалось"
    [ "$n_bad" = 0 ]
}

list_frozen() {  # list_frozen [сервис]
    local svc="${1:-antizapret}" name mark n=0
    log "Заморожены ($svc):"
    while IFS= read -r name; do
        [ -n "$name" ] || continue
        mark="$(frozen_dir "$svc")/${name}"
        n=$((n + 1))
        printf '  %s\t%s\t%s\n' "$name" \
            "$(marker_get "$mark" address)" "$(marker_get "$mark" state)"
    done < <(frozen_names "$svc")
    [ "$n" = 0 ] && echo "  (нет)"
    return 0
}

list_clients() {
    local svc="${1:-antizapret}"
    resolve_service "$svc"
    log "Клиенты ($svc):"
    ls -1 "${CLIENT_DIR}/${svc}"/*-am.conf 2>/dev/null \
        | sed "s#.*/${svc}-##;s/-am.conf//" | sed 's/^/  /' || echo "  (нет)"
}

# ── пересоздать конфиги всех клиентов (после смены обфускации) ────────────────
regen_all() {
    local svc conf name before after prof v3 n_left missed=0
    # сколько конфигов реально изменилось: см. итог в конце функции
    local same=0 changed=0 changed_list=""
    # shellcheck disable=SC1090
    [ -f "$SERVICES" ] && . "$SERVICES"
    # Слои независимы: у каждого свой профиль, поэтому load_obfuscation вызываем
    # ПОСЛЕ resolve_service — она и выбирает obfuscation.env либо obfuscation3.env.
    # Ненужные сервисы отсеиваем ДО вызова: resolve_service/load_obfuscation
    # завершаются через die(), то есть уронили бы весь regen-all, а не итерацию.
    for svc in antizapret vpn antizapret3 vpn3; do
        case "$svc" in
            *3) [ "${LAYER3:-0}" = 1 ] || continue
                prof="${AWG_DIR}/obfuscation3.env"; v3=" --v3" ;;
            *)  [ "${LAYER2:-1}" = 1 ] || continue
                prof="${AWG_DIR}/obfuscation.env"; v3="" ;;
        esac
        [ -d "${CLIENT_DIR}/${svc}" ] || continue
        # Пропуск слоя без профиля остаётся — иначе die() внутри
        # load_obfuscation уронил бы пересборку у всех остальных слоёв. Но
        # молчать о нём нельзя: слой включён, клиенты у него есть, а профиля
        # нет — значит сервер уже на новом профиле, а эти конфиги остались на
        # старом, и соединяться их владельцы перестанут. Итог внизу при этом
        # честно печатал «переимпорт не нужен».
        if [ ! -f "$prof" ]; then
            n_left="$(find "${CLIENT_DIR}/${svc}" -name '*-am.conf' 2>/dev/null | wc -l || true)"
            if [ "$n_left" = 0 ]; then continue; fi
            err "сервис $svc ПРОПУЩЕН: нет профиля $prof"
            err "   $n_left конфигов остались на прежнем профиле — эти клиенты не соединятся"
            err "   выпусти профиль (awg-obfuscation$v3 --regenerate --apply) и повтори regen-all"
            missed=$((missed + 1))
            continue
        fi
        resolve_service "$svc"
        load_obfuscation
        for conf in "${CLIENT_DIR}/${svc}"/*-am.conf; do
            [ -f "$conf" ] || continue
            name="$(basename "$conf" | sed "s/^${svc}-//;s/-am.conf//")"
            before="$(md5sum "$conf" | cut -d" " -f1)"
            # заменить только строки обфускации, ключи/IP/peer не трогаем
            python3 - "$conf" "$AWG_OBFUSCATION" <<'PY'
import sys, re
path, block = sys.argv[1], sys.argv[2]
txt = open(path, encoding="utf-8").read().splitlines()
obf = {"Jc","Jmin","Jmax","S1","S2","S3","S4","H1","H2","H3","H4","I1","I2","I3","I4","I5",
       # ключи 3.0: их тоже вычищаем, иначе после смены профиля в конфиге
       # останется старый header protection и клиент не сойдётся с сервером
       "HeaderProtectionKey","ContentPaddingAddition","RekeyAfterTime","RekeyTimeout",
       "RejectAfterTime","KeepaliveTimeout","MaxHandshakeAttempts"}
out, in_iface = [], False
for line in txt:
    key = line.split("=",1)[0].strip() if "=" in line else ""
    if line.strip().startswith("[Interface]"): in_iface=True; out.append(line); continue
    if line.strip().startswith("[Peer]"):
        if in_iface:
            # Хвостовые пустые строки [Interface] убираем ПЕРЕД вставкой:
            # иначе каждый прогон regen-all добавлял бы ещё одну, файл
            # менялся бы без единого содержательного изменения, и владелец
            # думал бы, что клиентам пора раздавать конфиги заново.
            while out and not out[-1].strip():
                out.pop()
            out.append("")
            out.extend(block.splitlines()); out.append("")
        in_iface=False; out.append(line); continue
    if in_iface and key in obf: continue
    if key in obf: continue   # вычистить obf и вне [Interface] (защита от порчи)
    out.append(line)
open(path,"w",encoding="utf-8").write("\n".join(out)+"\n")
PY
            after="$(md5sum "$conf" | cut -d" " -f1)"
            python3 "$EXPORT" "$conf" --name "${svc}-${name}" \
                --outdir "$(dirname "$conf")" --all >/dev/null \
                || log "  QR не собран для $svc/$name (см. предупреждение выше)"
            if [ "$before" = "$after" ]; then
                same=$((same+1))
            else
                changed=$((changed+1)); changed_list="$changed_list $svc/$name"
                log "Изменён: $svc/$name"
            fi
        done
    done
    # Итог важнее перечисления: после обновления слоя нужно знать не «что-то
    # происходило», а придётся ли людям заново импортировать конфиги.
    if [ "$changed" != 0 ]; then
        log "Конфиги клиентов: $same без изменений, $changed изменено"
        log "   Заново скачать конфиг нужно:$changed_list"
    elif [ "$missed" = 0 ]; then
        log "Конфиги клиентов: $same без изменений — переимпорт не нужен"
    else
        log "Конфиги клиентов: $same без изменений"
    fi
    # Ненулевой код: часть клиентов осталась на прежнем профиле. Обе вызывающих
    # стороны это уже разбирают — install.sh печатает «повтори вручную», бот
    # отвечает отказом, — и до сих пор обеим сообщалось об успехе.
    if [ "$missed" != 0 ]; then
        err "Сервисов пропущено: $missed — конфиги их клиентов НЕ пересобраны"
        return 1
    fi
    return 0
}

# ── проверка и удаление просроченных временных клиентов ──────────────────────
# Колонок в expiry.tsv три или четыре. Четвёртая — что делать по истечении:
# `freeze` замораживает, всё остальное (в том числе ПУСТО и отсутствие колонки)
# удаляет. Умолчание выбрано так, чтобы у всех уже выданных временных клиентов
# поведение не изменилось ни на байт: строка из трёх полей и записывается тремя.
#
# Запись сохраняется, если действие не удалось. Прежде строка снималась в любом
# случае: одна неудачная попытка делала просроченного клиента бессрочным, и
# больше о нём не вспоминал никто. Теперь таймер будет пробовать снова каждые
# пять минут и каждые пять минут говорить об этом вслух — шумно, зато честно.
expire_check() {
    [ -f "$EXPIRY_FILE" ] || exit 0
    local now; now="$(date +%s)"
    local tmp
    # Рядом с самим файлом, а не в /tmp: mv между файловыми системами — это
    # копирование, и обрыв посреди него оставил бы список сроков обрубленным.
    # У юнита к тому же PrivateTmp, так что /tmp у него вообще свой.
    tmp="$(mktemp "${EXPIRY_FILE}.XXXXXX")"
    chmod --reference="$EXPIRY_FILE" "$tmp" 2>/dev/null || chmod 600 "$tmp"
    local name svc when mode keep act rc
    # `|| [ -n "$name" ]` — последняя строка файла без завершающего перевода
    # строки. Без этого read отдаёт 1, цикл кончается, а строка не попадает ни в
    # действие, ни в новый файл: срок исчезал молча вместе с клиентом.
    while IFS=$'\t' read -r name svc when mode || [ -n "$name" ]; do
        [ -n "$name" ] || continue
        keep=1
        case "$when" in
            ''|*[!0-9]*)
                # Раньше сравнение шло с `2>/dev/null`, и мусор в колонке
                # означал «срок не наступил» — навсегда и беззвучно.
                err "expiry.tsv: у клиента '$name' ($svc) срок '$when' не число — строка оставлена, ничего не сделано" ;;
            *)
                if [ "$now" -ge "$when" ]; then
                    case "${mode:-}" in
                        ''|delete) act=del ;;
                        freeze)    act=freeze ;;
                        *) act=""
                           err "expiry.tsv: у клиента '$name' ($svc) неизвестное действие '$mode' — строка оставлена, ничего не сделано" ;;
                    esac
                    # Подоболочка обязательна: die внутри del_client и
                    # freeze_client — это exit, и он оборвал бы ВЕСЬ прогон до
                    # mv ниже, оставив список сроков нетронутым, а остальных
                    # клиентов — необработанными.
                    if [ "$act" = del ]; then
                        log "Срок клиента '$name' ($svc) истёк — удаляю"
                        rc=0; ( del_client "$name" "$svc" ) || rc=$?
                        if [ "$rc" = 0 ]; then keep=0
                        else err "клиента '$name' удалить не удалось — срок оставлен, попробую снова"; fi
                    elif [ "$act" = freeze ]; then
                        log "Срок клиента '$name' ($svc) истёк — замораживаю"
                        rc=0; ( freeze_client "$name" "$svc" ) || rc=$?
                        if [ "$rc" = 0 ]; then keep=0
                        else err "клиента '$name' заморозить не удалось — срок оставлен, попробую снова"; fi
                    fi
                fi ;;
        esac
        if [ "$keep" = 1 ]; then
            # Ровно столько полей, сколько было. Дописав пустую четвёртую всем,
            # мы поменяли бы формат файла у тех, кто о заморозке не просил, —
            # и любой откат слоя на прежнюю версию перестал бы истекать сроки.
            if [ -n "${mode:-}" ]; then
                printf '%s\t%s\t%s\t%s\n' "$name" "$svc" "$when" "$mode" >> "$tmp"
            else
                printf '%s\t%s\t%s\n' "$name" "$svc" "$when" >> "$tmp"
            fi
        fi
    done < "$EXPIRY_FILE"
    mv -f "$tmp" "$EXPIRY_FILE"
}

# Замок берётся на уровне диспетчера, а не внутри функций: expire_check зовёт
# del_client, и второй flock на том же файле дал бы самодедлок.
# Читающие команды (list, overview) оставлены без замка сознательно — иначе
# бот вис бы на всё время восстановления.
#
# Замок берут ТОЛЬКО здесь и ни в одной функции. `exec 9>файл` внутри
# lock_wait переоткрывает тот же дескриптор, а переоткрытие снимает flock —
# то есть вложенный вызов не заблокировался бы (самодедлока нет), а ТИХО
# отпустил бы уже взятый замок, и остаток операции шёл бы наперегонки с
# таймерами. Поэтому freeze-sync, зовущий freeze/unfreeze, тоже берёт замок
# один раз — здесь.
case "${1:-}" in
    add|del|regen-all|freeze|unfreeze|freeze-sync)
        lock_wait 60 "изменение клиентов" \
            || die "занято другой операцией (восстановление? обфускация?) — повтори" ;;
    expire-check)
        # Пропустить тик безопасно: следующий придёт через пять минут, а
        # ожидание кончилось бы SIGTERM по TimeoutStartSec посреди правки.
        lock_try "проверка сроков" \
            || { log "состояние слоя занято — пропускаю тик"; exit 0; } ;;
esac

case "${1:-}" in
    add)
        [ $# -ge 2 ] || die "Укажи имя: add <name> [antizapret|vpn|antizapret3|vpn3] [--ttl 2h] [--on-expiry freeze]"
        name="$2"; svc="antizapret"; ttl=""; on_expiry=""
        shift 2
        while [ $# -gt 0 ]; do
            case "$1" in
                --ttl) ttl="${2:-}"; shift 2 ;;
                --on-expiry)
                    case "${2:-}" in
                        freeze|delete) on_expiry="$2" ;;
                        *) die "--on-expiry принимает freeze или delete (умолчание — delete)" ;;
                    esac
                    shift 2 ;;
                antizapret|vpn|antizapret3|vpn3) svc="$1"; shift ;;
                # Раньше здесь стоял молчаливый `*) shift`, и любое незнакомое
                # слово просто выбрасывалось: запрос на antizapret3 тихо создавал
                # клиента 2.0 в другом каталоге. Теперь — явная ошибка.
                *) die "Неизвестный аргумент '$1'. Сервисы: antizapret|vpn|antizapret3|vpn3, срок: --ttl 2h, по истечении: --on-expiry freeze" ;;
            esac
        done
        # Без срока действию по истечении неоткуда взяться. Промолчать здесь
        # значило бы пообещать заморозку, которая никогда не наступит.
        if [ -n "$on_expiry" ] && [ -z "$ttl" ]; then
            die "--on-expiry без --ttl ничего не значит: срок не задан, истекать нечему"
        fi
        add_client "$name" "$svc" "$ttl" "$on_expiry" ;;
    freeze)
        [ $# -ge 2 ] || die "Укажи имя: freeze <name> [antizapret|vpn|antizapret3|vpn3]"
        freeze_client "$2" "${3:-antizapret}" ;;
    unfreeze)
        [ $# -ge 2 ] || die "Укажи имя: unfreeze <name> [antizapret|vpn|antizapret3|vpn3]"
        unfreeze_client "$2" "${3:-antizapret}" ;;
    frozen) list_frozen "${2:-antizapret}" ;;
    freeze-sync) freeze_sync "${2:-}" ;;
    del)
        [ $# -ge 2 ] || die "Укажи имя: del <name> [antizapret|vpn|antizapret3|vpn3]"
        del_client "$2" "${3:-antizapret}"
        # вычистить из expiry
        # grep -v отдаёт 1, когда не напечатал НИ ОДНОЙ строки, — а это ровно
        # случай удаления последней записи файла. С `&& mv` подстановка не
        # доезжала, строка срока оставалась жить, рядом копился мусорный .tmp,
        # и awg-expire потом бил по клиенту, которого уже нет. Код 1 здесь не
        # признак беды и на подстановку влиять не должен; код >=1 — уже ошибка
        # самого grep, и тогда трогать файл нельзя, иначе один сбой чтения
        # стёр бы сроки всем.
        if [ -f "$EXPIRY_FILE" ]; then
            # Имя подставлялось прямо в PCRE. Клиент по имени `.*` вычистил бы
            # сроки ВСЕМ; клиент `b*` не вычистил бы даже своего собственного —
            # и оба раза молча. awk сравнивает поля как строки, а не как
            # выражение, и заодно снимает разбор кода 1: он не значит у awk
            # ничего, тогда как у grep -v им обозначался пустой вывод, то есть
            # ровно случай удаления последней записи.
            awk -F'\t' -v n="$2" -v s="${3:-antizapret}" \
                '!($1 == n && $2 == s)' "$EXPIRY_FILE" > "${EXPIRY_FILE}.tmp" 2>/dev/null
            case "$?" in
                0) mv -f "${EXPIRY_FILE}.tmp" "$EXPIRY_FILE" 2>/dev/null || rm -f "${EXPIRY_FILE}.tmp" ;;
                *) rm -f "${EXPIRY_FILE}.tmp"
                   err "срок клиента $2 не вычищен из $EXPIRY_FILE" ;;
            esac
        fi ;;
    list)  list_clients "${2:-antizapret}" ;;
    regen-all) regen_all ;;
    expire-check) expire_check ;;
    # Справка — это ШАПКА файла, а не все его комментарии: ниже по файлу
    # идут заметки для читателя кода, и владелец получал их вместо справки,
    # начиная с обрубленного шебанга.
    *) awk 'NR==1||/^# *SPDX-/{next} /^#/{sub(/^# ?/,"");print;next} {exit}' "$0"; exit 0 ;;
esac
