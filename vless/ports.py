"""Conservative TCP NAT preflight. Read only the sets referenced by port rules."""
import json
import re


def contains(value, port, lookup):
    if isinstance(value, int):
        return value == port
    if isinstance(value, str):
        if value.startswith("@"):
            return contains(lookup(value[1:]), port, lookup)
        if value.isdecimal():
            return int(value) == port
    if isinstance(value, list):
        return any(contains(v, port, lookup) for v in value)
    if isinstance(value, dict):
        if "range" in value:
            a, b = value["range"]
            return int(a) <= port <= int(b)
        for key in ("set", "elem", "val"):
            if key in value:
                return contains(value[key], port, lookup)
    raise ValueError("Не удалось разобрать условие порта nft")


def upstream_mapping(rule):
    if (rule["family"], rule["table"], rule["chain"]) != ("ip", "antizapret", "mapping_hook"):
        return False
    # Only exempt the source-restricted address map verified by discover().
    dst = {"payload": {"protocol": "ip", "field": "daddr"}}
    translation = {"dnat": {"addr": {"map": {"key": dst, "data": "@mapping"}}}}
    expr = rule["expr"]
    if len(expr) != 3 or expr[-1] != translation:
        return False
    src, target = (e.get("match", {}) for e in expr[:2])
    return (src.get("left") == {"payload": {"protocol": "ip", "field": "saddr"}}
            and src.get("op") == target.get("op") == "=="
            and src.get("right") in [{"prefix": {"addr": a, "len": 15}} for a in ("10.28.0.0", "172.28.0.0")]
            and target.get("left") == dst)


def check(run, port):
    items = json.loads(run("nft", "-j", "-n", "--terse", "list", "ruleset"))["nftables"]
    # Non-prerouting base chains cannot receive jumps. Keep checking ordinary
    # chains conservatively, including those reached through verdict maps.
    unrelated = {(c["family"], c["table"], c["name"]) for item in items
                 if (c := item.get("chain")) and c.get("hook") not in (None, "prerouting")}
    for item in items:
        rule = item.get("rule")
        if not rule or rule["family"] not in ("ip", "inet"):
            continue
        expr = rule["expr"]
        if not any(k in e for e in expr for k in ("redirect", "dnat", "vmap")):
            continue
        if (rule["family"], rule["table"], rule["chain"]) in unrelated or upstream_mapping(rule):
            continue
        where = f'{rule["table"]}/{rule["chain"]}'

        def lookup(name):
            if not re.fullmatch(r"[A-Za-z0-9_.-]+", name):
                raise ValueError("Неизвестное имя набора nft")
            data = json.loads(run("nft", "-j", "-n", "list", "set", rule["family"], rule["table"], name))
            for row in data["nftables"]:
                if row.get("set", {}).get("name") == name:
                    return row["set"].get("elem", [])
            raise ValueError("Нет набора nft " + name)

        known = False
        for expression in expr:
            match = expression.get("match", {})
            left, right = match.get("left", {}), match.get("right")
            if not isinstance(left, dict):
                continue
            payload = left.get("payload", {})
            op = match.get("op")
            if payload.get("protocol") in ("udp", "icmp", "icmpv6"):
                break
            if (left.get("meta", {}).get("key") == "l4proto" or
                    (payload.get("protocol"), payload.get("field")) == ("ip", "protocol")):
                if op == "==" and right in ("udp", 17, "icmp", 1):
                    break
            if payload.get("field") == "dport" and op in ("==", "in", "!="):
                known = True
                if contains(right, port, lookup) == (op == "!="):
                    break
        else:
            if not known:
                raise ValueError(f"Не удалось исключить пересечение TCP {port} с NAT {where}")
            raise ValueError(f"TCP {port} пересекается с NAT {where}")
