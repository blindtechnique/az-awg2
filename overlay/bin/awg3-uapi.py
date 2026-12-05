#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: GPL-3.0-or-later
"""
awg3-uapi.py — тонкий клиент UAPI-сокета amneziawg-go.

Слой 3.x применяет дополнительные параметры отдельно через сокет демона.
Для клиента используются on/off, для UAPI — 1/0.

Протокол UAPI (см. amneziawg-go/ipc): текстовый, запрос вида

    set=1\n
    key=value\n
    ...
    \n

ответ — `errno=0\n\n` при успехе, иначе errno != 0. Для чтения: `get=1\n\n`.

Использование:
    awg3-uapi.py set  <iface> key=value [key=value ...]
    awg3-uapi.py set  <iface> --from-file /path/params.uapi
    awg3-uapi.py verify <iface> <файл .v3>
    awg3-uapi.py get  <iface>
    awg3-uapi.py show <iface>            # только v3-параметры, человекочитаемо
    awg3-uapi.py wait <iface> [timeout]  # дождаться появления сокета

Ключи, задающие v3-параметры, при `get=1` возвращаются демоном — это
единственный способ проверить, что header protection реально включена
(`awg show` о них не знает).
"""

import os
import socket
import sys
import time

RUN_DIRS = ("/var/run/amneziawg", "/run/amneziawg")

V3_KEYS = (
    "header_protection_key",
    "content_padding_addition",
    "rekey_after_time",
    "rekey_timeout",
    "reject_after_time",
    "keepalive_timeout",
    "max_handshake_attempts",
    "random_trailers", "disable_cookies",
)


def sock_path(iface: str) -> str:
    for d in RUN_DIRS:
        p = os.path.join(d, iface + ".sock")
        if os.path.exists(p):
            return p
    # вернём канонический путь — вызывающий получит понятную ошибку
    return os.path.join(RUN_DIRS[0], iface + ".sock")


def talk(iface: str, payload: str) -> str:
    path = sock_path(iface)
    if not os.path.exists(path):
        raise SystemExit(f"[awg3-uapi] нет UAPI-сокета {path} — интерфейс {iface} не поднят?")
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(10)
    try:
        s.connect(path)
        s.sendall(payload.encode())
        chunks = bytearray()
        while True:
            b = s.recv(65536)
            if not b:
                break
            chunks.extend(b)
            if chunks.endswith(b"\n\n"):
                break
        return chunks.decode(errors="replace")
    finally:
        s.close()


def cmd_set(iface: str, pairs) -> int:
    pairs = [p.strip() for p in pairs if p.strip() and not p.strip().startswith("#")]
    if not pairs:
        print("[awg3-uapi] нечего применять")
        return 0
    bad = [p for p in pairs if "=" not in p]
    if bad:
        raise SystemExit(f"[awg3-uapi] некорректные пары: {bad}")
    resp = talk(iface, "set=1\n" + "".join(p + "\n" for p in pairs) + "\n")
    if resp != "errno=0\n\n":
        status = resp.splitlines()[-2:] or [""]
        errno = next((x[6:] for x in status if x.startswith("errno=") and x[6:].lstrip("-").isdigit()), "?")
        # покажем, что именно не понравилось — без значения ключа (там секреты)
        keys = ", ".join(p.split("=", 1)[0] for p in pairs)
        raise SystemExit(f"[awg3-uapi] демон отверг параметры ({keys}): errno={errno}")
    print(f"[awg3-uapi] применено {len(pairs)} параметров к {iface}")
    return 0


def cmd_get(iface: str) -> int:
    sys.stdout.write(talk(iface, "get=1\n\n"))
    return 0


def cmd_verify(iface, path):
    """Сравниваем полные значения в памяти. В вывод попадают только имена."""
    with open(path, encoding="utf-8") as fh:
        expected = dict(line.strip().split("=", 1) for line in fh
                        if "=" in line and not line.lstrip().startswith("#"))
    resp = talk(iface, "get=1\n\n")
    if not resp.endswith("\n\n") or resp.splitlines()[-2] != "errno=0":
        raise SystemExit("UAPI не подтвердил чтение состояния")
    actual = dict(line.split("=", 1) for line in resp.splitlines() if "=" in line)
    wrong = [k for k in V3_KEYS if k in expected and actual.get(k) != expected[k]]
    for k in ("random_trailers", "disable_cookies"):
        if k not in expected and actual.get(k, "0") != "0":
            wrong.append(k)
    if "header_protection_key" not in expected and actual.get("header_protection_key"):
        wrong.append("header_protection_key")
    if wrong:
        raise SystemExit("UAPI не совпадает с профилем: " + ", ".join(wrong))
    return 0


def cmd_show(iface: str) -> int:
    resp = talk(iface, "get=1\n\n")
    found = {}
    for line in resp.splitlines():
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        if k in V3_KEYS:
            if k == "header_protection_key":
                v = v[:8] + "…(скрыт)" if v else v
            found[k] = v
    if not found:
        print(f"{iface}: параметры AmneziaWG 3.0 не заданы (работает как 2.0)")
        return 0
    print(f"{iface}: параметры AmneziaWG 3.x")
    for k in V3_KEYS:
        if k in found:
            print(f"  {k} = {found[k]}")
    return 0


def cmd_wait(iface: str, timeout: float = 15.0) -> int:
    deadline = time.time() + timeout
    while time.time() < deadline:
        p = sock_path(iface)
        if os.path.exists(p):
            # сокет есть — убедимся, что демон уже отвечает
            try:
                talk(iface, "get=1\n\n")
                return 0
            except Exception:
                pass
        time.sleep(0.25)
    raise SystemExit(f"[awg3-uapi] {iface}: UAPI-сокет не появился за {timeout}s")


def main() -> int:
    if len(sys.argv) < 3:
        print(__doc__.strip())
        return 2
    action, iface = sys.argv[1], sys.argv[2]
    rest = sys.argv[3:]

    if action == "set":
        if rest and rest[0] == "--from-file":
            if len(rest) < 2:
                raise SystemExit("[awg3-uapi] --from-file без пути")
            with open(rest[1], encoding="utf-8") as fh:
                return cmd_set(iface, fh.read().splitlines())
        return cmd_set(iface, rest)
    if action == "verify" and len(rest) == 1:
        return cmd_verify(iface, rest[0])
    if action == "get":
        return cmd_get(iface)
    if action == "show":
        return cmd_show(iface)
    if action == "wait":
        return cmd_wait(iface, float(rest[0]) if rest else 15.0)

    print(__doc__.strip())
    return 2


if __name__ == "__main__":
    sys.exit(main())
