"""Opt-in Android AZ export. Also runs offline against an existing classic AZ JSON."""
import argparse
import copy
import ipaddress
import json
import os
from pathlib import Path

import profiles as p

TARGETS = ("v2rayng", "happ", "v2rayng-tun")


class PoolConflict(ValueError):
    pass


def happ_inbounds(cfg):
    # Keep both local entry points available to the tunnel and HTTP clients.
    # Never expose an unauthenticated listener to the LAN.
    socks = cfg["inbounds"][0]
    socks["tag"] = "socks"
    http = dict(tag="http", protocol="http", listen="127.0.0.1", port=10809, settings={})
    if "sniffing" in socks:
        http["sniffing"] = copy.deepcopy(socks["sniffing"])
    cfg["inbounds"].append(http)


def happ_vpn(classic, flag=""):
    cfg = copy.deepcopy(classic)
    cfg["remarks"] = p.happ_name("VPN (full)", flag)
    happ_inbounds(cfg)
    return cfg


def local_pool(routes, host):
    # Both ranges enter v2rayNG 2.4.5's VPN even with LAN bypass. Never reuse
    # a server mapping or shadow a literal endpoint. The second is reserved.
    occupied = [ipaddress.ip_network(r) for r in routes]
    try:
        occupied.append(ipaddress.ip_network(host))
    except ValueError:  # hostname
        pass
    for cidr in ("198.18.0.0/15", "240.18.0.0/15"):
        if not any(ipaddress.ip_network(cidr).overlaps(n) for n in occupied):
            return cidr
    raise PoolConflict("Оба пула Android FakeDNS пересекаются с маршрутами или адресом сервера")


def android(classic, target, flag=""):
    p.require(target in TARGETS, "Неизвестный клиент Android")
    cfg = copy.deepcopy(classic)
    # Only transform our unedited AZ export. Reject VPN, bundles, custom rules
    # and an already transformed file instead of silently changing their policy.
    try:
        proxy, direct, _ = cfg["outbounds"]
        endpoint, = proxy["settings"]["vnext"]
        user, = endpoint["users"]
        reality = proxy["streamSettings"]["realitySettings"]
        dns = cfg["dns"]["servers"][0]["address"]
        fake, = direct["settings"]["finalRules"][0]["ip"]
        routes = cfg["routing"]["rules"][1]["ip"]
        c = dict(host=endpoint["address"], port=endpoint["port"], sni=reality["serverName"],
                 public=reality["password"], sid=reality["shortId"], fake=fake,
                 az=str(ipaddress.ip_network(dns + "/24", strict=False)))
        mode = next((m for m in p.SNIFFING if p.sniff(m) == cfg["inbounds"][0].get("sniffing")), None)
        p.require(mode and reality["fingerprint"] in p.FINGERPRINTS, "Неизвестные параметры клиента")
        expected = p.client(c, dict(az=user["id"], fingerprint=reality["fingerprint"], sniffing=mode), "az", routes[1:])
        p.require(cfg == expected and fake in routes, "Нужен исходный JSON AntiZapret из export")
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        raise ValueError("Нужен исходный JSON AntiZapret из export") from exc

    pool = local_pool(routes, c["host"])
    cfg["remarks"] = p.happ_name("AntiZapret", flag) if target == "happ" else "AntiZapret"
    sniff = p.sniff(mode, fake=True)
    cfg["inbounds"][0].update(tag="socks", sniffing=sniff)
    if target == "happ":
        happ_inbounds(cfg)
    if target == "v2rayng-tun":
        # With native TUN v2rayNG would otherwise append its own template
        # without fakedns destination recovery. HEV (default) and Happ use SOCKS.
        cfg["inbounds"].append(dict(tag="tun", protocol="tun",
                                    settings=dict(name="xray0", MTU=1500), sniffing=sniff))

    # Xray DNS outbound permits FakeDNS for app queries. Router and socket
    # lookups skip FakeDNS and ask the original AZ resolver over VLESS.
    cfg["fakedns"] = [{"ipPool": pool, "poolSize": 32768}]
    cfg["dns"]["servers"].insert(0, "fakedns")
    cfg["outbounds"].append(dict(protocol="dns", tag="app-dns", settings=dict(rules=[
        dict(action="hijack", qType=1),
        # IPv4 profile. Do not forward AAAA, HTTPS/SVCB hints or unrelated
        # queries to the original public resolver. Return NOERROR/NODATA.
        dict(action="return", rCode=0),
    ])))
    rules = cfg["routing"]["rules"]
    # Keep the internal resolver FIRST to prevent a DNS loop.
    rules[1:1] = [p.rule("app-dns", network="tcp,udp", port=53),
                  p.rule("deny", ip=[pool, "0.0.0.0/32"])]
    direct["settings"]["finalRules"][0]["ip"].extend([pool, "0.0.0.0/32"])
    return cfg


def happ_pair(az, vpn, flag=""):
    """Accept only a matching unmodified full VPN export, never arbitrary files."""
    try:
        expected = dict(log=az["log"], inbounds=[dict(listen="127.0.0.1", port=10808,
                        protocol="socks", settings=dict(udp=True))],
                        outbounds=[copy.deepcopy(az["outbounds"][0])])
        analysis = vpn["inbounds"][0].get("sniffing")
        p.require(any(analysis == p.sniff(mode) and az["inbounds"][0]["sniffing"] == p.sniff(mode, fake=True)
                      for mode in p.SNIFFING), "Разные настройки анализа")
        if analysis is not None:
            expected["inbounds"][0]["sniffing"] = analysis
        users = expected["outbounds"][0]["settings"]["vnext"][0]["users"]
        uid = vpn["outbounds"][0]["settings"]["vnext"][0]["users"][0]["id"]
        p.require(uid and uid != users[0]["id"], "Повтор UUID")
        users[0]["id"] = uid
        # Accept both the original export and the v2rayNG-compatible envelope.
        # Only the empty routing table is equivalent to the original full VPN.
        p.require(vpn == expected or vpn == dict(expected, remarks="VPN (full)", routing={"rules": []}),
                  "Параметры сервера не совпадают")
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        raise ValueError("Нужен исходный VPN JSON того же сервера") from exc
    return [az, happ_vpn(expected, flag)]


def main():
    parser = argparse.ArgumentParser(description="Локальная подготовка экспериментального AZ JSON")
    parser.add_argument("classic", type=Path)
    parser.add_argument("target", choices=TARGETS)
    parser.add_argument("output", type=Path)
    parser.add_argument("--vpn", type=Path, help="Добавить полный VPN в JSON-массив подписки Happ")
    parser.add_argument("--happ-flag", default="", help="Флаг профилей Happ, например CZ или 🇨🇿")
    parser.add_argument("--happ-az-flag", help="Значок AntiZapret")
    parser.add_argument("--happ-vpn-flag", help="Значок VPN (full)")
    args = parser.parse_args()
    if (args.happ_flag or args.happ_az_flag or args.happ_vpn_flag) and args.target != "happ":
        parser.error("Значки доступны только для Happ")
    if args.happ_vpn_flag and not args.vpn:
        parser.error("--happ-vpn-flag требует --vpn")
    if args.vpn and args.target != "happ":
        parser.error("--vpn доступен только для happ")
    try:
        cfg = android(json.loads(args.classic.read_text(encoding="utf-8-sig")), args.target, args.happ_az_flag or args.happ_flag)
        if args.vpn:
            cfg = happ_pair(cfg, json.loads(args.vpn.read_text(encoding="utf-8-sig")), args.happ_vpn_flag or args.happ_flag)
        data = json.dumps(cfg, indent=2) + "\n"
        with open(args.output, "x", encoding="utf-8",
                  opener=lambda path, flags: os.open(path, flags, 0o600)) as f:
            f.write(data)
    except (OSError, ValueError) as exc:
        parser.exit(1, f"Ошибка экспорта: {exc}\n")


if __name__ == "__main__":
    main()
