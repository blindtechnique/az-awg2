"""Shared VLESS settings. Keep profile defaults separate from issued credentials."""
import copy
import hashlib
from pathlib import Path
import secrets
import socket
import ssl
import subprocess
import time
from urllib.parse import urlsplit

import profiles as p

MANAGED = Path("/etc/az-subscription/base")
DEFAULT_SNI = "www.microsoft.com"


def arguments(a, install=False):
    for key in ("host", "sni", "base"):
        a.add_argument("--" + key)
    a.add_argument("--port", type=int, help="Порт TCP Reality, 0 отключает этот вход")
    a.add_argument("--primary", choices=("tcp", "xhttp", "tls"), help="Основной транспорт для выдачи профилей")
    a.add_argument("--xhttp-tls-port", type=int, help="XHTTP с сертификатом штатной HTTPS-подписки, 0 отключает")
    a.add_argument("--xhttp-port", type=int, help="Отдельный TCP-порт XHTTP Reality. По умолчанию выключен, 0 отключает")
    a.add_argument("--update-hours", type=int, help="Интервал обновления подписок в часах, по умолчанию 6")
    a.add_argument("--happ-flag", help="Один значок для обеих строк Happ, например CZ. Минус убирает флаг")
    a.add_argument("--happ-az-flag", help="Значок AntiZapret в Happ, например EE или 🇪🇪")
    a.add_argument("--happ-vpn-flag", help="Значок VPN (full) в Happ, например RU или 🇷🇺")
    a.add_argument("--title", help="Название подписки до 25 символов. Пустая строка возвращает домен")
    a.add_argument("--fingerprint", choices=p.FINGERPRINTS, help="uTLS обычных профилей и v2rayNG")
    a.add_argument("--happ-fingerprint", choices=p.FINGERPRINTS, help="uTLS подписки Happ")
    a.add_argument("--sniffing", choices=p.SNIFFING, help="Анализ трафика в клиентских JSON")
    a.add_argument("--key-days", type=int, help="Смена пары REALITY в днях, 0 выключает. Старые профили потребуют обновления")
    a.add_argument("--sid-days", type=int, help="Период смены Short ID в днях, 0 отключает")
    a.add_argument("--plan", action="store_true")
    if install:
        return
    a.add_argument("--subscription-port", type=int, help="Новый HTTPS-порт штатной подписки с сохранением старых ссылок")
    a.add_argument("--rotate-keys", action="store_true", help="Создать новую пару X25519 для REALITY")
    a.add_argument("--rotate-sid", action="store_true", help="Выдать новый Short ID, сохранив прежние")
    a.add_argument("--retire", choices=("ports", "sni", "ids"), help="Отключить прежние значения")
    a.add_argument("--existing", action="store_true", help="Применить указанные клиентские настройки и к выданным профилям")
    a.add_argument("--certificate", choices=("status",), help="Состояние HTTPS подписки")
    a.add_argument("--yes", action="store_true", help="Подтвердить перерыв или изменение выданных профилей")
    a.add_argument("--prepare", type=int, help="Подготовить подтверждение для администратора Telegram")
    a.add_argument("--confirm")
    a.add_argument("--admin", type=int)


def set_flags(c, args):
    for mode in p.MODES:
        key = f"happ_{mode}_flag"
        value = getattr(args, key, None)
        if value is None:
            value = getattr(args, "happ_flag", None)
        if value is not None:
            c[key] = p.happ_flag(value)


def flags(c):
    return {mode: p.happ_flag(c.get(f"happ_{mode}_flag", "")) for mode in p.MODES}


def defaults(c):
    return {k: c.get(k, v) for k, v in p.DEFAULTS.items()}


def rotate(c, now):
    c.setdefault("old_ids", []).append(c["sid"])
    pool = c.setdefault("next_ids", [])
    if not pool:
        pool.extend(secrets.token_hex(8) for _ in range(32))
    c["sid"] = pool.pop()
    if c.get("sid_days"):
        c["sid_due"] = now + c["sid_days"] * 86400


def schedule(c, days, now):
    p.require(0 <= days <= 3650, "Период Short ID от 0 до 3650 дней")
    if days != c.get("sid_days", 0):
        c.update(sid_days=days, sid_due=now + days * 86400 if days else 0)
        if days and not c.get("next_ids"):
            c["next_ids"] = [secrets.token_hex(8) for _ in range(32)]


def key_schedule(c, days, now):
    p.require(0 <= days <= 3650, "Период смены ключей от 0 до 3650 дней")
    if days != c.get("key_days", 0):
        c.update(key_days=days, key_due=now + days * 86400 if days else 0)


def change(old, a, now):
    c = copy.deepcopy(old)
    if getattr(a, "xhttp_port", None) is not None:
        if a.xhttp_port:
            c["xhttp_port"] = a.xhttp_port
        else:
            c.pop("xhttp_port", None)
    for key in ("host", "port", "sni", "base"):
        value = getattr(a, key)
        if value is None:
            continue
        if key in ("sni", "port") and value != c[key]:
            history = "old_sni" if key == "sni" else "old_ports"
            c[history] = [x for x in [c[key], *c.get(history, [])] if x and x != value]
        c[key] = value.rstrip("/") if key == "base" else value
    if not c["port"]:
        c.pop("old_ports", None)
    elif a.port is not None and getattr(a, "xhttp_port", None) in c.get("old_ports", []):
        # Only an explicit assignment of BOTH ports can hand an old TCP port to XHTTP.
        c["old_ports"].remove(a.xhttp_port)
    tls = getattr(a, "xhttp_tls_port", None)
    if tls is not None:
        if tls:
            c["tls_port"] = tls
        else:
            c.pop("tls_port", None)
    selected = getattr(a, "primary", None)
    if selected:
        c["primary"] = selected
    elif p.inputs(old) != p.inputs(c):
        previous = p.primary(old)
        c.pop("primary", None)
        if previous in p.inputs(c) and previous != p.primary(c):
            c["primary"] = previous
    if a.update_hours is not None:
        c["update_hours"] = a.update_hours
    if a.title is not None:
        c["title"] = a.title.strip()
    set_flags(c, a)
    explicit = {k: getattr(a, k) for k in p.DEFAULTS if getattr(a, k) is not None}
    c.update(explicit)
    if a.existing:
        p.require(explicit, "Укажите uTLS или sniffing")
        for user in c["users"].values():
            user.update(explicit)
    if a.key_days is not None:
        key_schedule(c, a.key_days, now)
    if a.sid_days is not None:
        schedule(c, a.sid_days, now)
    if a.rotate_sid:
        rotate(c, now)
    if a.retire:
        c.pop("old_" + a.retire, None)
    p.validate(c)
    p.require(18089 not in p.listeners(c), "TCP 18089 зарезервирован для подписки")
    return c


def summary(c):
    due = c.get("sid_due", 0)
    return dict(**{k: c[k] for k in ("host", "port", "sni", "base", "az", "vpn", "transit", "fake")},
                **defaults(c), titles=p.titles(c), automatic_title=not c.get("title"),
                happ_flags=flags(c), xhttp_port=c.get("xhttp_port", 0), primary=p.primary(c),
                tls_port=c.get("tls_port", 0),
                old_ports=c.get("old_ports", []), old_sni=c.get("old_sni", []),
                sid_label=hashlib.sha256(c["sid"].encode()).hexdigest()[:8],
                old_ids=len(c.get("old_ids", [])), reserve=len(c.get("next_ids", [])),
                update_hours=c.get("update_hours", 6), public_key=c["public"], key_days=c.get("key_days", 0),
                next_keys=time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(c["key_due"])) if c.get("key_due") else "",
                sid_days=c.get("sid_days", 0),
                next_rotation=time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(due)) if due else "",
                clients=sum(p.active(u) for u in c["users"].values()))


def impact(old, c, a):
    notes = []
    restart = (a.rotate_keys or old.get("tls_port") != c.get("tls_port")
               or p.public_ports(old) != p.public_ports(c) or p.server(old) != p.server(c)
               or bool(old["base"]) != bool(c["base"]))
    if restart:
        notes.append("VLESS переподключится. Службы AWG не перезапускаются.")
    if c.get("tls_port") != old.get("tls_port"):
        notes.append("nginx перечитает настройки HTTPS. Сертификат и SNI принадлежат домену подписки.")
        if c.get("tls_port") in p.public_ports(old):
            notes.append("Порт перейдёт от REALITY к обычному TLS. Прежние профили REALITY на этом порту перестанут работать.")
        if old.get("tls_port"):
            notes.append("Старый вход XHTTP TLS отключится. Обновите подписки и файлы.")
    if old.get("xhttp_port") != c.get("xhttp_port"):
        if old.get("xhttp_port"):
            notes.append("Прежний порт XHTTP закроется. Обновите профили XHTTP.")
        if c.get("xhttp_port"):
            notes.append("Проверьте доступность порта XHTTP. UUID и общий лимит сохраняются.")
        else:
            notes.append("Ссылки XHTTP перестанут работать до повторного включения входа.")
    if p.primary(old) != p.primary(c):
        notes.append("Основная выдача перейдёт на " + p.primary(c).upper() + ". Выданные подписки сохраняют свой транспорт.")
    if c["port"] and c.get("xhttp_port") in p.listeners(old):
        notes.append(f"Порт {c['xhttp_port']} перейдёт от TCP Reality к XHTTP. Старые TCP-профили на этом порту "
                     "перестанут работать. Обновите подписки и перевыдайте файлы и ссылки vless://.")
    if old["port"] and not c["port"]:
        notes.append("Закроются все входы TCP Reality, включая прежние порты. Профили и ссылки TCP, "
                     "sing-box и обычный vless:// перестанут работать. Заранее выдайте клиентам XHTTP.")
    elif old["port"] != c["port"]:
        notes.append("Проверьте внешний firewall нового TCP-порта.")
        if old["port"] in p.listeners(c):
            notes.append("Старый порт сохраняется до удаления.")
    if old["sni"] != c["sni"]:
        notes.append("Изменится TLS-цель REALITY. Старое имя остаётся разрешённым до удаления. Проверьте оба имени.")
    if old["host"] != c["host"]:
        notes.append("Обновите профили. Прежний адрес должен оставаться доступным для старых копий.")
    if old["base"] and old["base"] != c["base"]:
        notes.append("Потребуется выдать новые ссылки подписки. Веб-сервер отдельно.")
    if a.rotate_keys or a.key_days:
        notes.append("Смена пары REALITY отключит все старые профили на этом сервере. "
                     "UUID и адреса подписок сохранятся. Обновите подписки через ↻, заново выдайте JSON и QR. "
                     "Проверьте доступность подписки без VPN.")
        if a.key_days:
            notes.append("При каждой плановой смене VLESS переподключится. До обновления клиенты потеряют доступ.")
    if a.retire:
        notes.append("Старые профили с удалёнными значениями перестанут подключаться. Сначала обновите их.")
    if a.update_hours is not None:
        notes.append("Интервал вступит в силу при следующем обновлении подписки. Телефон может отложить фоновое обновление.")
    if a.title is not None:
        notes.append("Название обновится при загрузке подписки, если приложение принимает заголовок Profile-Title. Ссылки сохраняются.")
    if flags(old) != flags(c):
        notes.append("Обновите подписку в Happ для смены значков. Адреса и маршруты остаются прежними.")
    if a.rotate_sid:
        notes.append("Новый Short ID попадёт в выдачу. Прежние ID сохраняются до явного удаления.")
    if c.get("sid_days") and a.sid_days:
        notes.append("При пополнении запаса из 32 ID VLESS переподключится. Старые ID не отзываются автоматически.")
    if any(getattr(a, k) is not None for k in p.DEFAULTS):
        notes.append("Обновите подписки и заново импортируйте файлы для применения к существующим клиентам."
                     if a.existing else "Параметры профилей применятся только к новым клиентам.")
    if a.sniffing:
        notes.append("Android сохраняет восстановление домена FakeDNS. Обычная ссылка VLESS не передаёт sniffing.")
    if old["port"] != c["port"] or old["sni"] != c["sni"] or a.rotate_sid:
        notes.append("Обновите подписки и файлы перед отключением прежних значений.")
    confirm = restart or bool(a.key_days) or a.existing or bool(a.retire) or old["host"] != c["host"] or (
        old["base"] and old["base"] != c["base"])
    return dict(restart=restart, confirm=bool(confirm), notes=notes)


def check_sni(name, previous=()):
    """Check the new target, then probe retained names on the same address."""
    p.hostname(name)
    p.require(not name.replace(".", "").isdigit(), "Для SNI нужно доменное имя")
    ctx = ssl.create_default_context()
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.set_alpn_protocols(["h2"])
    ctx.set_ecdh_curve("X25519")

    def probe(address, sni, timeout):
        try:
            with socket.create_connection((address, 443), timeout=timeout) as raw:
                with ctx.wrap_socket(raw, server_hostname=sni) as tls:
                    p.require(tls.selected_alpn_protocol() == "h2",
                              f"Цель {name} не согласовала HTTP/2 для SNI {sni}")
        except ssl.SSLCertVerificationError as exc:
            raise ValueError(f"Сертификат цели {name} не прошёл проверку для {sni}: {exc.verify_message}") from exc
        except ssl.SSLError as exc:
            raise ValueError(f"Не удалось согласовать TLS 1.3, X25519 и HTTP/2 с {name} для {sni}: {exc.reason}") from exc
        except OSError as exc:
            raise ValueError(f"Цель REALITY {name}:443 недоступна для {sni}") from exc

    # The VLESS namespace uses IPv4. Do not accept a successful IPv6-only probe.
    try:
        addresses = socket.getaddrinfo(name, 443, socket.AF_INET, socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise ValueError(f"Не удалось получить IPv4 цели REALITY {name}") from exc
    address = addresses[0][4][0]
    probe(address, name, 6)
    warnings = []
    deadline = time.monotonic() + 6
    for old in previous:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            warnings.append("Не все прежние SNI удалось проверить за отведённое время.")
            break
        try:
            probe(address, old, remaining)
        except ValueError as exc:
            warnings.append(f"{exc}. Проверьте старые профили перед переходом.")
    return dict(target=name, address=address, tls="TLS 1.3", alpn="h2", group="X25519", warnings=warnings)


def certificate(c):
    base = c["base"]
    domain = urlsplit(base).hostname if base else None
    managed = bool(domain and MANAGED.is_file() and MANAGED.read_text().strip() == base)
    info = dict(managed=managed, domain=domain or "", expires="", automatic=False)
    if managed:
        p.hostname(domain)
        cert = Path("/etc/letsencrypt/live") / domain / "cert.pem"
        if cert.is_file():
            info["expires"] = subprocess.check_output(
                ["openssl", "x509", "-in", str(cert), "-noout", "-enddate"], text=True, timeout=5
            ).strip().removeprefix("notAfter=")
        info["automatic"] = all(subprocess.run(["systemctl", op, "--quiet", "certbot.timer"],
                                               timeout=5).returncode == 0 for op in ("is-active", "is-enabled"))
    return info
