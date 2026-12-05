"""Bounded data-path checks from inside az-vless. No configuration changes."""
import ipaddress
import json
import secrets
import socket
import struct
import sys


def exact(sock, size):
    data = bytearray()
    while len(data) < size:
        part = sock.recv(size - len(data))
        if not part:
            raise ValueError("Короткий ответ DNS")
        data.extend(part)
    return bytes(data)


def lookup(src, dns, name, tcp):
    ident = secrets.token_bytes(2)
    labels = name.rstrip(".").encode("idna").split(b".")
    query = ident + bytes.fromhex("01000001000000000000")
    query += b"".join(bytes([len(x)]) + x for x in labels) + bytes.fromhex("0000010001")
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM if tcp else socket.SOCK_DGRAM) as sock:
        sock.settimeout(2)
        sock.bind((src, 0))
        sock.connect((dns, 53))
        if tcp:
            sock.sendall(struct.pack("!H", len(query)) + query)
            data = exact(sock, int.from_bytes(exact(sock, 2), "big"))
        else:
            sock.sendall(query)
            data = sock.recv(4096)
    if len(data) < 12 or data[:2] != ident or not data[2] & 128 or data[3] & 15 not in (0, 3):
        raise ValueError("Ошибка DNS AntiZapret")
    return data


def skip_name(data, i):
    while data[i]:
        if data[i] & 192 == 192:
            return i + 2
        i += data[i] + 1
    return i + 1


def addresses(data):
    i = skip_name(data, 12) + 4
    for _ in range(int.from_bytes(data[6:8], "big")):
        i = skip_name(data, i)
        kind, family, _, size = struct.unpack_from("!HHIH", data, i)
        i += 10
        if kind == family == 1 and size == 4:
            yield ipaddress.IPv4Address(data[i:i+4])
        i += size


if __name__ == "__main__":
    src, dns, fake, name, port = sys.argv[1:]
    for tcp in (False, True):
        protocol = "TCP" if tcp else "UDP"
        try:
            reply = lookup(src, dns, name or "localhost", tcp)
            if not name:
                continue
            pool = ipaddress.IPv4Network(fake)
            ip = next((str(x) for x in addresses(reply) if x in pool), None)
        except (OSError, ValueError, IndexError, struct.error):
            print(json.dumps({"error": "Нет корректного ответа DNS AntiZapret по " + protocol}))
            sys.exit(0)
        if not ip:
            print(json.dumps({"error": "DNS не выдал Fake IP по " + protocol}))
            sys.exit(0)
        try:
            with socket.create_connection((ip, int(port)), timeout=3, source_address=(src, 0)):
                pass
        except OSError:
            print(json.dumps({"error": "Нет TCP-соединения через Fake IP. Проверьте mapping и доступность назначения"}))
            sys.exit(0)
    print(json.dumps({"dns": "udp+tcp", "mapping": "tcp-ok" if name else "not-probed"}))
