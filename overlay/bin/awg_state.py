"""Закрытые файлы слоя. Изменения клиентов выполняются под общим flock."""
import os
import re
import stat
import sys
import tempfile
import time
from pathlib import Path


def atomic(path, data):
    # Временный файл рядом с целью. При ENOSPC старый конфиг остаётся целым.
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        try:
            tmp.write(data)
            tmp.flush()
            os.fsync(tmp.fileno())
            tmp.close()
            os.replace(tmp.name, path)
        finally:
            Path(tmp.name).unlink(missing_ok=True)


def protect(path):
    mode = path.lstat().st_mode
    if stat.S_ISDIR(mode):
        if os.geteuid() == 0:
            os.chown(path, 0, 0, follow_symlinks=False)
        path.chmod(0o700)
        for child in path.iterdir():
            protect(child)
    elif stat.S_ISREG(mode) and path.stat().st_nlink == 1:
        if os.geteuid() == 0:
            os.chown(path, 0, 0, follow_symlinks=False)
        path.chmod(0o600)
    else:
        raise ValueError(f"Недопустимая ссылка или специальный файл: {path}")


def deadline(value):
    m = re.fullmatch(r"([0-9]+)([smhd])", value)
    if not m:
        raise ValueError("TTL должен быть положительным, например 30m, 2h или 7d")
    seconds = int(m[1]) * dict(s=1, m=60, h=3600, d=86400)[m[2]]
    end = int(time.time()) + seconds
    if seconds <= 0 or end > 253402300799:
        raise ValueError("TTL вне допустимого диапазона")
    return end


def set_expiry(path, name, svc, end):
    # Точное совпадение двух полей. Удаление последней строки тоже публикуется.
    if not path.exists() and not end:
        return
    prefix = f"{name}\t{svc}\t".encode()
    lines = path.read_bytes().splitlines() if path.exists() else []
    keep = [line for line in lines if not line.startswith(prefix)]
    if end:
        keep.append(prefix + end.encode("ascii"))
    atomic(path, b"".join(line + b"\n" for line in keep))


def remove_peer(path, pub):
    text = path.read_text(encoding="utf-8")
    blocks = re.split(r"(?m)(?=^[ \t]*\[Peer\][ \t]*(?:#.*)?$)", text)
    key = re.compile(r"(?m)^[ \t]*PublicKey[ \t]*=[ \t]*" + re.escape(pub) + r"[ \t]*(?:#.*)?$")
    atomic(path, (blocks[0] + "".join(b for b in blocks[1:] if not key.search(b))).encode())



def remove_exports(base):
    # Legacy names can overlap. Drop ambiguous caches, but protect the new
    # QR of a surviving client when a historical name ends in .conf or .vpn.
    for ext in (".png", "-vpn.png", ".conf.png", ".vpn.png", ".vpn", "-am.conf"):
        target = base.with_name(base.name + ext)
        if ext in (".png", "-vpn.png"):
            if any(target.name.endswith(end) and
                   target.with_name(target.name[:-len(end)] + "-am.conf").exists()
                   for end in (".conf.png", ".vpn.png")):
                continue
        target.unlink(missing_ok=True)


def activate(conf, server, iface, ledger, name, service):
    """Idempotently apply only a still-authorized peer from the saved roster."""
    import subprocess
    import time
    def fields(block):
        return {k.strip(): v.strip() for line in block.splitlines()
                for k, sep, v in [line.partition("=")] if sep}
    if ledger.exists():
        for row in ledger.read_text().splitlines():
            user, svc, end = row.split("\t")
            if (user, svc) == (name, service) and int(end) <= time.time():
                raise ValueError("Срок клиента истёк")
    client = fields(conf.read_text())
    key = subprocess.check_output(["awg", "pubkey"], input=client["PrivateKey"], text=True).strip()
    peers = [fields(x) for x in re.split(r"(?m)^\s*\[Peer\]", server.read_text())[1:]]
    matches = [x for x in peers if x.get("PublicKey") == key]
    ip = client["Address"]
    if (not key or len(matches) != 1 or matches[0].get("AllowedIPs") != ip
            or matches[0].get("PresharedKey") != client["PresharedKey"]):
        raise ValueError("Клиент не совпадает с записью сервера")
    subprocess.run(["awg", "set", iface, "peer", key, "preshared-key", "/dev/stdin",
                    "allowed-ips", ip], input=client["PresharedKey"] + "\n", text=True, check=True)
    rows = subprocess.check_output(["awg", "show", iface, "allowed-ips"], text=True)
    if not any(line.split() == [key, ip] for line in rows.splitlines()):
        raise ValueError("Интерфейс не подтвердил ключ и адрес")


def main(cmd, *args):
    if cmd == "activate":
        try:
            activate(Path(args[0]), Path(args[1]), args[2], Path(args[3]), *args[4:])
        except Exception:
            raise SystemExit("Не удалось подтвердить ключ и AllowedIPs на интерфейсе") from None
        return
    if cmd == "deadline":
        print(deadline(*args))
        return
    path = Path(args[0])
    if cmd == "remove-exports":
        remove_exports(path)
    elif cmd == "protect":
        for name in ("clients", "expiry.tsv", "bot.env", "install-state.env"):
            child = path / name
            if child.exists() or child.is_symlink():
                protect(child)
    elif cmd == "expiry":
        set_expiry(path, *args[1:])
    elif cmd == "remove":
        remove_peer(path, args[1])
    elif cmd == "append":
        atomic(path, path.read_bytes() + sys.stdin.buffer.read())
    elif cmd == "write":
        atomic(path, sys.stdin.buffer.read())
    else:
        raise ValueError(cmd)


if __name__ == "__main__":
    try:
        main(*sys.argv[1:])
    except (OSError, ValueError) as exc:
        sys.exit(f"awg-state: {exc}")
