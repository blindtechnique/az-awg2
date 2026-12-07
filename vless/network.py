"""Only the azvl namespace, its veth and its own nft table belong to this module."""
import ipaddress as ip
import json
from pathlib import Path
import re
import secrets
import subprocess
import hashlib
import os
import fcntl
from contextlib import contextmanager
import tempfile
import ports
import upstream

from profiles import addr, require, routes, public_ports, backends

NS = "az-vless"
DEV = "azvl-host"
PEER = "azvl-peer"
OWNER = Path("/run/az-vless.owner")
IPS = Path("/etc/wireguard/ips")
SERVICES = Path("/etc/amnezia/amneziawg/services.env")
PRIVATE = "0.0.0.0/8,10.0.0.0/8,100.64.0.0/10,127.0.0.0/8,169.254.0.0/16,172.16.0.0/12,192.168.0.0/16,198.18.0.0/15,224.0.0.0/3"


@contextmanager
def allocation_lock():
    with open("/run/antizapret-awg.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def save_owner(owner, phase):
    owner["phase"] = phase
    with tempfile.NamedTemporaryFile(dir=OWNER.parent, delete=False, mode="w") as f:
        json.dump(owner, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, OWNER)


def run(*args, data=None):
    p = subprocess.run(args, input=data, capture_output=True, text=True, timeout=30)
    if p.returncode:
        raise ValueError(f"Ошибка {Path(args[0]).name} {args[1]} (код {p.returncode})")
    return p.stdout


TRANSIT = tuple(map(ip.IPv4Network, ("192.168.240.0/20", "172.31.240.0/20", "10.255.240.0/20")))


def free_blocks(pool, used):
    blocks = [pool]
    for other in ip.collapse_addresses(x for x in used if x.version == 4 and pool.overlaps(x)):
        remaining = []
        for block in blocks:
            if not block.overlaps(other):
                remaining.append(block)
            elif other.subnet_of(block):
                remaining.extend(block.address_exclude(other))
        blocks = remaining
    return sorted(blocks)


def allocate(pool, used, mode):
    # Keep the traditional .240 preference on /16. Smaller pools can use
    # their entire range once routes and reserved AWG networks are excluded.
    blocks = [b for b in free_blocks(pool, used) if b.prefixlen <= 24]
    if pool.prefixlen == 16:
        preferred = ip.IPv4Network((int(pool.network_address) + 240*256, 24))
        for block in reversed(blocks):
            if block.network_address <= preferred.network_address:
                return str(min(preferred, ip.IPv4Network((block.broadcast_address, 24), strict=False)))
    require(blocks, f"Нет свободной /24 для VLESS {mode} в {pool}")
    return str(ip.IPv4Network((blocks[-1].broadcast_address, 24), strict=False))


def awg_networks(text, pools):
    # Disabled AWG interfaces still own their networks. Read only literal
    # values and never execute services.env. A conflicting role is ambiguous.
    for key, value in re.findall(r"""(?m)^[ \t]*(?:export[ \t]+)?(\w*SUBNET\w*)=["']?([0-9.]+(?:/\d+)?)""", text):
        if value.count(".") == 2:
            value += ".0"
        net = ip.IPv4Network(value if "/" in value else value + "/24", strict=False)
        match = re.fullmatch(r"(AZ|VPN)\d*_SUBNET", key)
        if match:
            role = match[1].lower()
            require(net.subnet_of(pools[role]), f"{key} {net} вне обнаруженной сети {role} {pools[role]}")
        yield net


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


def discover(c, fresh=False, check_port=False, report=None, extra_ports=()):
    # Inspect the same snapshot for mapping and NAT collisions. Dynamic entries
    # are owned by AntiZapret and never become part of our configuration.
    items = json.loads(run("nft", "-j", "-n", "--terse", "list", "ruleset"))["nftables"]
    iptables = run("iptables-save", "-t", "nat")
    backend, source, fake, verified = upstream.detect(items, iptables)
    pools = upstream.client_pools(source, ip.IPv4Network(fake), iptables)
    nets = routes(IPS.read_text(), fake)
    require(Path("/proc/sys/net/ipv4/ip_forward").read_text().strip() == "1", "Выключен IPv4 forwarding")
    used = []
    for row in json.loads(run("ip", "-j", "-4", "route", "show", "table", "all")):
        dst = row.get("dst", "default")
        if dst != "default" and row.get("dev") != DEV:
            used.append(ip.ip_network(dst, strict=False))
    if SERVICES.exists():
        for reserved in awg_networks(SERVICES.read_text(), pools):
            require(not reserved.overlaps(ip.IPv4Network(fake)), f"Пересечение AWG {reserved} с Fake IP {fake}")
            used.append(reserved)
    occupied = used + [ip.IPv4Network(s) for s in nets]
    for mode, pool in pools.items():
        if fresh:
            c[mode] = allocate(pool, occupied, mode)
        net = ip.IPv4Network(c[mode])
        require(net.prefixlen == 24 and net.subnet_of(pool)
                and not any(net.overlaps(x) for x in occupied),
                f"Конфликт сети VLESS {mode} {net} или изменение пула {pool}. Автоматическая замена отключена")
    if fresh:
        c["fake"] = fake
    require(c["fake"] == fake, "Изменился Fake IP. Нужна перенастройка VLESS")
    occupied.extend([source, *pools.values()])
    if "transit" not in c:
        candidate = next((ip.IPv4Network((b.network_address, 30)) for pool in TRANSIT
                          for b in free_blocks(pool, occupied) if b.prefixlen <= 30), None)
        require(candidate, "Нет свободной транзитной /30")
        c["transit"] = str(candidate)
    transit = ip.IPv4Network(c["transit"])
    require(transit.prefixlen == 30 and any(transit.subnet_of(pool) for pool in TRANSIT) and
            not any(transit.overlaps(s) for s in occupied), "Занята транзитная сеть VLESS")
    # Omit potentially large dynamic Fake IP maps during the periodic check.
    for port in [*public_ports(c), *extra_ports]:
        require(not redirected(iptables, port), f"TCP {port} занят перенаправлением NAT")
        ports.check(run, port, items, verified)
        if check_port is True or (check_port and port in check_port):
            require(not run("ss", "-H", "-ltn", "sport", "=", f":{port}").strip(), f"TCP {port} занят")
    if report is not None:
        report.update(backend=backend, source_pool=str(source), pools={k: str(v) for k, v in pools.items()},
                      warp=upstream.warp(run, c, items, iptables))
    return nets


def guards(c):
    az, vpn, dns, fake = addr(c, "az"), addr(c, "vpn"), addr(c, "az", 1), c["fake"]
    gateway, backend = addr(c, "transit", 1), addr(c, "transit")
    ports = ", ".join(map(str, backends(c).values()))
    if len(backends(c)) > 1:
        ports = "{ " + ports + " }"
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
 chain input {{
  type filter hook input priority 0; policy drop;
  ct state established,related accept
  iifname "lo" accept
  iifname "{PEER}" ip saddr {gateway} ip daddr {backend} tcp dport {ports} accept
 }}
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
    # Independent post-DNAT check, before the local/forward decision. Survives
    # loss of the primary table. DNS exceptions must have been DNS before NAT.
    fence = f"""
table ip azvl_fence {{
 chain translated {{
  type filter hook prerouting priority -40; policy accept;
  iifname != "{DEV}" return
  ip saddr {backend} ip daddr {gateway} tcp sport {ports} ct state established accept
  ip saddr != {{ {az}, {vpn} }} drop
  ip daddr {{ 127.1.1.1, 127.2.2.2 }} ct original proto-dst 53 meta l4proto {{ tcp, udp }} th dport 53 accept
  fib daddr type local drop
  ip daddr {fake} drop
  ip daddr {{ {PRIVATE} }} drop
 }}
}}
"""
    return host, inner, fence


def present():
    ns = NS in [s.split()[0] for s in run("ip", "netns", "list").splitlines() if s]
    dev = any(r["ifname"] == DEV for r in json.loads(run("ip", "-j", "link")))
    tables = run("nft", "list", "tables").splitlines()
    return ns, dev, "table inet azvl" in tables, "table ip azvl_fence" in tables


def owned():
    """Never adopt/delete a replacement interface, namespace or firewall table."""
    ns, dev, table, fence = present()
    owner = json.loads(OWNER.read_text())
    if ns:
        require(Path("/run/netns", NS).stat().st_ino == owner.get("inode"),
                "Не подтверждён владелец namespace. Проверьте /run/az-vless.owner и inode")
    if dev:
        link = json.loads(run("ip", "-j", "link", "show", DEV))[0]
        require(link.get("ifalias") == owner["tag"], "Чужой veth")
    if table:
        require('comment "' + owner["tag"] + '"' in run("nft", "list", "table", "inet", "azvl"),
                "Чужая таблица nft")
    if fence:
        require('comment "' + owner["tag"] + '"' in run("nft", "list", "table", "ip", "azvl_fence"),
                "Чужая защитная таблица nft")
    return ns, dev, table, fence


def revision(c):
    return hashlib.sha256(json.dumps([guards(c), c["az"], c["vpn"], c["transit"]]).encode()).hexdigest()


def healthy(c):
    if not OWNER.exists() or not all(owned()):
        return False
    owner = json.loads(OWNER.read_text())
    if owner.get("revision") != revision(c):
        return False
    ns = ("ip", "netns", "exec", NS)
    if Path("/proc/sys/net/ipv4/conf", DEV, "route_localnet").read_text().strip() != "1":
        return False
    for prefix, dev, index in (((), DEV, 1), (ns, PEER, 2)):
        link = json.loads(run(*prefix, "ip", "-j", "-4", "addr", "show", "dev", dev))[0]
        actual = {(x["local"], x["prefixlen"]) for x in link["addr_info"]}
        if "UP" not in link["flags"] or any((addr(c, k, index), bits) not in actual
                for k, bits in (("az", 24), ("vpn", 24), ("transit", 30))):
            return False
    default = json.loads(run(*ns, "ip", "-j", "route", "show", "default"))
    if len(default) != 1 or (default[0].get("gateway"), default[0].get("dev"), default[0].get("prefsrc")) != (
            addr(c, "vpn", 1), PEER, addr(c, "vpn")):
        return False
    for mode in ("az", "vpn"):
        try:
            route = json.loads(run(*ns, "ip", "-j", "route", "get", "1.1.1.1", "from", addr(c, mode)))
        except ValueError:
            return False
        if not route or (route[0].get("gateway"), route[0].get("dev")) != (addr(c, "vpn", 1), PEER):
            return False
    return (owner.get("rules") == run("nft", "list", "table", "inet", "azvl")
            and owner.get("fence") == run("nft", "list", "table", "ip", "azvl_fence")
            and owner.get("inner") == run("ip", "netns", "exec", NS, "nft", "list", "table", "inet", "azvl"))


def down():
    if not OWNER.exists():
        return
    ns, dev, table, fence = owned()
    if dev:
        run("ip", "link", "del", DEV)
    if ns:
        run("ip", "netns", "del", NS)
    if table:
        run("nft", "delete", "table", "inet", "azvl")
    if fence:
        run("nft", "delete", "table", "ip", "azvl_fence")
    OWNER.unlink()


def up(c):
    discover(c)
    require(not any(present()) and not OWNER.exists(), "Заняты ресурсы az-vless")
    host, inner, fence = guards(c)
    ns = ("ip", "netns", "exec", NS)
    owner = {"tag": "azvl-" + secrets.token_hex(12), "phase": "create-namespace"}
    host = host.replace("table inet azvl {", 'table inet azvl {\n comment "' + owner["tag"] + '";')
    fence = fence.replace("table ip azvl_fence {", 'table ip azvl_fence {\n comment "' + owner["tag"] + '";')
    with OWNER.open("x") as f:
        json.dump(owner, f)
    try:
        run("ip", "netns", "add", NS)
        owner["inode"] = Path("/run/netns", NS).stat().st_ino
        save_owner(owner, "create-veth")
        # Create inside the owned namespace, tag before publishing the host end.
        run(*ns, "ip", "link", "add", DEV, "type", "veth", "peer", "name", PEER)
        run(*ns, "ip", "link", "set", DEV, "alias", owner["tag"])
        run(*ns, "ip", "link", "set", DEV, "netns", str(os.getpid()))
        save_owner(owner, "install-guards")
        run("nft", "-f", "-", data=host + fence)
        run(*ns, "nft", "-f", "-", data=inner)
        for mode in ("az", "vpn"):
            run("ip", "addr", "add", addr(c, mode, 1) + "/24", "dev", DEV)
            run(*ns, "ip", "addr", "add", addr(c, mode) + "/24", "dev", PEER)
        run("ip", "addr", "add", addr(c, "transit", 1) + "/30", "dev", DEV)
        run(*ns, "ip", "addr", "add", addr(c, "transit") + "/30", "dev", PEER)
        local = Path("/proc/sys/net/ipv4/conf", DEV, "route_localnet")
        if local.read_text().strip() != "1":
            local.write_text("1\n")
        run("ip", "link", "set", DEV, "up")
        for dev in ("lo", PEER):
            run(*ns, "ip", "link", "set", dev, "up")
        run(*ns, "ip", "route", "add", "default", "via", addr(c, "vpn", 1), "src", addr(c, "vpn"))
        owner["rules"] = run("nft", "list", "table", "inet", "azvl")
        owner["fence"] = run("nft", "list", "table", "ip", "azvl_fence")
        owner["revision"] = revision(c)
        owner["inner"] = run(*ns, "nft", "list", "table", "inet", "azvl")
        save_owner(owner, "ready")
        require(healthy(c), "Не удалось проверить изоляцию VLESS")
    except BaseException:
        down()
        raise
