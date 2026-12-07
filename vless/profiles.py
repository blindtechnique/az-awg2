"""Pure Xray configuration builders. Never read AWG client keys."""
import ipaddress as ip
import base64
import hmac
import subprocess
import re
import secrets
import time
import uuid
from urllib.parse import quote, urlencode, urlsplit

FLOW = "xtls-rprx-vision"
# Xray removes this client-only suffix on the wire. Plain Vision rejects UDP/443.
CLIENT_FLOW = FLOW + "-udp443"
FINGERPRINTS = ("chrome", "firefox", "safari", "ios", "android", "edge")
SNIFFING = ("auto", "on", "route", "off")
DEFAULTS = dict(fingerprint="chrome", happ_fingerprint="firefox", sniffing="auto")
INBOUND = "clients"
XHTTP = "clients-xhttp"
TLS = "clients-tls"
XHTTP_TARGETS = ("happ", "happ-az", "v2rayng", "v2rayng-tun")
PAGE_KEYS = ("page-az", "page-both", "page-vpn")
XHTTP_LINKS = tuple(prefix + t for prefix in ("xhttp-", "tls-")
                    for t in (*XHTTP_TARGETS, "v2rayng-both", "v2rayng-vpn"))
MODES = ("az", "vpn")
NAME = r"[A-Za-z0-9_-]{1,32}"


def require(ok, msg):
    if not ok:
        raise ValueError(msg)


def hostname(s):
    require(len(s) <= 253 and all(re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?", x)
                                  for x in s.split(".")), "Некорректный адрес или SNI")
    return s


def happ_flag(value):
    require(isinstance(value, str), "Нужен код страны или флаг")
    value = value.strip()
    if value in ("", "-"):
        return ""
    if re.fullmatch("[A-Za-z]{2}", value):
        return "".join(chr(0x1F1E6 + ord(ch) - ord("A")) for ch in value.upper())
    require(len(value) == 2 and all(0x1F1E6 <= ord(ch) <= 0x1F1FF for ch in value),
            "Введите две латинские буквы, например CZ, или эмодзи флага")
    return value


def happ_name(name, flag=""):
    return (happ_flag(flag) + " " + name).strip()


def transports(u):
    defaults = dict(happ=[u.get("happ_fingerprint", "firefox"), False],
                    v2rayng=[u.get("fingerprint", "chrome"), False],
                    singbox=["safari", True], vpn=[u.get("happ_fingerprint", "firefox"), False])
    overrides = u.get("transport", {})
    require(isinstance(overrides, dict), "Некорректные настройки подключения")
    for key, pair in overrides.items():
        require(key in defaults and isinstance(pair, list) and len(pair) == 2 and pair[0] in FINGERPRINTS
                and type(pair[1]) is bool and not (key == "vpn" and pair[1]), "Неверные uTLS или разбиение TLS")
        defaults[key] = pair
    return defaults


def titles(c, *, xhttp=False, tls=False):
    name = c.get("title") or urlsplit(c.get("base", "")).hostname or c["host"]

    def fit(suffix):
        limit = 25 - len(suffix)
        return (name if len(name) <= limit else name[:limit-1].rstrip() + "…") + suffix

    suffix = " · TLS" if tls else " · XHTTP" if xhttp else ""
    return dict(az=fit(suffix), both=fit(" + VPN" + suffix), vpn=fit(" · VPN" + suffix))


def listeners(c):
    return ([c["port"]] if c["port"] else []) + c.get("old_ports", [])


def primary(c):
    return c.get("primary", next(iter(inputs(c)), ""))


def inputs(c):
    return {k: v for k, v in (("tcp", c["port"]), ("xhttp", c.get("xhttp_port")), ("tls", c.get("tls_port"))) if v}


def public_ports(c):
    port = c.get("xhttp_port", 0)
    require(type(c["port"]) is int and 0 <= c["port"] <= 65535 and c["port"] != 18089,
            "Некорректный TCP-порт")
    require(c["port"] or not c.get("old_ports"), "Отключите прежние порты TCP Reality")
    require(primary(c) in inputs(c),
            "Включите хотя бы один вход и выберите действующий основной транспорт")
    require(type(port) is int and 0 <= port <= 65535 and port != 18089
            and port not in listeners(c), "Для XHTTP нужен отдельный свободный TCP-порт, 0 отключает")
    ports = listeners(c) + ([port] if port else [])
    tls = c.get("tls_port", 0)
    require(type(tls) is int and 0 <= tls <= 65535 and tls not in (80, 18089)
            and tls not in ports, "Проверьте порт XHTTP TLS")
    if tls:
        require(urlsplit(c.get("base", "")).hostname, "Для XHTTP TLS нужна штатная HTTPS-подписка")
    return ports


def backends(c):
    mapping = {"tcp": (INBOUND, 14443), "xhttp": (XHTTP, 14444), "tls": (TLS, 14445)}
    return dict(mapping[key] for key in inputs(c))


def short_ids(c):
    return sorted([c["sid"], *c.get("old_ids", []), *c.get("next_ids", [])])


def sniff(mode, fake=False):
    if mode == "auto" and not fake:
        return None
    if mode == "off":
        return (dict(enabled=True, destOverride=["fakedns"], metadataOnly=True, routeOnly=False)
                if fake else dict(enabled=False))
    return dict(enabled=True, destOverride=(["fakedns"] if fake else []) + ["http", "tls", "quic"],
                routeOnly=mode == "route")


def validate(c):
    require(c["version"] == 1, "Неизвестный формат состояния")
    hours = c.get("update_hours", 6)
    require(type(hours) is int and 1 <= hours <= 8760, "Интервал обновления от 1 до 8760 часов")
    for mode in MODES:
        happ_flag(c.get(f"happ_{mode}_flag", ""))
    title = c.get("title", "")
    require(isinstance(title, str) and len(title) <= 25 and (not title or title.isprintable())
            and title == title.strip(), "Название подписки должно занимать до 25 печатных символов")
    hostname(c["host"])
    hostname(c["sni"])
    if c["base"]:
        u = urlsplit(c["base"])
        require(u.scheme == "https" and u.hostname and not u.username and not u.password
                and not u.query and not u.fragment and re.fullmatch(r"[/a-zA-Z0-9_-]*", u.path)
                and u.port != 0, "Нужен HTTPS URL подписки без параметров")
        hostname(u.hostname)
    for k in ("private", "public"):
        require(re.fullmatch(r"[\w-]{43}", c[k], re.ASCII), "Некорректный ключ Reality")
    ports = public_ports(c)
    require(all(type(n) is int and 1 <= n <= 65535 for n in ports) and len(set(ports)) == len(ports),
            "Некорректные порты VLESS")
    names = [c["sni"], *c.get("old_sni", [])]
    require(len(set(map(hostname, names))) == len(names), "Повтор SNI")
    ids_all = short_ids(c)
    require(all(re.fullmatch("[a-f0-9]{16}", x) for x in ids_all) and len(set(ids_all)) == len(ids_all),
            "Некорректный или повторный Short ID")
    days, due = c.get("sid_days", 0), c.get("sid_due", 0)
    require(type(days) is int and 0 <= days <= 3650 and type(due) is int and due >= 0
            and bool(days) == bool(due), "Некорректное расписание Short ID")
    for options in (c, *c["users"].values()):
        require(options.get("fingerprint", "chrome") in FINGERPRINTS
                and options.get("happ_fingerprint", "chrome") in FINGERPRINTS
                and options.get("sniffing", "auto") in SNIFFING, "Некорректные параметры профиля")
    # RFC 8410 PKCS#8 X25519. Only the public SPKI leaves OpenSSL on stdout.
    secret = base64.urlsafe_b64decode(c["private"] + "=")
    result = subprocess.run(["openssl", "pkey", "-inform", "DER", "-pubout", "-outform", "DER"],
                            input=bytes.fromhex("302e020100300506032b656e04220420") + secret,
                            capture_output=True, timeout=5)
    public = base64.urlsafe_b64encode(result.stdout[-32:]).decode().rstrip("=")
    require(result.returncode == 0 and len(result.stdout) == 44 and hmac.compare_digest(public, c["public"]),
            "Ключи Reality не образуют пару")
    days, due = c.get("key_days", 0), c.get("key_due", 0)
    require(type(days) is int and 0 <= days <= 3650 and type(due) is int and due >= 0
            and bool(days) == bool(due), "Некорректное расписание ключей REALITY")
    if "subscription_key" in c:
        require(re.fullmatch("[a-f0-9]{64}", c["subscription_key"]), "Некорректный ключ подписок")
    ids, tokens, saved_links = set(), set(), set()
    for name, user in c["users"].items():
        require(re.fullmatch(NAME, name) and type(user["expires"]) is int
                and re.fullmatch("[a-f0-9]{64}", user["token"]), "Некорректный клиент")
        require(user["token"] not in tokens, "Повтор токена")
        tokens.add(user["token"])
        transports(user)
        if "quota" in user:
            q = user["quota"]
            require(isinstance(q, dict) and type(q.get("limit")) is int and q["limit"] > 0
                    and isinstance(q.get("raw"), list) and len(q["raw"]) == 4
                    and all(type(v) is int and v >= 0 for v in [q.get("up"), q.get("down"), *q["raw"]])
                    and re.fullmatch("[0-9a-f]{32}", q.get("run", "")), "Повреждён счётчик лимита VLESS")
        # Older key rotations saved a NekoBox digest. Accept it on disk only.
        for target, digest in user.get("legacy_links", {}).items():
            require(target in ("happ", "happ-az", "v2rayng", "v2rayng-tun", "nekobox", "singbox", "vpn",
                               *XHTTP_LINKS, *PAGE_KEYS)
                    and re.fullmatch("[a-f0-9]{64}", digest) and digest not in saved_links,
                    "Некорректный сохранённый адрес подписки")
            saved_links.add(digest)
        for mode in MODES:
            uid = user[mode]
            require(str(uuid.UUID(uid)) == uid and uid not in ids, "Повтор UUID")
            ids.add(uid)


def new_user(days=0):
    require(0 <= days <= 36500, "Срок от 0 до 36500 дней")
    return dict(az=str(uuid.uuid4()), vpn=str(uuid.uuid4()), token=secrets.token_hex(32),
                happ_fingerprint="firefox",
                expires=int(time.time()) + days * 86400 if days else 0)


def status(u):
    q = u.get("quota", {})
    up, down, limit = (q.get(k, 0) for k in ("up", "down", "limit"))
    return dict(expires=u["expires"], expired=bool(u["expires"] and u["expires"] <= time.time()),
                limit=limit, up=up, down=down, exhausted=bool(limit and up + down >= limit))


def active(u):
    info = status(u)
    return not (info["expired"] or info["exhausted"])


def routes(text, fake):
    nets = []
    for field in text.replace(",", " ").split():
        net = ip.IPv4Network(field, strict=False)
        require(net.prefixlen > 0, "Обнаружен маршрут по умолчанию в списке AZ")
        nets.append(str(net))
    require(fake in nets, "Список маршрутов не содержит активный Fake IP")
    return list(dict.fromkeys(nets))


def addr(c, mode, n=2):
    return str(ip.IPv4Network(c[mode])[n])


def rule(tag, **match):
    return dict(type="field", outboundTag=tag, **match)


def reality(c, server=False):
    settings = (dict(target=c["sni"] + ":443", serverNames=[c["sni"], *c.get("old_sni", [])],
                     privateKey=c["private"], shortIds=short_ids(c)) if server else
                dict(serverName=c["sni"], password=c["public"], shortId=c["sid"], fingerprint="chrome"))
    return dict(network="tcp", security="reality", realitySettings=settings)


def az_dns(address):
    # A cold client query includes Reality setup. The server may need its own
    # lookup when AntiZapret does not cache the answer. Keep both bounded.
    return dict(servers=[dict(address=address, timeoutMs=10000)], tag="resolver", queryStrategy="UseIPv4")


def xhttp_stream(stream, *, client=False):
    settings = dict(path="/az-stream/", mode="stream-up")
    if client:
        settings["extra"] = dict(xmux=dict(maxConnections="1-2"))
    stream.update(network="xhttp", xhttpSettings=settings)
    return stream


def xhttp_profile(profile, port, tls_host=None):
    """Convert a newly built client only. Never modify the shared TCP template."""
    require(port, "XHTTP выключен")
    proxy = profile["outbounds"][0]
    endpoint, = proxy["settings"]["vnext"]
    endpoint["port"] = port
    endpoint["users"][0].pop("flow", None)
    xhttp_stream(proxy["streamSettings"], client=True)
    if tls_host:
        endpoint["address"] = tls_host
        stream = proxy["streamSettings"]
        fp = stream.pop("realitySettings")["fingerprint"]
        stream.update(security="tls", tlsSettings=dict(serverName=tls_host, fingerprint=fp, alpn=["h2"]))
    return profile


def server(c):
    clients, rules = [], [rule("az-dns", inboundTag=["resolver"])]
    # Xray 26 blocks private and benchmarking destinations by default for
    # remote users. Only the actual AZ pool and its DNS need exceptions.
    allow_dns = dict(action="allow", ip=[addr(c, "az", 1) + "/32"], port=53)
    for mode in MODES:
        # The authenticated email is assigned by the server. Keep routing
        # independent of membership, including when the last user leaves.
        rules.append(rule(mode, inboundTag=list(backends(c)), user=["regexp:^" + NAME + "@" + mode + "$"]))
        for name, u in c["users"].items():
            if active(u):
                clients.append(dict(id=u[mode], email=name + "@" + mode, flow=FLOW))
    inbounds = []
    for tag, port in backends(c).items():
        stream = reality(c, True)
        users = clients
        if tag in (XHTTP, TLS):
            stream = xhttp_stream(stream if tag == XHTTP else {"security": "none"})
            users = [dict(id=u["id"], email=u["email"]) for u in clients]
        inbounds.append(dict(tag=tag, listen=addr(c, "transit"), port=port, protocol="vless",
                             settings=dict(clients=users, decryption="none"), streamSettings=stream))
    # The DNS outbound must not recursively invoke the built-in resolver.
    # Access records include the client identity and destination. The stats API
    # uses independent counters and does not need a request log.
    return dict(log=dict(access="none", loglevel="warning"), stats={},
                policy=dict(levels={"0": dict(statsUserUplink=True, statsUserDownlink=True)}),
                api=dict(tag="api", listen="127.0.0.1:10085", services=["StatsService", "HandlerService"]),
                dns=az_dns(addr(c, "az", 1)),
                inbounds=inbounds,
                outbounds=[dict(protocol="blackhole", tag="deny"),
                           dict(protocol="freedom", tag="az-dns", sendThrough=addr(c, "az"),
                                settings=dict(finalRules=[allow_dns])),
                           dict(protocol="freedom", tag="az", sendThrough=addr(c, "az"),
                                streamSettings=dict(sockopt=dict(domainStrategy="ForceIPv4")),
                                settings=dict(finalRules=[allow_dns, dict(action="allow", ip=[c["fake"]])])),
                           dict(protocol="freedom", tag="vpn", sendThrough=addr(c, "vpn"))],
                routing=dict(rules=rules))


def client(c, u, mode, nets):
    proxy = dict(protocol="vless", tag="proxy", streamSettings=reality(c),
                 settings=dict(vnext=[dict(address=c["host"], port=c["port"] or c.get("xhttp_port") or c["tls_port"],
                                           users=[dict(id=u[mode], encryption="none", flow=CLIENT_FLOW)])]))
    cfg = dict(log=dict(loglevel="warning"),
               inbounds=[dict(listen="127.0.0.1", port=10808, protocol="socks", settings=dict(udp=True))],
               outbounds=[proxy])
    proxy["streamSettings"]["realitySettings"]["fingerprint"] = u.get("fingerprint", "chrome")
    analysis = sniff(u.get("sniffing", "auto"))
    if analysis is not None:
        cfg["inbounds"][0]["sniffing"] = analysis
    if mode == "az":
        dns = addr(c, "az", 1)
        cfg["dns"] = az_dns(dns)
        cfg["outbounds"] += [dict(protocol="freedom", tag="direct",
                                 streamSettings=dict(sockopt=dict(domainStrategy="ForceIPv4")),
                                 settings=dict(finalRules=[dict(action="block", ip=[c["fake"]])])),
                             dict(protocol="blackhole", tag="deny")]
        cfg["routing"] = dict(domainStrategy="IPOnDemand", rules=[
            rule("proxy", inboundTag=["resolver"]), rule("proxy", ip=[dns + "/32"] + nets),
            rule("direct", ip=["0.0.0.0/0"]), rule("deny", network="tcp,udp")])
    return cfg


def link(c, u, name=None):
    q = urlencode(dict(type="tcp", security="reality", flow=FLOW, fp=transports(u)["vpn"][0],
                       pbk=c["public"], sni=c["sni"], sid=c["sid"], encryption="none"))
    label = happ_name("VPN (full)" if name is None else "VPN-" + name, c.get("happ_vpn_flag", ""))
    return f"vless://{u['vpn']}@{c['host']}:{c['port']}?{q}#" + quote(label, safe="")
