#!/usr/bin/env bash
# Optional HTTPS endpoint for a fresh server. Existing web servers stay manual.
set -euo pipefail
src=$(cd "$(dirname "$0")" && pwd)
domain='' port=8443 plan=0 prepare=0
while (($#)); do
    case "$1" in
        --host) domain=${2:?}; shift 2 ;;
        --port) port=${2:?}; shift 2 ;;
        --plan) plan=1; shift ;;
        --prepare-site) prepare=1; shift ;;
        *) echo 'Usage: --vless-https --host sub.example [--port 8443] [--plan]' >&2; exit 2 ;;
    esac
done
die() { echo "$*" >&2; exit 1; }
[[ $domain =~ ^[a-z0-9.-]+$ && $domain == *.* && ${#domain} -le 253 ]] || die 'Укажите домен HTTPS'
IFS=. read -ra labels <<<"$domain"
[[ $domain != *. && ! $domain =~ ^[0-9.]+$ ]] || die 'Нужен домен без завершающей точки'
for label in "${labels[@]}"; do
    [[ $label =~ ^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$ ]] || die 'Некорректный домен'
done
[[ $port =~ ^[1-9][0-9]{0,4}$ ]] && ((port <= 65535 && port != 80 && port != 18089)) || die 'Некорректный TCP-порт'
base="https://$domain:$port/az"
render() { sed -e "s/HOST_NAME/$domain/g" -e "s/HTTPS_PORT/$port/g" "$src/subscription-$1.conf.in"; }
if ((plan)); then
    echo "# $base — шаблоны для проверки, без установки и сетевых запросов"
    render http
    render tls
    exit
fi
((EUID == 0)) || die 'Нужен root'
if ((prepare)); then
    ! command -v az-vless >/dev/null || die 'VLESS уже установлен. Настройте HTTPS без --prepare-site'
else
    command -v az-vless >/dev/null || die 'Сначала установите VLESS'
    old=$(az-vless settings | python3 -c 'import json,sys; print(json.load(sys.stdin)["base"])')
    [[ -z $old || $old == "$base" ]] || die 'Уже задан другой адрес подписки'
    az-vless doctor >/dev/null
fi
getent ahostsv4 "$domain" >/dev/null || die 'Нет A-записи'
state=/etc/az-subscription
http=/etc/nginx/conf.d/az-http.conf
tls=/etc/nginx/conf.d/az-tls.conf
hook=/etc/letsencrypt/renewal-hooks/deploy/az-nginx
default=/etc/nginx/sites-enabled/default
web=/var/www/az-acme
if [[ ! -f $state/base ]]; then
    [[ ! -e /etc/nginx && ! -e $state && ! -e $hook ]] || die 'Обнаружена существующая конфигурация. Используйте --plan для ручной интеграции.'
    for p in 80 "$port"; do
        listeners=$(ss -Hlnt "sport = :$p")
        [[ -z $listeners ]] || die "TCP $p уже занят"
    done
    [[ $(systemctl is-enabled nginx.service 2>/dev/null || :) != masked* ]] || die 'nginx уже замаскирован'
    install -d -m 700 "$state"
    printf '%s\n' "$base" >"$state/base"
fi
[[ $(cat "$state/base") == "$base" ]] || die 'Проверьте ранее выбранный адрес'
if ! command -v nginx >/dev/null || ! command -v certbot >/dev/null; then
    # Do not expose the package welcome site during installation.
    systemctl mask --runtime nginx.service
    trap 'systemctl unmask --runtime nginx.service' EXIT
    DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends nginx certbot
    systemctl unmask --runtime nginx.service
    trap - EXIT
fi
if [[ -L $default && $(readlink "$default") == /etc/nginx/sites-available/default ]]; then
    mv "$default" "$state/default.original"
fi
put() {
    local path=$1 mode=$2 tmp
    tmp=$(mktemp "$state/render.XXXXXXXX")
    cat >"$tmp"
    if [[ -e $path || -L $path ]]; then
        cmp -s "$tmp" "$path" || die "Существующий файл отличается: $path"
    else
        install -m "$mode" "$tmp" "$path"
    fi
    rm -f "$tmp"
}
install -d -m 755 "$web/.well-known/acme-challenge" "$(dirname "$hook")"
render http | put "$http" 644
nginx -t
systemctl enable --now nginx
systemctl reload nginx
certbot certonly --non-interactive --agree-tos --register-unsafely-without-email --keep-until-expiring \
    --webroot -w "$web" --cert-name "$domain" -d "$domain"
printf '%s\n' '#!/bin/sh' 'set -eu' '/usr/sbin/nginx -t' '/usr/bin/systemctl reload nginx' | put "$hook" 755
if [[ -f $tls && $prepare == 0 ]]; then
    # A managed site may already serve retained ports and XHTTP TLS.
    az-vless settings | python3 -IB -c '
import json,sys
sys.path.insert(0,sys.argv[1])
import subscription_port
c=json.load(sys.stdin)
c["base"]=sys.argv[2]
before,expected=subscription_port.transport(c)
if before != expected: sys.exit("Проверьте конфигурацию nginx")
' "$src" "$base"
else
    render tls | put "$tls" 644
fi
nginx -t
systemctl reload nginx
systemctl enable --now certbot.timer
# Check the certificate and local listener before advertising the subscription.
check() { curl -q -sS --noproxy '*' --resolve "$domain:$port:127.0.0.1" --max-time 8 -o /dev/null -w '%{http_code}' "$1"; }
[[ $(check "$base/") == 404 ]] || die 'Ошибка проверки HTTPS'
if ((prepare)); then echo "HTTPS готов для установки VLESS на $base"; exit 0; fi
if [[ -z $old ]]; then az-vless settings --base "$base" --yes; fi
systemctl is-active --quiet az-vless-feed.socket
[[ $(check "$base/happ-$(printf '%064d' 0)") == 404 ]] || die 'Проверьте обработчик подписки'
echo "HTTPS настроен. Проверьте доступ к $base/ с телефона (ожидается HTTP 404)."
