"""Only the azvl namespace, its veth and its own nft table belong to this module."""
import ipaddress as ip
import json
from pathlib import Path
import re
import secrets
import subprocess

from profiles import addr, require, routes

NS = "az-vless"
DEV = "azvl-host"
PEER = "azvl-peer"
OWNER = Path("/run/az-vless.owner")
IPS = Path("/etc/wireguard/ips")
SERVICES = Path("/etc/amnezia/amneziawg/services.env")
PRIVATE = "0.0.0.0/8,10.0.0.0/8,100.64.0.0/10,127.0.0.0/8,169.254.0.0/16,172.16.0.0/12,192.168.0.0/16,198.18.0.0/15,224.0.0.0/3"


def run(*args, data=None):
    p = subprocess.run(args, input=data, capture_output=True, text=True, timeout=30)
    if p.returncode:
        raise ValueError(f"Ошибка {Path(args[0]).name} {args[1]} (код {p.returncode})")
    return p.stdout


def mapping(text):
    pairs = re.findall(r"ip saddr ([\d.]+)/15 ip daddr ([\d.]+/15) dnat (?:ip )?to ip daddr map @mapping", text)
    require(len(pairs) == 1 and pairs[0][0] in ("10.28.0.0", "172.28.0.0"),
            "Нужен штатный nft mapping_hook AntiZapret. Сеть не изменена")
    src, fake = pairs[0]
    return src.split(".")[0], str(ip.IPv4Network(fake))


def allocate(prefix, used, mode):
    second = 29 if mode == "az" else 28
    for i in range(240, 15, -1):
        net = ip.IPv4Network(f"{prefix}.{second}.{i}.0/24")
        if not any(net.overlaps(other) for other in used):
            return str(net)
    raise ValueError("Нет свободной подсети VLESS")


def redirected(text, port):
    # Common iptables-save and nft redirect/dnat spellings, including ranges.
    for line in text.splitlines():
        if not re.search(r"\b(?:dnat|redirect)\b", line, re.I) or re.search(r"\budp\b", line):
            continue
        for group in re.findall(r"(?:--dports?|dport)\s+(\{[^}]*\}|[\d,:-]+)", line):
            for lo, hi in re.findall(r"(\d+)(?:[:-](\d+))?", group):
                if int(lo) <= port <= int(hi or lo):
                    return True
    return False


def discover(c, fresh=False, check_port=False):
    prefix, fake = mapping(run("nft", "list", "chain", "ip", "antizapret", "mapping_hook"))
    nets = routes(IPS.read_text(), fake)
    require(Path("/proc/sys/net/ipv4/ip_forward").read_text().strip() == "1", "Выключен IPv4 forwarding")
    used = []
    for row in json.loads(run("ip", "-j", "-4", "route", "show", "table", "all")):
        dst = row.get("dst", "default")
        if dst != "default" and row.get("dev") != DEV:
            used.append(ip.ip_network(dst, strict=False))
    if SERVICES.exists():
        for subnet in re.findall(r"""(?m)^\w*SUBNET\w*=["']?(\d+\.\d+\.\d+)""", SERVICES.read_text()):
            used.append(ip.IPv4Network(subnet + ".0/24"))
    for mode, second in (("az", 29), ("vpn", 28)):
        if fresh:
            c[mode] = allocate(prefix, used, mode)
        net = ip.IPv4Network(c[mode])
        require(net.prefixlen == 24 and str(net).startswith(f"{prefix}.{second}.")
                and not any(net.overlaps(x) for x in used), "Конфликт подсети " + mode)
    if fresh:
        c["fake"] = fake
    require(c["fake"] == fake, "Изменился Fake IP. Нужна перенастройка VLESS")
    port = c["port"]
    iptables = run("iptables-save", "-t", "nat")
    for proto in ("udp", "tcp"):
        require(any(line.startswith("-A PREROUTING ") and f"-s {prefix}.29.0.0/16 " in line
                    and f"-p {proto} " in line and "--dport 53 " in line
                    and "--to-destination 127.1.1.1" in line for line in iptables.splitlines()),
                "Не найден штатный DNS DNAT AntiZapret для " + proto)
    # Omit potentially large dynamic Fake IP maps during the periodic check.
    nat = iptables + "\n" + run("nft", "--terse", "list", "ruleset")
    require(not redirected(nat, port), f"TCP {port} занят перенаправлением NAT")
    if check_port:
        require(not run("ss", "-H", "-ltn", "sport", "=", f":{port}").strip(), f"TCP {port} занят")
    return nets


def guards(c):
    az, vpn, dns, fake = addr(c, "az"), addr(c, "vpn"), addr(c, "az", 1), c["fake"]
    # A miss in AntiZapret's map must never escape via the default route.
    host = f"""
table inet azvl {{
 chain input {{
  type filter hook input priority -5; policy accept;
  iifname "{DEV}" ct state established,related accept
  iifname "{DEV}" ip saddr {{ {az}, {vpn} }} ip daddr {{ 127.1.1.1, 127.2.2.2 }} meta l4proto {{ tcp, udp }} th dport 53 accept
  iifname "{DEV}" drop
 }}
 chain forward {{
  type filter hook forward priority -5; policy accept;
  oifname "{DEV}" ct state established,related accept
  oifname "{DEV}" drop
  iifname "{DEV}" ip saddr != {{ {az}, {vpn} }} drop
  iifname "{DEV}" ip daddr {fake} drop
  iifname "{DEV}" ip daddr {{ {PRIVATE} }} drop
 }}
}}
"""
    inner = f"""
table inet azvl {{
 chain output {{
  type filter hook output priority 0; policy accept;
  ct state established,related accept
  meta nfproto ipv6 reject
  oifname "lo" meta skuid 0 accept
  ip daddr {dns} meta l4proto {{ tcp, udp }} th dport 53 accept
  ip daddr {fake} accept
  ip daddr {{ {PRIVATE} }} reject
 }}
}}
"""
    return host, inner


def present():
    ns = NS in [s.split()[0] for s in run("ip", "netns", "list").splitlines() if s]
    dev = any(r["ifname"] == DEV for r in json.loads(run("ip", "-j", "link")))
    table = "table inet azvl" in run("nft", "list", "tables").splitlines()
    return ns, dev, table


def owned():
    """Never adopt/delete a replacement interface, namespace or firewall table."""
    ns, dev, table = present()
    owner = json.loads(OWNER.read_text())
    if ns:
        require(Path("/run/netns", NS).stat().st_ino == owner.get("inode"), "Чужой namespace")
    if dev:
        link = json.loads(run("ip", "-j", "link", "show", DEV))[0]
        require(link.get("ifalias") == owner["tag"], "Чужой veth")
    if table:
        require('comment "' + owner["tag"] + '"' in run("nft", "list", "table", "inet", "azvl"),
                "Чужая таблица nft")
    return ns, dev, table


def healthy():
    if not OWNER.exists() or not all(owned()):
        return False
    owner = json.loads(OWNER.read_text())
    return (owner.get("rules") == run("nft", "list", "table", "inet", "azvl")
            and owner.get("inner") == run("ip", "netns", "exec", NS, "nft", "list", "table", "inet", "azvl"))


def down():
    if not OWNER.exists():
        return
    ns, dev, table = owned()
    if dev:
        run("ip", "link", "del", DEV)
    if ns:
        run("ip", "netns", "del", NS)
    if table:
        run("nft", "delete", "table", "inet", "azvl")
    OWNER.unlink()


def up(c):
    discover(c)
    require(not any(present()) and not OWNER.exists(), "Заняты ресурсы az-vless")
    host, inner = guards(c)
    ns = ("ip", "netns", "exec", NS)
    owner = {"tag": "azvl-" + secrets.token_hex(12)}
    host = host.replace("table inet azvl {", 'table inet azvl {\n comment "' + owner["tag"] + '";')
    with OWNER.open("x") as f:
        json.dump(owner, f)
    try:
        run("ip", "netns", "add", NS)
        owner["inode"] = Path("/run/netns", NS).stat().st_ino
        OWNER.write_text(json.dumps(owner))
        run("ip", "link", "add", DEV, "type", "veth", "peer", "name", PEER, "netns", NS)
        run("ip", "link", "set", DEV, "alias", owner["tag"])
        run("nft", "-f", "-", data=host)
        run(*ns, "nft", "-f", "-", data=inner)
        for mode in ("az", "vpn"):
            run("ip", "addr", "add", addr(c, mode, 1) + "/24", "dev", DEV)
            run(*ns, "ip", "addr", "add", addr(c, mode) + "/24", "dev", PEER)
        local = Path("/proc/sys/net/ipv4/conf", DEV, "route_localnet")
        if local.read_text().strip() != "1":
            local.write_text("1\n")
        run("ip", "link", "set", DEV, "up")
        for dev in ("lo", PEER):
            run(*ns, "ip", "link", "set", dev, "up")
        run(*ns, "ip", "route", "add", "default", "via", addr(c, "vpn", 1), "src", addr(c, "vpn"))
        owner["rules"] = run("nft", "list", "table", "inet", "azvl")
        owner["inner"] = run(*ns, "nft", "list", "table", "inet", "azvl")
        OWNER.write_text(json.dumps(owner))
        require(healthy(), "Не удалось проверить изоляцию VLESS")
    except BaseException:
        down()
        raise
