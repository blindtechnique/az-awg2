#!/usr/bin/env bash
# client-awg.sh — генерация клиента AmneziaWG для AntiZapret-AWG.
# Делает: ключи (awg) → выбор свободного IP → добавление peer в серверный
# интерфейс (awg set + запись в .conf) → рендер клиентского .conf → QR + vpn:// URI.
#
# Использование:
#   awg-client activate NAME SERVICE    повторить применение сохранённого ключа
#   awg-client repair-exports            пересобрать ссылки и QR из .conf
#   awg-client sync-dns                  сверить DNS полного VPN со штатным
#   client-awg.sh add <name> [antizapret|vpn|antizapret3|vpn3|antizapret31|vpn31] [--ttl 2h] [--client-preset default|testa|testb|testc]
#   TestA, TestB и TestC меняют только MTU, J и I нового клиента. По умолчанию используется профиль слоя.
#   client-awg.sh del   <name> [antizapret|vpn]    # удалить клиента
#   client-awg.sh list  [antizapret|vpn]           # список
#   client-awg.sh regen-all [awg2|awg3|awg31]            # пересоздать конфиги всех
#                                                    (после смены обфускации)
#   client-awg.sh expire-check                     # удалить просроченные (по таймеру)
# Профиль обфускации берётся из /etc/amnezia/amneziawg/obfuscation.env
# (единый источник, тот же, что применён к серверу — иначе туннель не встанет).
set -euo pipefail
umask 077
STATE_TOOL="$(dirname "$(readlink -f "$0")")/awg_state.py"

AWG_DIR="/etc/amnezia/amneziawg"
STATE_ENV="${AWG_DIR}/obfuscation.env"
CLIENT_DIR="/opt/antizapret-awg/clients"
SELF_DIR="$(dirname "$(readlink -f "$0")")"
EXPORT="${SELF_DIR}/awg-export.py"
[ -f "$EXPORT" ] || EXPORT="${SELF_DIR}/../bin/awg-export.py"

log() { printf '\033[1;36m[client-awg]\033[0m %s\n' "$*"; }
err() { printf '\033[1;31m[client-awg]\033[0m %s\n' "$*" >&2; }
die() { err "$*"; exit 1; }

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
        2) err "нет flock (пакет util-linux): $2 невозможно без блокировки" ;;
        *) err "не открыть замок $AWG_LOCK: $2 невозможно без блокировки" ;;
    esac
}
# Для ручных операций: ждём. Отдельный код 1 именно на «не дождались» — у
# `flock -w` на команде код 1 неотличим от отказа самой команды.
lock_wait() {  # lock_wait <секунд> <что защищаем>
    local o=0
    _lock_open || o=$?
    [ "$o" = 0 ] || { _lock_excuse "$o" "$2"; return 1; }
    flock -w "$1" 9 && return 0
    err "$2: за $1 с не удалось взять $AWG_LOCK — идёт другая операция"
    return 1
}
# Для таймеров: не ждём ни секунды. У oneshot-юнитов TimeoutStartSec по
# умолчанию 90 с, и ожидание кончилось бы SIGTERM посреди правки файлов.
lock_try() {  # lock_try <что защищаем>
    local o=0
    _lock_open || o=$?
    [ "$o" = 0 ] || { _lock_excuse "$o" "$1"; return 1; }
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
    [ -f "$SERVICES" ] && . "$SERVICES"
    # LAYER=2 — kernel-модуль (обычные сервисы), LAYER=3 — userspace-датапас.
    # От него зависят и профиль обфускации, и MTU, и способ перезагрузки peers.
    LAYER=2; PROFILE_SUFFIX=3
    case "$svc" in
        antizapret)
            IFACE="${AZ_IFACE:-antizapret}"; SUBNET="${AZ_SUBNET:-10.29.8}"
            PORT="${AZ_PORT:-51443}"; DNS_SRV="${AZ_DNS:-10.29.8.1}"; SPLIT="${AZ_SPLIT:-1}" ;;
        vpn)
            IFACE="${VPN_IFACE:-vpn}"; SUBNET="${VPN_SUBNET:-10.28.8}"
            PORT="${VPN_PORT:-51080}"; DNS_SRV="${VPN_DNS:-10.29.8.1}"; SPLIT="${VPN_SPLIT:-0}" ;;
        antizapret3)
            [ "${LAYER3:-0}" = 1 ] || die "Слой 3.x не установлен (install.sh --add31)"
            IFACE="${AZ3_IFACE:-antizapret-awg3}"; SUBNET="${AZ3_SUBNET:-10.29.10}"
            PORT="${AZ3_PORT:-0}"; DNS_SRV="${AZ3_DNS:-10.29.8.1}"; SPLIT="${AZ3_SPLIT:-1}"
            LAYER=3; MTU="${MTU3:-1380}" ;;
        antizapret31|vpn31)
            [ "${LAYER31:-0}" = 1 ] || die "Отдельный слой 3.1 не установлен"
            LAYER=3; PROFILE_SUFFIX=31; MTU="$MTU31"
            if [ "$svc" = vpn31 ]; then
                IFACE="$VPN31_IFACE"; SUBNET="$VPN31_SUBNET"; PORT="$VPN31_PORT"; DNS_SRV="$VPN31_DNS"; SPLIT=0
            else
                IFACE="$AZ31_IFACE"; SUBNET="$AZ31_SUBNET"; PORT="$AZ31_PORT"; DNS_SRV="$AZ31_DNS"; SPLIT=1
            fi ;;
        vpn3)
            [ "${LAYER3:-0}" = 1 ] || die "Слой 3.x не установлен (install.sh --add31)"
            IFACE="${VPN3_IFACE:-vpn-awg3}"; SUBNET="${VPN3_SUBNET:-10.28.10}"
            PORT="${VPN3_PORT:-0}"; DNS_SRV="${VPN3_DNS:-10.29.8.1}"; SPLIT="${VPN3_SPLIT:-0}"
            LAYER=3; MTU="${MTU3:-1380}" ;;
        *) die "Неизвестный сервис: $svc (antizapret|vpn|antizapret3|vpn3|antizapret31|vpn31)" ;;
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
        STATE_ENV="${AWG_DIR}/obfuscation${PROFILE_SUFFIX:-3}.env"
        keys="$keys HeaderProtectionKey ContentPaddingAddition RekeyAfterTime"
        keys="$keys RekeyTimeout RejectAfterTime KeepaliveTimeout MaxHandshakeAttempts RandomTrailers DisableCookies"
    fi
    [ -f "$STATE_ENV" ] || die "Нет $STATE_ENV — сначала запусти awg-obfuscation.sh"
    # regen-all проходит оба слоя в одном процессе. Отсутствующее поле
    # (включая I2–I5) не должно наследоваться из предыдущего профиля.
    local field
    for field in $keys; do local "AWG_$field="; done
    # shellcheck disable=SC1090
    . "$STATE_ENV"
    # Client-only signature packets do not change the server handshake profile.
    if [ "$LAYER" = 3 ]; then
        local override="AWG_MIMIC${PROFILE_SUFFIX}_HOST"
        if [ -n "${!override:-}" ]; then
            for field in I1 I2 I3 I4 I5; do
                override="AWG_MIMIC${PROFILE_SUFFIX}_$field"
                printf -v "AWG_$field" '%s' "${!override:-}"
            done
        fi
    fi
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

# ── выбор свободного IP в подсети ────────────────────────────────────────────
next_ip() {
    local used; used="$(grep -oE "AllowedIPs = ${SUBNET//./\\.}\.[0-9]+" "$SERVER_CONF" \
        | grep -oE '[0-9]+$' || true)"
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
valid_name() {
    [[ -n "$1" && "$1" != */* && "$1" != *[[:cntrl:]]* && "$1" != *'[Peer]'* ]]
}

activate_saved() {
    local name="$1" svc="$2"
    valid_name "$name" || die "Недопустимое имя клиента"
    resolve_service "$svc"

    python3 "$STATE_TOOL" activate "$CLIENT_DIR/$svc/$svc-$name-am.conf" "$SERVER_CONF" "$IFACE" "$EXPIRY_FILE" "$name" "$svc" \
        || die "Активация не подтверждена. Проверьте интерфейс и повторите команду awg-client activate $name $svc"
}

add_client() {
    local name="$1" svc="${2:-antizapret}" ttl="${3:-}"
    valid_name "$name" || die "Недопустимое имя клиента"
    local when="" note=""
    if [ -n "$ttl" ]; then
        when="$(python3 "$STATE_TOOL" deadline "$ttl")"
        systemctl is-enabled --quiet awg-expire.timer && systemctl is-active --quiet awg-expire.timer \
            || die "Нужен активный awg-expire.timer с автозапуском"
        note=" · до $(date -d "@$when" '+%Y-%m-%d %H:%M')"
    fi
    resolve_service "$svc"; load_obfuscation
    if [ "${4:-default}" != default ]; then
        if [ "$LAYER" = 3 ] && [ "$PROFILE_SUFFIX" = 3 ] && ! grep -Eq "^AWG_RandomTrailers=['\"]?on['\"]?[[:space:]]*$" "$STATE_ENV"; then
            die "TestA, TestB и TestC доступны только на слоях 2.0 и 3.1"
        fi
        MTU=1280
        AWG_OBFUSCATION="$(python3 "$(dirname "$STATE_TOOL")/client_testa.py" "$4" <<<"$AWG_OBFUSCATION")" \
            || die "Не удалось подготовить $4"
    fi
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
    local endpoint_key=AWG_ENDPOINT2
    if [ "$LAYER" = 3 ]; then endpoint_key="AWG_ENDPOINT$PROFILE_SUFFIX"; fi
    host="${!endpoint_key:-}"
    [ -n "$host" ] || host="$(server_host)"
    [ -n "$host" ] || die "Не удалось определить адрес сервера. Запустите install.sh --endpoints"

    local allowed dns client_dns
    if [ "$SPLIT" = 1 ]; then
        # split-routing: DNS = внутренний knot AntiZapret (из services.env);
        # AllowedIPs = своя подсеть + сам knot/32 (для keep-режима) + forward-подсети
        # AntiZapret (/etc/wireguard/ips) — ОСНОВА обхода блокировок
        dns="${DNS_SRV:-${SUBNET}.1}"
        # `|| true`: без файла ips подстановка вернула бы 1, и под set -e скрипт
        # умер бы молча, без единой строки в выводе — искать такое потом больно
        allowed="${SUBNET}.0/24, ${dns}/32$(cat /etc/wireguard/ips 2>/dev/null || true)"
    else
        # Полный туннель наследует отдельную настройку DNS штатного VPN.
        dns="${DNS_SRV:-10.29.8.1}"; allowed="0.0.0.0/0, ::/0"
    fi
    # Импорт .conf в AmneziaVPN 5.1.1.10 извлекает DNS только парой.
    # Повторяем единственный адрес, как в dns1/dns2 ключа vpn://.
    # В AllowedIPs остаётся один маршрут к резолверу.
    client_dns="$dns"
    [[ "$dns" == *,* ]] || client_dns="$dns, $dns"
    if [[ "$dns" == *,* && "$dns" != *" "* ]]; then client_dns="${dns/,/, }"; fi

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
    chmod 700 "$CLIENT_DIR" "$outdir"
    [ -n "$cpub" ] || die "Пустой ключ клиента"
    python3 "$STATE_TOOL" expiry "$EXPIRY_FILE" "$name" "$svc" "$when"
    if ! python3 "$EXPORT" --publish "$conf" <<EOF
[Interface]
PrivateKey = ${cpriv}
Address = ${cip}/32
DNS = ${client_dns}
MTU = ${MTU:-1320}
${AWG_OBFUSCATION}

[Peer]
PublicKey = ${spub}
PresharedKey = ${cpsk}
Endpoint = ${host}:${PORT}
AllowedIPs = ${allowed}
PersistentKeepalive = 15
EOF
    then
        python3 "$STATE_TOOL" expiry "$EXPIRY_FILE" "$name" "$svc" ""
        die "Не удалось записать конфиг"
    fi
    if ! python3 "$STATE_TOOL" append "$SERVER_CONF" <<EOF

[Peer]
# ${name}
PublicKey = ${cpub}
PresharedKey = ${cpsk}
AllowedIPs = ${cip}/32
EOF
    then
        local stem="${conf%-am.conf}"
        rm -f "$conf" "$stem.vpn" "$stem.conf.png" "$stem.vpn.png"
        python3 "$STATE_TOOL" expiry "$EXPIRY_FILE" "$name" "$svc" ""
        die "Не удалось записать peer"
    fi
    activate_saved "$name" "$svc"
    log "Клиент '$name' ($svc)${note} создан:"
    log "  conf : $conf"
    if [ -f "${outdir}/${svc}-${name}.conf.png" ]; then
        log "  QR   : ${outdir}/${svc}-${name}.conf.png        (AmneziaWG native / WireGuard)"
    else
        log "  QR   : (не создан — см. предупреждение экспортёра выше)"
    fi
    if [ -f "${outdir}/${svc}-${name}.vpn" ]; then
        log "  URI  : ${outdir}/${svc}-${name}.vpn        (Amnezia VPN app)"
    fi
    if [ -f "${outdir}/${svc}-${name}.vpn.png" ]; then
        log "  QR-URI: ${outdir}/${svc}-${name}.vpn.png"
    fi
    echo "$conf"
}

# ── удалить клиента ──────────────────────────────────────────────────────────
del_client() {
    local name="$1" svc="${2:-antizapret}"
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
    valid_name "$name" || return 1
    python3 "$STATE_TOOL" remove "$SERVER_CONF" "$cpub" || return 1
    if awg set "$IFACE" peer "$cpub" remove 2>/dev/null; then
        local peers
        peers="$(awg show "$IFACE" peers)" || return 1
        if grep -Fxq -- "$cpub" <<< "$peers"; then
            err "Ключ всё ещё активен на $IFACE, срок сохранён"
            return 1
        fi
    else
        local links
        links="$(ip -o link show)" || return 1
        if awk -F': ' -v dev="$IFACE" '$2 == dev || index($2,dev "@")==1 {found=1} END {exit !found}' <<< "$links"; then
            err "Не удалось отозвать доступ на $IFACE, срок сохранён"
            return 1
        fi
    fi
    local base="${outdir}/${svc}-$name"
    python3 "$STATE_TOOL" expiry "$EXPIRY_FILE" "$name" "$svc" "" || return 1
    python3 "$STATE_TOOL" remove-exports "$base" || return 1
    log "Клиент удалён"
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
    case "${1:-}" in ""|awg2|awg3|awg31) ;; *) die "regen-all [awg2|awg3|awg31]" ;; esac
    for svc in antizapret vpn antizapret3 vpn3 antizapret31 vpn31; do
        case "${1:-}/$svc" in
            /*|awg2/antizapret|awg2/vpn|awg3/*3|awg31/*31) ;;
            *) continue ;;
        esac
        case "$svc" in
            *31) [ "${LAYER31:-0}" = 1 ] || continue
                prof="${AWG_DIR}/obfuscation31.env"; v3=" --v31" ;;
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
            python3 - "$conf" "$AWG_OBFUSCATION" "$(dirname "$STATE_TOOL")" <<'PY' | python3 "$EXPORT" --publish "$conf"
import sys, re
path, block = sys.argv[1], sys.argv[2]
txt = open(path, encoding="utf-8").read().splitlines()
preset = None
if any(line.strip().startswith("# awg-client-preset = ") for line in txt):
    sys.path.insert(0, sys.argv[3])
    import client_testa
    preset = client_testa.saved_preset(txt)
    if preset:
        block = client_testa.render(block, preset, saved=txt)
obf = {"Jc","Jmin","Jmax","S1","S2","S3","S4","H1","H2","H3","H4","I1","I2","I3","I4","I5",
       # ключи 3.0: их тоже вычищаем, иначе после смены профиля в конфиге
       # останется старый header protection и клиент не сойдётся с сервером
       "HeaderProtectionKey","ContentPaddingAddition","RekeyAfterTime","RekeyTimeout",
       "RejectAfterTime","KeepaliveTimeout","MaxHandshakeAttempts","RandomTrailers","DisableCookies"}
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
    if preset and in_iface:
        if key == "MTU": continue
        if line.strip() == "# awg-client-preset = " + preset: out.append("MTU = 1280")
    if key in obf: continue   # вычистить obf и вне [Interface] (защита от порчи)
    out.append(line)
if [x for x in out if x.strip()] == [x for x in txt if x.strip()]:
    sys.stdout.buffer.write(open(path, "rb").read())
else:
    sys.stdout.write("\n".join(out) + "\n")
PY
            after="$(md5sum "$conf" | cut -d" " -f1)"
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
expire_check() {
    [ -f "$EXPIRY_FILE" ] || return 0
    local now name svc when rc=0
    now="$(date +%s)"
    # del_client атомарно заменяет таблицу только после отзыва.
    while IFS=$'\t' read -r name svc when || [ -n "$name" ]; do
        [ -n "$name" ] || continue
        if ! [[ "$when" =~ ^[0-9]{1,12}$ ]]; then
            err "Повреждён срок клиента $name"
            rc=1
        elif [ "$now" -ge "$when" ]; then
            ( del_client "$name" "$svc" ) </dev/null || rc=1
        fi
    done < "$EXPIRY_FILE"
    return "$rc"
}

# Замок берётся на уровне диспетчера, а не внутри функций: expire_check зовёт
# del_client, и второй flock на том же файле дал бы самодедлок.
# Читающие команды (list, overview) оставлены без замка сознательно — иначе
# бот вис бы на всё время восстановления.
case "${1:-}" in
    add|activate|repair-exports|sync-dns|del|regen-all)
        lock_wait 60 "изменение клиентов" \
            || die "занято другой операцией (восстановление? обфускация?) — повтори" ;;
    expire-check)
        # Пропустить тик безопасно: следующий придёт через пять минут, а
        # ожидание кончилось бы SIGTERM по TimeoutStartSec посреди правки.
        lock_try "проверка сроков" \
            || { log "состояние слоя занято — пропускаю тик"; exit 0; } ;;
esac

# A watchdog may be about to restore the previous roster after a crash.
case "${1:-}" in
    add|activate|repair-exports|sync-dns|del|regen-all|expire-check)
        if [[ -f /var/lib/az-awg2-update/pending.json && ${AWG_RECOVERY_OWNER:-} != az-awg2 ]]; then
            die "Сначала завершите откат обновления AWG (az-awg2-update --recover)"
        fi ;;
esac

case "${1:-}" in
    repair-exports|sync-dns|activate)
        [ ! -e "$AWG_DIR/.restore-in-progress" ] && [ ! -e "$AWG_DIR/.migrate-in-progress" ] \
            || die "Сначала завершите восстановление или миграцию" ;;
esac

case "${1:-}" in
    repair-exports) python3 "$EXPORT" --repair-tree "$CLIENT_DIR" ;;
    sync-dns) python3 "$EXPORT" --sync-dns "$AWG_DIR/services.env" "$CLIENT_DIR" /root/antizapret /etc/wireguard ;;
    activate)
        [ "$#" = 3 ] || die "awg-client activate NAME SERVICE"
        activate_saved "$2" "$3" ;;
    add)
        [ $# -ge 2 ] || die "Укажи имя: add <name> [antizapret|vpn|antizapret3|vpn3|antizapret31|vpn31] [--ttl 2h]"
        name="$2"; svc="antizapret"; ttl=""; preset=""
        shift 2
        while [ $# -gt 0 ]; do
            case "$1" in
                --client-preset)
                    [[ -z "$preset" && "${2:-}" =~ ^(default|testa|testb|testc)$ ]] || die "Укажите один --client-preset default|testa|testb|testc"
                    preset="$2"; shift 2 ;;
                --ttl) [ -n "${2:-}" ] && [ -z "$ttl" ] || die "Укажите один срок --ttl"; ttl="$2"; shift 2 ;;
                antizapret|vpn|antizapret3|vpn3|antizapret31|vpn31) svc="$1"; shift ;;
                # Раньше здесь стоял молчаливый `*) shift`, и любое незнакомое
                # слово просто выбрасывалось: запрос на antizapret3 тихо создавал
                # клиента 2.0 в другом каталоге. Теперь — явная ошибка.
                *) die "Неизвестный аргумент '$1'. Сервисы: antizapret|vpn|antizapret3|vpn3|antizapret31|vpn31, срок: --ttl 2h" ;;
            esac
        done
        [ ! -e "$AWG_DIR/.restore-in-progress" ] || die "Сначала завершите восстановление"
        add_client "$name" "$svc" "$ttl" "${preset:-default}" ;;
    del)
        [ $# -ge 2 ] || die "Укажи имя: del <name> [antizapret|vpn|antizapret3|vpn3|antizapret31|vpn31]"
        del_client "$2" "${3:-antizapret}"
        ;;
    list)  list_clients "${2:-antizapret}" ;;
    regen-all) regen_all "${2:-}" ;;
    endpoint-default) server_host ;;
    expire-check) expire_check ;;
    # Справка — это ШАПКА файла, а не все его комментарии: ниже по файлу
    # идут заметки для читателя кода, и владелец получал их вместо справки,
    # начиная с обрубленного шебанга.
    *) awk 'NR==1||/^# *SPDX-/{next} /^#/{sub(/^# ?/,"");print;next} {exit}' "$0"; exit 0 ;;
esac
