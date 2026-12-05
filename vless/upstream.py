"""Read AntiZapret's live rules. Never copy dynamic mappings into VLESS state."""
from ipaddress import IPv4Address, IPv4Network
import json
import re
import shlex

from profiles import addr, require

CHAIN = "ANTIZAPRET-MAPPING"
NATIVE = ("ip", "antizapret", "mapping_hook")
COMPAT = ("ip", "nat", CHAIN)


def key(rule):
    return rule["family"], rule["table"], rule["chain"]


def rule_id(rule):
    return (*key(rule), rule["handle"])


def expressions(rule):
    return [e for e in rule["expr"] if "counter" not in e]


def field(name):
    return {"payload": {"protocol": "ip", "field": name}}


def match(expr, name):
    m = expr.get("match", {})
    require(m.get("op") == "==" and m.get("left") == field(name),
            "Неверное условие адреса AntiZapret")
    value = m["right"]
    if isinstance(value, dict) and "prefix" in value:
        p = value["prefix"]
        return IPv4Network((p["addr"], p["len"]))
    require(isinstance(value, str), "Ожидался адрес или префикс AntiZapret")
    return IPv4Network(value)


def ranges(expr):
    src, dst = match(expr[0], "saddr"), match(expr[1], "daddr")
    require(str(src) in ("10.28.0.0/15", "172.28.0.0/15") and dst.prefixlen == 15
            and not src.overlaps(dst), "Неизвестная адресация AntiZapret")
    return str(src.network_address).split(".")[0], dst


def validate_saved(nat, prefix, pool):
    # nft JSON often exposes only an opaque xt DNAT target. iptables-save
    # provides its actual arguments, including any destination port rewrite.
    jump = f"-A PREROUTING -s {prefix}.28.0.0/15 -d {pool} -j {CHAIN}"
    require(jump in nat.splitlines() and f":{CHAIN} " in nat,
            "Переход в ANTIZAPRET-MAPPING не подтверждён через iptables-save")
    for line in nat.splitlines():
        if not line.startswith("-A " + CHAIN + " "):
            continue
        m = re.fullmatch(r"-A ANTIZAPRET-MAPPING -d ([0-9.]+)(?:/32)? -j DNAT --to-destination ([0-9.]+)", line)
        require(m and IPv4Address(m[1]) in pool, "Нестандартный DNAT в ANTIZAPRET-MAPPING")
        IPv4Address(m[2])


def detect(items, nat):
    """Validate one live prerouting path and return only proven mapping rule IDs."""
    chains = {(c["family"], c["table"], c["name"]): c for row in items if (c := row.get("chain"))}
    rules = [row["rule"] for row in items if "rule" in row]
    native = [r for r in rules if key(r) == NATIVE and any("dnat" in e for e in r["expr"])]
    jumps = [r for r in rules if key(r)[:2] == COMPAT[:2] and any(
        e.get(op, {}).get("target") == CHAIN for e in r["expr"] for op in ("jump", "goto"))]
    require(len(native) + len(jumps) == 1,
            "Нужен ровно один путь Fake IP: nft mapping_hook или PREROUTING → ANTIZAPRET-MAPPING")
    entry = (native or jumps)[0]
    chain = chains.get(key(entry), {})
    require(chain.get("type") == "nat" and chain.get("hook") == "prerouting"
            and chain.get("prio", 0) < -40, "Подмена должна выполняться в PREROUTING до защиты VLESS")
    expr = expressions(entry)
    require(len(expr) == 3, "Нестандартное правило Fake IP")
    prefix, pool = ranges(expr)
    if native:
        require(expr[2] == {"dnat": {"addr": {"map": {"key": field("daddr"), "data": "@mapping"}}}},
                "Неизвестная карта DNAT AntiZapret")
        require(any(m.get("family") == "ip" and m.get("table") == "antizapret"
                    and m.get("name") == "mapping" and m.get("type") == m.get("map") == "ipv4_addr"
                    for row in items if (m := row.get("map"))), "Нет карты IPv4 mapping")
        return "nft-map", prefix, str(pool), {rule_id(entry)}

    require(key(entry)[2] == "PREROUTING" and expr[2] == {"jump": {"target": CHAIN}}
            and COMPAT in chains and "hook" not in chains[COMPAT], "Неизвестный переход в ANTIZAPRET-MAPPING")
    validate_saved(nat, prefix, pool)
    verified = set()
    for rule in rules:
        if key(rule) != COMPAT:
            continue
        expr = expressions(rule)
        require(len(expr) == 2, "Нестандартное правило в ANTIZAPRET-MAPPING")
        dst = match(expr[0], "daddr")
        require(dst.prefixlen == 32 and dst.network_address in pool, "DNAT вне пула Fake IP")
        if expr[1] != {"xt": {"type": "target", "name": "DNAT"}}:
            target = expr[1].get("dnat", {})
            require(set(target) == {"addr"}, "Ожидался DNAT одного адреса без изменения порта")
            IPv4Address(target["addr"])
        verified.add(rule_id(rule))
    return "iptables-chain", prefix, str(pool), verified


def snat_present(nat, device, source, mark):
    for line in nat.splitlines():
        if not line.startswith("-A POSTROUTING "):
            continue
        # Recognise only the unconditional and source/mark-scoped forms
        # used by AntiZapret. A port-specific SNAT proves nothing for HTTPS.
        tokens = shlex.split(line)[2:]
        if len(tokens) % 2:
            continue
        opts = dict(zip(tokens[::2], tokens[1::2]))
        if len(opts) * 2 != len(tokens) or set(opts) - {"-s", "-o", "-m", "--mark", "-j", "--to-source"}:
            continue
        if opts.get("-o") != device or opts.get("-j") not in ("SNAT", "MASQUERADE"):
            continue
        if opts.get("-m", "mark") != "mark" or ("-m" in opts and "--mark" not in opts):
            continue
        if IPv4Address(source) not in IPv4Network(opts.get("-s", "0.0.0.0/0")):
            continue
        if "--mark" in opts:
            value, _, mask = opts["--mark"].partition("/")
            if (int(str(mark or 0), 0) & int(mask or "0xffffffff", 0)) != int(value, 0):
                continue
        return True
    return False


def warp(run, c, items, nat):
    """Report policy evidence, not a claim that a particular flow used WARP."""
    rules = json.loads(run("ip", "-j", "-4", "rule", "show"))
    routes = json.loads(run("ip", "-j", "-4", "route", "show", "table", "all"))
    hooks = set()
    for row in items:
        r = row.get("rule")
        if not r:
            continue
        if key(r) == ("ip", "mangle", "PREROUTING") and any(
                e.get("jump", {}).get("target") == "ANTIZAPRET-WARP" for e in r["expr"]):
            hooks.add("ANTIZAPRET-WARP")
        if key(r) == ("ip", "antizapret", "warp_hook"):
            hooks.add("warp_hook")
    policies = []
    for r in rules:
        table = str(r.get("table", ""))
        if table not in ("13335", "13336"):
            continue
        src = r.get("src", "all")
        network = IPv4Network("0.0.0.0/0" if src == "all" else
                              src if "/" in src else (src, r.get("srclen", 32)))
        devices = sorted({route["dev"] for route in routes if str(route.get("table")) == table
                          and route.get("dst", "default") == "default" and "dev" in route})
        for mode in ("az", "vpn"):
            source = addr(c, mode)
            if IPv4Address(source) not in network:
                continue
            mark = r.get("fwmark")
            policies.append(dict(mode=mode, table=table, mark=mark, mask=r.get("fwmask"),
                                 default_devices=devices, snat_devices=[
                                     d for d in devices if snat_present(nat, d, source, mark)]))
    return dict(hooks=sorted(hooks), policies=policies, egress="not-probed")


def check_routes(run, c, dev, report, required=None):
    """Ask the kernel for a forwarding decision without sending any packets.
    Supplying the mark tests policy routing independently of dynamic DNS marks.
    """
    target = "1.1.1.1"
    report["lookup_target"] = target
    matched = False
    for policy in report["policies"]:
        source = addr(c, policy["mode"])
        try:
            routes = json.loads(run("ip", "-j", "-4", "route", "get", target, "from", source,
                                    "iif", dev, "mark", str(policy["mark"] or 0)))
        except ValueError:
            routes = []
        route = routes[0] if routes else {}
        device = route.get("dev")
        table = str(route.get("table", "main")) if routes else None
        ok = (table == policy["table"] and device in policy["default_devices"]
              and device in policy["snat_devices"])
        policy.update(lookup_device=device, lookup_table=table, route_and_nat=ok)
        if required == policy["mode"] and ok:
            matched = True
    if required:
        require(matched, "Не подтверждены маршрут и NAT WARP для " + required +
                ". Проверьте вывод doctor без --require-warp-route")
