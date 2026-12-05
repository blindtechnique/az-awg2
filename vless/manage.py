#!/usr/bin/python3
"""Local administration. All mutable data belongs exclusively to az-vless."""
import argparse
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import time

import network as net
import profiles as p
import units

ETC = Path(units.ETC)
STATE = ETC / "state.json"
SERVER = ETC / "server.json"
FEED = ETC / "feed.json"
CURRENT = Path(units.ROOT)
CTL = Path(units.CTL)
UNIT = Path("/etc/systemd/system")
XR = CURRENT / "xray"
SRC = Path(__file__).resolve().parent
FILES = ("manage.py", "profiles.py", "network.py", "units.py", "feed.py")
CORE = "az-vless.service"
NETWORK = "az-vless-net.service"
ENTRY = "az-vless-entry.socket"
PROXY = "az-vless-entry.service"
SUB = "az-vless-feed.socket"
TIMER = "az-vless-sync.timer"


def encode(x):
    return (json.dumps(x, sort_keys=True, indent=2) + "\n").encode()


def write(path, data, mode=0o600):
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            os.fchmod(f.fileno(), mode)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def point(path, target):
    if target is None:
        path.unlink(missing_ok=True)
        return
    tmp = path.with_name("." + path.name + secrets.token_hex(8))
    tmp.symlink_to(target)
    os.replace(tmp, path)


def system(*args):
    return net.run("systemctl", *args)


def live(name):
    return subprocess.run(["systemctl", "is-active", "--quiet", name]).returncode == 0


def read():
    c = json.loads(STATE.read_bytes())
    p.validate(c)
    return c


def stage(binary, digest):
    binary = Path(binary).read_bytes()
    p.require(hashlib.sha256(binary).hexdigest() == digest.lower(), "SHA-256 Xray не совпадает")
    files = {f: (SRC / f).read_bytes() for f in FILES}
    files["xray"] = binary
    CURRENT.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    CURRENT.parent.chmod(0o755)
    release = Path(tempfile.mkdtemp(prefix="release-", dir=CURRENT.parent))
    for f, data in files.items():
        write(release / f, data, 0o755 if f in ("manage.py", "xray") else 0o644)
    release.chmod(0o755)
    net.run(release / "xray", "version")
    return release


def initial(args, binary):
    keys = dict(line.split(":", 1) for line in net.run(binary, "x25519").splitlines() if ":" in line)
    return dict(version=1, host=args.host, port=args.port, sni=args.sni, base=args.base.rstrip("/"),
                private=keys["PrivateKey"].strip(), public=keys["Password (PublicKey)"].strip(),
                sid=secrets.token_hex(8), users={})


def check(binary, cfg):
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "config.json"
        write(path, encode(cfg))
        net.run(binary, "run", "-test", "-c", path)


def build(c, nets, binary):
    p.validate(c)
    server = p.server(c)
    check(binary, server)
    feed = {}
    sample = next((u for u in c["users"].values() if p.active(u)), None) or p.new_user()
    for mode in p.MODES:
        check(binary, p.client(c, sample, mode, nets))
    if c["base"]:
        for u in c["users"].values():
            if p.active(u):
                feed["/" + u["token"]] = dict(expires=u["expires"], uid=u["az"])
        if feed:
            # Store one route list regardless of the number of subscribers.
            feed["template"] = p.client(c, {"az": ""}, "az", nets)
    return {SERVER: encode(server), FEED: encode(feed), STATE: encode(c),
            ETC / "resolv.conf": b"nameserver 1.1.1.1\nnameserver 9.9.9.9\n"}


def ready():
    for _ in range(20):
        try:
            if live(CORE):
                return counters()
        except ValueError:
            pass
        time.sleep(.25)
    raise ValueError("Xray не ответил на локальный Stats API")


def counters():
    raw = net.run("ip", "netns", "exec", net.NS, XR, "api", "statsquery", "--server=127.0.0.1:10085")
    return {r["name"]: int(r.get("value", 0)) for r in json.loads(raw).get("stat") or []}


def activate(c, restart=True):
    system("daemon-reload")
    system("enable", CORE, ENTRY, TIMER)
    if restart:
        system("restart", CORE)
    else:
        system("start", CORE)
    ready()
    system("start", ENTRY, TIMER)
    if c["base"]:
        system("enable", "--now", SUB)
    else:
        system("disable", "--now", SUB)


def apply(c, release=None, fresh=False):
    old = None if fresh else read()
    p.validate(c)
    port_change = fresh or old["port"] != c["port"]
    nets = net.discover(c, check_port=port_change)
    files = build(c, nets, (release or CURRENT) / "xray")
    files.update({UNIT / name: content.encode() for name, content in units.units(c).items()})
    before = {path: path.read_bytes() if path.exists() else None for path in files}
    changed = [path for path in files if files[path] != before[path]]
    previous = CURRENT.readlink() if CURRENT.is_symlink() else None
    if fresh:
        p.require(not any(path.exists() or path.is_symlink() for path in files if path != STATE)
                  and not CTL.exists() and not CTL.is_symlink()
                  and not previous and not any(net.present()), "Уже есть файлы или сеть VLESS")
    else:
        p.require(previous and CTL.is_symlink() and CTL.readlink() == CURRENT / "manage.py",
                  "Повреждена установка VLESS")
    restart = bool(release or SERVER in changed)
    if (not release and set(changed) <= {FEED, STATE} and all(live(u) for u in (CORE, ENTRY, TIMER))
            and live(SUB) == bool(c["base"])):
        # Ordinary list refreshes never reload systemd or interrupt clients.
        try:
            for path in changed:
                write(path, files[path])
        except BaseException:
            for path in changed:
                write(path, before[path])
            raise
        return
    try:
        if release:
            point(CURRENT, release)
        if fresh:
            point(CTL, CURRENT / "manage.py")
        if port_change and not fresh:
            system("stop", ENTRY, PROXY)
        for path in changed:
            write(path, files[path], 0o644 if path.parent == UNIT or path.name == "resolv.conf" else 0o600)
        activate(c, restart)
    except BaseException:
        if fresh:
            with contextlib.suppress(Exception):
                system("disable", "--now", ENTRY, TIMER, SUB, CORE)
            with contextlib.suppress(Exception):
                system("stop", PROXY, NETWORK)
        elif port_change:
            with contextlib.suppress(Exception):
                system("stop", ENTRY, PROXY)
        for path in changed:
            if before[path] is None:
                path.unlink(missing_ok=True)
            else:
                write(path, before[path], 0o644 if path.parent == UNIT or path.name == "resolv.conf" else 0o600)
        if release:
            point(CURRENT, previous)
        if fresh:
            CTL.unlink(missing_ok=True)
            system("daemon-reload")
        else:
            activate(old)
        raise


def remove(c):
    p.require(CTL.is_symlink() and CTL.readlink() == CURRENT / "manage.py", "Чужой az-vless")
    system("disable", "--now", TIMER, ENTRY, SUB, CORE)
    system("stop", PROXY, NETWORK)
    net.down()
    for name in units.units(c):
        (UNIT / name).unlink(missing_ok=True)
    CTL.unlink()
    point(CURRENT, None)
    for path in (SERVER, FEED, ETC / "resolv.conf"):
        path.unlink(missing_ok=True)
    system("daemon-reload")
    print("VLESS отключён. Сохранены закрытое состояние и версии модуля. Для возврата используйте install --restore.")


def export(c, name):
    u = c["users"][name]
    p.require(p.active(u), "Срок истёк")
    nets = net.discover(c)
    return dict(az=p.client(c, u, "az", nets), vpn=p.client(c, u, "vpn", nets),
                link=p.link(c, u, name), subscription=c["base"] + "/" + u["token"] if c["base"] else "")


def sync(c):
    # Expiry must also be enforced when upstream routes are missing or invalid.
    expired = [n for n, u in c["users"].items() if not p.active(u)]
    for n in expired:
        del c["users"][n]
    try:
        net.discover(c)
        if not net.healthy():
            system("stop", ENTRY, PROXY, CORE)
            system("restart", NETWORK)
            p.require(net.healthy(), "Утрачена изоляция VLESS")
        apply(c)
    except Exception:
        # Never keep accepting expired UUIDs or serving stale split routes.
        system("stop", ENTRY, PROXY, CORE, SUB)
        raise


def parser():
    ap = argparse.ArgumentParser(description="Локальный модуль AntiZapret VLESS")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for cmd in ("install", "update", "settings"):
        a = sub.add_parser(cmd)
        if cmd != "settings":
            a.add_argument("--xray", required=cmd == "update")
            a.add_argument("--sha256", required=cmd == "update", help="SHA-256 распакованного бинарника")
        if cmd != "update":
            for flag in ("host", "sni", "base"):
                a.add_argument("--" + flag)
            a.add_argument("--port", type=int)
        if cmd == "install":
            a.add_argument("--restore", type=Path)
            a.add_argument("--plan", action="store_true")
    for cmd in ("add", "delete", "export", "rotate"):
        a = sub.add_parser(cmd)
        a.add_argument("name")
        if cmd == "add":
            a.add_argument("--days", type=int, default=0)
    for cmd in ("backup", "restore"):
        sub.add_parser(cmd).add_argument("file", type=Path)
    for cmd in ("list", "stats", "doctor", "sync", "remove", "net-up", "net-down"):
        sub.add_parser(cmd)
    return ap


def main(a):
    cmd = a.cmd
    if cmd == "install":
        p.require(not CURRENT.exists() and (not STATE.exists() or a.restore), "Уже есть состояние VLESS")
        if a.restore:
            c = json.loads(a.restore.read_bytes())
            p.validate(c)
        else:
            p.require(a.host and a.sni, "Укажите --host и --sni")
            a.port = 8443 if a.port is None else a.port
            a.base = a.base or ""
            c = dict(host=a.host, sni=a.sni, port=a.port)
            p.hostname(a.host)
            p.hostname(a.sni)
            p.require(1 <= a.port <= 65535, "Некорректный TCP-порт")
        net.discover(c, fresh=not a.restore, check_port=True)
        if a.plan:
            print(json.dumps({k: c[k] for k in ("host", "sni", "port", "az", "vpn", "fake")}))
            return
        p.require(a.xray and a.sha256, "Укажите --xray и --sha256")
        release = stage(a.xray, a.sha256)
        if not a.restore:
            c.update(initial(a, release / "xray"))
        ETC.mkdir(mode=0o700, exist_ok=True)
        p.require(not ETC.is_symlink() and ETC.stat().st_mode & 0o077 == 0, "Нужен закрытый каталог состояния")
        apply(c, release, fresh=True)
        return
    c = read()
    if cmd == "update":
        apply(c, stage(a.xray, a.sha256))
    elif cmd == "remove":
        remove(c)
    elif cmd == "sync":
        sync(c)
    elif cmd == "backup":
        with a.file.open("xb") as f:
            f.write(encode(c))
    elif cmd == "restore":
        restored = json.loads(a.file.read_bytes())
        p.require(all(c[k] == restored[k] for k in ("az", "vpn", "fake")), "Несовместимая сеть архива")
        apply(restored)
    elif cmd == "doctor":
        nets = net.discover(c)
        p.require(net.healthy(), "Проверьте namespace, veth и nft")
        p.require(live(ENTRY) and live(TIMER) and live(SUB) == bool(c["base"]), "Проверьте сокеты и таймер")
        ready()
        for path, data in build(c, nets, XR).items():
            p.require(path.read_bytes() == data, "Устарел " + path.name)
        print(json.dumps({k: c[k] for k in ("host", "sni", "port", "az", "vpn", "fake")}))
    elif cmd == "list":
        print(json.dumps({n: u["expires"] for n, u in c["users"].items() if p.active(u)}))
    elif cmd == "stats":
        print(json.dumps(counters()))
    elif cmd == "export":
        print(json.dumps(export(c, a.name)))
    else:
        if cmd == "settings":
            if all(getattr(a, k) is None for k in ("host", "port", "sni", "base")):
                print(json.dumps({k: c[k] for k in ("host", "port", "sni", "base", "az", "vpn", "fake")}))
                return
            for k in ("host", "port", "sni", "base"):
                if getattr(a, k) is not None:
                    c[k] = a.base.rstrip("/") if k == "base" else getattr(a, k)
        elif cmd == "add":
            p.require(a.name not in c["users"], "Имя уже занято")
            c["users"][a.name] = p.new_user(a.days)
        elif cmd == "delete":
            del c["users"][a.name]
        elif cmd == "rotate":
            c["users"][a.name]["token"] = secrets.token_hex(32)
        else:
            raise ValueError("Неизвестная команда")
        apply(c)


if __name__ == "__main__":
    os.umask(0o077)
    args = parser().parse_args()
    try:
        p.require(os.geteuid() == 0, "Нужен root")
        # systemd invokes network lifecycle while the administrator holds the lock.
        if args.cmd == "net-up":
            net.up(read())
        elif args.cmd == "net-down":
            net.down()
        elif args.cmd == "install" and args.plan:
            main(args)
        else:
            with open("/run/az-vless.lock", "a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                main(args)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        sys.exit(str(exc) if isinstance(exc, ValueError) else "Ошибка VLESS: " + type(exc).__name__)
