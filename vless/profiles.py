"""Pure Xray configuration builders. Never read AWG client keys."""
import ipaddress as ip
import base64
import hmac
import subprocess
import re
import secrets
import time
import uuid
from urllib.parse import urlencode, urlsplit

FLOW = "xtls-rprx-vision"
# Xray removes this client-only suffix on the wire. Plain Vision rejects UDP/443.
CLIENT_FLOW = FLOW + "-udp443"
INBOUND = "clients"
MODES = ("az", "vpn")
NAME = r"[A-Za-z0-9_-]{1,32}"


def require(ok, msg):
    if not ok:
        raise ValueError(msg)


def hostname(s):
    require(len(s) <= 253 and all(re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?", x)
                                  for x in s.split(".")), "Некорректный адрес или SNI")
    return s


def validate(c):
    require(c["version"] == 1, "Неизвестный формат состояния")
    hostname(c["host"])
    hostname(c["sni"])
    require(1 <= c["port"] <= 65535, "Некорректный TCP-порт")
    if c["base"]:
        u = urlsplit(c["base"])
        require(u.scheme == "https" and u.hostname and not u.username and not u.password
                and not u.query and not u.fragment and re.fullmatch(r"[/a-zA-Z0-9_-]*", u.path)
                and u.port != 0, "Нужен HTTPS URL подписки без параметров")
        hostname(u.hostname)
    for k in ("private", "public"):
        require(re.fullmatch(r"[\w-]{43}", c[k], re.ASCII), "Некорректный ключ Reality")
    require(re.fullmatch("[a-f0-9]{16}", c["sid"]), "Некорректный shortId")
    # RFC 8410 PKCS#8 X25519. Only the public SPKI leaves OpenSSL on stdout.
    secret = base64.urlsafe_b64decode(c["private"] + "=")
    result = subprocess.run(["openssl", "pkey", "-inform", "DER", "-pubout", "-outform", "DER"],
                            input=bytes.fromhex("302e020100300506032b656e04220420") + secret,
                            capture_output=True, timeout=5)
    public = base64.urlsafe_b64encode(result.stdout[-32:]).decode().rstrip("=")
    require(result.returncode == 0 and len(result.stdout) == 44 and hmac.compare_digest(public, c["public"]),
            "Ключи Reality не образуют пару")
    ids, tokens = set(), set()
    for name, user in c["users"].items():
        require(re.fullmatch(NAME, name) and type(user["expires"]) is int
                and re.fullmatch("[a-f0-9]{64}", user["token"]), "Некорректный клиент")
        require(user.get("happ_fingerprint", "chrome") in ("chrome", "firefox"), "Некорректный TLS-профиль Happ")
        require(user["token"] not in tokens, "Повтор токена")
        tokens.add(user["token"])
        for mode in MODES:
            uid = user[mode]
            require(str(uuid.UUID(uid)) == uid and uid not in ids, "Повтор UUID")
            ids.add(uid)


def new_user(days=0):
    require(0 <= days <= 36500, "Срок от 0 до 36500 дней")
    return dict(az=str(uuid.uuid4()), vpn=str(uuid.uuid4()), token=secrets.token_hex(32),
                happ_fingerprint="firefox",
                expires=int(time.time()) + days * 86400 if days else 0)


def active(u):
    return not u["expires"] or u["expires"] > time.time()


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
    settings = (dict(target=c["sni"] + ":443", serverNames=[c["sni"]],
                     privateKey=c["private"], shortIds=[c["sid"]]) if server else
                dict(serverName=c["sni"], password=c["public"], shortId=c["sid"], fingerprint="chrome"))
    return dict(network="tcp", security="reality", realitySettings=settings)


def az_dns(address):
    # A cold client query includes Reality setup. The server may need its own
    # lookup when AntiZapret does not cache the answer. Keep both bounded.
    return dict(servers=[dict(address=address, timeoutMs=10000)], tag="resolver", queryStrategy="UseIPv4")


def server(c):
    clients, rules = [], [rule("az-dns", inboundTag=["resolver"])]
    # Xray 26 blocks private and benchmarking destinations by default for
    # remote users. Only the actual AZ pool and its DNS need exceptions.
    allow_dns = dict(action="allow", ip=[addr(c, "az", 1) + "/32"], port=53)
    for mode in MODES:
        # The authenticated email is assigned by the server. Keep routing
        # independent of membership, including when the last user leaves.
        rules.append(rule(mode, inboundTag=[INBOUND], user=["regexp:^" + NAME + "@" + mode + "$"]))
        for name, u in c["users"].items():
            if active(u):
                clients.append(dict(id=u[mode], email=name + "@" + mode, flow=FLOW))
    # The DNS outbound must not recursively invoke the built-in resolver.
    return dict(log=dict(loglevel="warning"), stats={},
                policy=dict(levels={"0": dict(statsUserUplink=True, statsUserDownlink=True)}),
                api=dict(tag="api", listen="127.0.0.1:10085", services=["StatsService", "HandlerService"]),
                dns=az_dns(addr(c, "az", 1)),
                inbounds=[dict(tag=INBOUND, listen=addr(c, "transit"), port=14443, protocol="vless",
                               settings=dict(clients=clients, decryption="none"), streamSettings=reality(c, True))],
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
                 settings=dict(vnext=[dict(address=c["host"], port=c["port"],
                                           users=[dict(id=u[mode], encryption="none", flow=CLIENT_FLOW)])]))
    cfg = dict(log=dict(loglevel="warning"),
               inbounds=[dict(listen="127.0.0.1", port=10808, protocol="socks", settings=dict(udp=True))],
               outbounds=[proxy])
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


def link(c, u, name):
    q = urlencode(dict(type="tcp", security="reality", flow=FLOW, fp="chrome",
                       pbk=c["public"], sni=c["sni"], sid=c["sid"], encryption="none"))
    return f"vless://{u['vpn']}@{c['host']}:{c['port']}?{q}#VPN-{name}"
