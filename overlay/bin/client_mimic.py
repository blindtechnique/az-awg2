"""Client-only signature packets for an existing AWG 3.1 profile."""
import re

import awg3_obfuscate as gen
import client_endpoints

KEYS = ("I1", "I2", "I3", "I4", "I5")


def domain(raw):
    value = client_endpoints.validate(raw).rstrip(".").lower()
    if "." not in value or value.rsplit(".", 1)[1].isdigit():
        raise ValueError("Укажите доменное имя без схемы, порта и пути")
    return value


def packets(profile, meta, host, mtu):
    # Match the saved bytes, including old installations whose template metadata
    # may be incomplete. Keep unrelated QUIC, DTLS and noise packets verbatim.
    result = {key: profile.get("AWG_" + key, "") for key in KEYS}
    fp = meta.get("META_FP") or "chrome"
    changed = []
    for key, packet in result.items():
        raw = packet.lower()
        if raw.startswith("<b 0x160301"):
            kind = "tls"
        elif raw.startswith("<b 0x4f5054494f4e53207369703a"):
            kind = "sip"
        elif re.match(r"<b 0x[0-9a-f]{4}01000001000000000000", raw):
            kind = "dns"
        else:
            continue
        result[key] = gen.MIMIC[kind](mtu, host, fp)
        changed.append(key + " " + kind.upper())
    if not changed:
        key = next((k for k in KEYS if not result[k]), None)
        if not key:
            raise ValueError("Все пять I-пакетов заняты и ни один не содержит поддерживаемый шаблон домена")
        result[key] = gen.mk_tls_client_hello(mtu, host, fp)
        changed.append(key + " TLS (добавится)")
    print("Клиентские пакеты — " + ", ".join(changed))
    return result


def rewrite(data, values):
    # Replace only signature lines in [Interface]. Preserve private keys, peers
    # and all other bytes, including per-client endpoint and line endings.
    newline = b"\r\n" if b"\r\n" in data else b"\n"
    lines = data.splitlines(keepends=True)
    headers = [i for i, line in enumerate(lines) if line.strip().lower() == b"[interface]"]
    if len(headers) != 1:
        raise ValueError("Ожидалась одна секция Interface")
    start = headers[0] + 1
    end = next((i for i in range(start, len(lines)) if lines[i].lstrip().startswith(b"[")), len(lines))
    keep = [line for line in lines[start:end] if not re.match(rb"(?i)^\s*I[1-5]\s*=", line)]
    new = [(k + " = " + values[k]).encode("ascii") + newline for k in KEYS if values[k]]
    return b"".join(lines[:start] + new + keep + lines[end:])
