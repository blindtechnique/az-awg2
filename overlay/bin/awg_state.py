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


def main(cmd, *args):
    if cmd == "deadline":
        print(deadline(*args))
        return
    path = Path(args[0])
    if cmd == "protect":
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
