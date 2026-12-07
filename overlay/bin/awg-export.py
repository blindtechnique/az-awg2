#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
awg-export.py — из клиентского AmneziaWG .conf делает:
  1. QR-код (PNG) для импорта .conf. В длинном I1 регистр hex может отличаться.
  2. vpn:// URI (формат Qt qCompress + base64url)  → «вставить из буфера»
     в основном приложении Amnezia VPN (Android — в один тап).
  3. .conf в нативном формате (как есть) — для «Import tunnel from file».

Формат vpn:// (реверс из amnezia-client, issue #1407):
    payload = qCompress(json)              # 4 байта BE длины + zlib
    uri     = "vpn://" + base64url(payload).rstrip("=")

Для нативного клиента AmneziaWG доступны QR и файл .conf.
vpn:// — «best-effort» для основного приложения (JSON-схема немного меняется
между версиями клиента, поэтому первый импорт стоит проверить вручную).

Зависимости: segno (чистый python, без Pillow) ИЛИ qrcode[pil].
"""

import argparse
from contextlib import ExitStack
from pathlib import Path
import tempfile
import base64
import json
import ipaddress
import shlex
import os
import re
import struct
import sys
import zlib


# ── парсинг .conf ────────────────────────────────────────────────────────────

def parse_conf(text: str) -> dict:
    """Извлечь поля из [Interface]/[Peer] клиентского awg .conf."""
    data = {"interface": {}, "peer": {}, "awg": {}, "raw": text}
    section = None
    awg_keys = {"jc", "jmin", "jmax", "s1", "s2", "s3", "s4",
                "h1", "h2", "h3", "h4", "i1", "i2", "i3", "i4", "i5",
                # параметры AmneziaWG 3.0 (у клиентов слоя 3.0)
                "headerprotectionkey", "contentpaddingaddition",
                "rekeyaftertime", "rekeytimeout", "rejectaftertime",
                "keepalivetimeout", "maxhandshakeattempts", "randomtrailers", "disablecookies"}
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if s.lower().startswith("[interface]"):
            section = "interface"; continue
        if s.lower().startswith("[peer]"):
            section = "peer"; continue
        if "=" not in s or section is None:
            continue
        key, val = s.split("=", 1)
        key = key.strip(); val = val.strip()
        if section == "interface" and key.lower() in awg_keys:
            canonical = {"randomtrailers": "RandomTrailers", "disablecookies": "DisableCookies"}
            data["awg"][canonical.get(key.lower(), key)] = val
        data[section][key] = val
    return data


def host_port(endpoint: str):
    """'1.2.3.4:52443' → ('1.2.3.4', '52443'). Поддержка [IPv6]:port."""
    m = re.match(r"^\[(.+)\]:(\d+)$", endpoint)
    if m:
        return m.group(1), m.group(2)
    if ":" in endpoint:
        h, p = endpoint.rsplit(":", 1)
        return h, p
    return endpoint, "51820"


# ── QR ───────────────────────────────────────────────────────────────────────

class QrUnavailable(RuntimeError):
    """Нет ни segno, ни qrcode — ошибка окружения, а не переполнение QR."""


def compact_segments(text):
    """Native AWG QR fallback. Only change INI spacing and hex letter case."""
    if not text.lstrip().startswith("[Interface]") or "[Peer]" not in text:
        return None
    raw = compact_qr_text("\n".join(line for line in text.splitlines()
                                   if not line.lstrip().startswith("#")))
    # QR alphanumeric mode stores two hexadecimal digits in 11 bits.
    # Keep the literal 0x and all key material outside the hex run untouched.
    match = re.search(r"(?m)^I1[ \t]*=[ \t]*<b 0x((?:[0-9A-Fa-f]{2})+)>$", raw)
    if not match:
        return [raw] if raw != text else None
    i, j = match.span(1)
    return [raw[:i], raw[i:j].upper(), raw[j:]]


def compact_qr_text(text):
    """Remove only formatting and the server-only preset comment in the QR."""
    lines = []
    for line in text.splitlines():
        if not line.strip() or line.strip() == "# awg-client-preset = testa":
            continue
        key, sep, value = line.partition("=")
        if sep and re.fullmatch(r"[A-Za-z][A-Za-z0-9]*", key.strip()):
            key = key.strip()
            if key == "AllowedIPs":
                # Keep full-tunnel spelling for clients that recognise it literally.
                if value.strip() != "0.0.0.0/0, ::/0":
                    line = "AllowedIPs = " + ",".join(item.strip() for item in value.split(","))
            elif key not in ("DNS", "I1"):
                # AmneziaVPN looks for the literal 'DNS = ' when importing .conf.
                # Split only once: base64 keys can end with '='.
                line = key + "=" + value.strip()
        lines.append(line)
    return "\n".join(lines) + "\n"


def qr_segments(payload):
    """Use QR alphanumeric mode for long hex, keeping every packet byte."""
    if len(payload.encode("utf-8")) <= 2953:
        return None  # Keep the original text for every profile that already fits.
    # Version 40-L has 23648 data bits. Two byte headers and one alphanumeric
    # header cost 57 bits. The 2400 hex digits cost 13200 bits, leaving room
    # for 1298 bytes of surrounding text. Keep existing smaller QR unchanged.
    if len(payload.encode("utf-8")) > 3698 and "# awg-client-preset = testa" in payload.splitlines():
        payload = compact_qr_text(payload)
    match = re.search(r"(?m)^[ \t]*I1[ \t]*=[ \t]*<b 0x([0-9a-fA-F]{2400})>[ \t]*\r?$", payload)
    if not match:
        return None
    # Do not uppercase the 0x prefix, keys, host, or any other config value.
    return payload[:match.start(1)], match[1].upper(), payload[match.end(1):]


def write_qr(payload: str, path: str, scale: int = 6) -> bool:
    """Записать QR-код PNG. Предпочитаем segno (без Pillow).

    True  — PNG создан.
    False — payload не влезает ни в один QR. Штатный случай для AntiZapret
            split-конфига: AllowedIPs собирается из /etc/wireguard/ips и весит
            десятки КБ при потолке QR ~2953 байта. Вызывающий продолжает без PNG.
    QrUnavailable — библиотек QR нет вообще. Показывать это пользователю как
            «конфиг слишком большой» нельзя: причина другая и лечится иначе.
    """
    segments = qr_segments(payload)
    tmp = path + ".tmp"

    def _cleanup():
        # Устаревший PNG обязательно снести. regen_all() и _rewrite_client_confs
        # перегенерируют конфиги БЕЗ rm, а признаком свежести и в client-awg.sh
        # (`[ -f ]`), и в боте (os.path.exists) служит само наличие файла: без
        # удаления пользователю уедет QR с прошлыми ключами обфускации и прошлым
        # портом. Туннель не встанет, а в логах всё будет выглядеть успешным.
        for p in (tmp, path):
            try:
                os.remove(p)
            except OSError:
                pass

    def _overflow() -> bool:
        _cleanup()
        print("[qr] пропуск %s: не влезает в QR (%d символов)" % (path, len(payload)),
              file=sys.stderr)
        return False

    try:
        import segno
    except ImportError:
        segno = None
    else:
        # Порядок ECC только m→l. Ёмкость максимальна у самого слабого уровня
        # (версия 40: L=2953, M=2331, Q=1663, H=1273), поэтому «не влезло при l»
        # означает, что не влезет и при m/q/h — перебор в обратную сторону
        # никогда не срабатывает. m первым, чтобы у обычных конфигов не
        # проседала надёжность сканирования: при boost_error (segno включает его
        # сам) уровень — это МИНИМУМ, и на свободном символе segno его поднимет.
        for ecc in ("m", "l"):
            try:
                # kind обязателен: формат segno берёт из расширения, а у времен-
                # ного файла оно «.tmp» — без явного указания падает на любом,
                # даже совсем коротком конфиге.
                # Each item is a separate segment. Segno chooses its mode.
                segno.make(segments or payload, error=ecc).save(
                    tmp, kind="png", scale=scale, border=4 if segments else 2)
            except segno.DataOverflowError:
                continue
            os.replace(tmp, path)
            return True
        segments = compact_segments(payload)
        if segments:
            for ecc in ("m", "l"):
                try:
                    code = segno.make(segments, error=ecc, micro=False, boost_error=False)
                    code.save(tmp, kind="png", scale=scale, border=4)
                except segno.DataOverflowError:
                    continue
                os.replace(tmp, path)
                return True
        return _overflow()

    try:
        import qrcode
        from qrcode.exceptions import DataOverflowError as QrOverflow
    except ImportError:
        _cleanup()
        raise QrUnavailable("не установлены ни segno, ни qrcode")

    # box_size/border как у qrcode.make() — геометрию печати не меняем.
    for parts in (segments or [payload], compact_segments(payload)):
        if not parts:
            continue
        for level in (qrcode.constants.ERROR_CORRECT_M, qrcode.constants.ERROR_CORRECT_L):
            qr = qrcode.QRCode(version=None, error_correction=level,
                               box_size=10, border=4)
            try:
                for part in parts:
                    qr.add_data(part, optimize=0 if segments else 20)
                qr.make(fit=True)
            # Переполнение qrcode сообщает двумя способами: DataOverflowError и —
            # начиная с подбора версии в make(fit=True) — голым ValueError
            # «Invalid version (was 41, expected 1 to 40)». Ловим оба, но ТОЛЬКО
            # вокруг подбора: точно такой же ValueError умеет бросать PIL на записи,
            # причём уже ПОСЛЕ создания файла, и глушить его нельзя — иначе на диске
            # молча останется битый нулевой .png.
            except (QrOverflow, ValueError):
                continue
            # format по той же причине, что kind у segno: расширение «.tmp» для
            # PIL ничего не значит.
            qr.make_image(fill_color="black", back_color="white").save(tmp, format="PNG")
            os.replace(tmp, path)
            return True
    return _overflow()


# ── vpn:// (Amnezia VPN app) ─────────────────────────────────────────────────

def qcompress(raw: bytes) -> bytes:
    """Аналог Qt qCompress: 4 байта BE несжатой длины + zlib."""
    return struct.pack(">I", len(raw)) + zlib.compress(raw, 8)


def build_amnezia_json(conf: dict, name: str) -> dict:
    """Собрать JSON-контейнер amnezia-awg для vpn:// URI."""
    endpoint = conf["peer"].get("Endpoint", "")
    host, port = host_port(endpoint)
    dns = conf["interface"].get("DNS", "1.1.1.1, 1.0.0.1")
    dns_parts = [d.strip() for d in dns.split(",")]
    dns1 = dns_parts[0] if dns_parts else "1.1.1.1"
    dns2 = dns_parts[1] if len(dns_parts) > 1 else dns1
    mtu = conf["interface"].get("MTU", "1420")

    awg = conf["awg"]
    last_config = {
        "H1": awg.get("H1", "1"), "H2": awg.get("H2", "2"),
        "H3": awg.get("H3", "3"), "H4": awg.get("H4", "4"),
        "Jc": awg.get("Jc", "0"), "Jmin": awg.get("Jmin", "0"),
        "Jmax": awg.get("Jmax", "0"),
        "S1": awg.get("S1", "0"), "S2": awg.get("S2", "0"),
        "S3": awg.get("S3", "0"), "S4": awg.get("S4", "0"),
        "config": conf["raw"],
        "client_ip": conf["interface"].get("Address", "").split("/")[0],
        "client_priv_key": conf["interface"].get("PrivateKey", ""),
        "client_pub_key": "",
        "hostName": host, "port": int(port) if port.isdigit() else 0,
        "psk_key": conf["peer"].get("PresharedKey", ""),
        "server_pub_key": conf["peer"].get("PublicKey", ""),
        "mtu": mtu,
        # Явный список маршрутов. Без него приложение вычисляет режим туннеля по
        # тексту конфига и сравнивает его со строкой «AllowedIPs = 0.0.0.0/0, ::/0»
        # буквально — любое другое написание оно принимает за раздельное
        # туннелирование. С этим полем режим определяется однозначно.
        "allowed_ips": [a.strip() for a in
                        conf["peer"].get("AllowedIPs", "").split(",") if a.strip()],
        "persistent_keep_alive": conf["peer"].get("PersistentKeepalive", "25"),
    }
    for i in ("I1", "I2", "I3", "I4", "I5"):
        if i in awg:
            last_config[i] = awg[i]
    # Параметры AmneziaWG 3.0 кладём в last_config: приложение читает их именно
    # оттуда (AwgClientConfig::fromJson). Клиенты слоя 2.0 их просто не имеют.
    for k in ("HeaderProtectionKey", "ContentPaddingAddition", "RekeyAfterTime",
              "RekeyTimeout", "RejectAfterTime", "KeepaliveTimeout",
              "MaxHandshakeAttempts", "RandomTrailers", "DisableCookies"):
        if k in awg:
            last_config[k] = awg[k]

    # Версия протокола для приложения Amnezia VPN.
    #
    # Без этого поля приложение показывает конфиг как «AmneziaWG Legacy»:
    # при импорте vpn:// оно не вычисляет версию само, а читает готовое
    # protocol_version из контейнера (configKey::protocolVersion), и пустое
    # значение трактует как легаси. Отдельно от отображения поле влияет на то,
    # подставит ли клиент дефолты для S3/S4, если те не заданы.
    #
    # Считаем ровно по логике самого клиента (ImportController::
    # extractWireGuardConfig): есть S3 и S4 → «2», иначе только I-пакеты → «1.5».
    #
    # Версии «3» приложение пока не знает вообще (в protocolConstants.h есть
    # только 1.5 и 2), поэтому для клиентов слоя 3.0 максимум, который оно
    # способно показать, — «2»; сами v3-параметры при этом не теряются.
    has_s34 = bool(last_config.get("S3")) and bool(last_config.get("S4"))
    has_ijunk = any(last_config.get(i) for i in ("I1", "I2", "I3", "I4", "I5"))
    protocol_version = "2" if has_s34 else ("1.5" if has_ijunk else "")

    awg_container = {
        "H1": last_config["H1"], "H2": last_config["H2"],
        "H3": last_config["H3"], "H4": last_config["H4"],
        "Jc": last_config["Jc"], "Jmin": last_config["Jmin"],
        "Jmax": last_config["Jmax"],
        "S1": last_config["S1"], "S2": last_config["S2"],
        "last_config": json.dumps(last_config, ensure_ascii=False),
        "mtu": str(mtu), "port": port, "transport_proto": "udp",
        # Метка «конфиг не от мастера установки Amnezia, а свой». Без неё
        # приложение подписывает сервер как «AmneziaWG Legacy»: в
        # serverDescription.cpp имя контейнера меняется на Legacy ровно при
        # условии «контейнер amnezia-awg И isThirdPartyConfig == false».
        # Сам импорт .conf в приложении выставляет этот флаг точно так же
        # (importController.cpp), так что мы просто повторяем его поведение.
        "isThirdPartyConfig": True,
    }
    # Дублируем только явно заданные переключатели в серверной части.
    for key in ("RandomTrailers", "DisableCookies"):
        if key in last_config:
            awg_container[key] = last_config[key]
    if protocol_version:
        awg_container["protocol_version"] = protocol_version

    return {
        "containers": [{
            "container": "amnezia-awg",
            "awg": awg_container,
        }],
        "defaultContainer": "amnezia-awg",
        "description": name,
        "dns1": dns1, "dns2": dns2,
        "hostName": host,
    }


def build_vpn_uri(conf: dict, name: str) -> str:
    js = build_amnezia_json(conf, name)
    raw = json.dumps(js, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    packed = qcompress(raw)
    b64 = base64.urlsafe_b64encode(packed).decode("ascii").rstrip("=")
    return "vpn://" + b64


def decode_vpn_uri(uri: str) -> dict:
    """Обратная проверка (для self-test)."""
    b64 = uri[len("vpn://"):]
    b64 += "=" * (-len(b64) % 4)
    packed = base64.urlsafe_b64decode(b64)
    raw = zlib.decompress(packed[4:])
    return json.loads(raw)


# ── CLI ──────────────────────────────────────────────────────────────────────


# The .conf is authoritative. Never recover keys or individual I1 from a QR.
def validate_profile(text, label):
    markers = re.findall(r"(?m)^[ \t]*#\s*awg-client-preset\s*=\s*(\S*)[ \t]*$", text)
    if not markers:
        if "# awg-client-preset" in text:
            raise ValueError(f"{label}: повреждена отметка пресета")
        return
    def bad():
        raise ValueError(f"{label}: повреждены отметка пресета, MTU или параметры I1/J")
    if len(re.findall(r"(?m)^[ \t]*#[ \t]*awg-client-preset\b", text)) != 1 or len(markers) != 1 or "# awg-client-preset = " + markers[0] not in text.splitlines():
        bad()
    values = {}
    for line in text.split("[Peer]", 1)[0].splitlines():
        key, _, value = line.partition("=")
        key = key.strip()
        if key in ("MTU", "Jc", "Jmin", "Jmax", "I1", "I2", "I3", "I4", "I5"):
            if key in values:
                bad()
            values[key] = value.strip()
    packet = values.pop("I1", "")
    if values != dict(MTU="1280", Jc="0", Jmin="16", Jmax="120"):
        bad()
    import client_testa
    if markers[0] == "testa":
        if not re.fullmatch(r"<b 0x[cC][0-9a-fA-F]0000000108[0-9a-fA-F]{2388}>", packet):
            bad()
        if not client_testa.valid_initial(bytes.fromhex(packet[5:-1])):
            bad()
    else:
        if packet != client_testa.PACKETS.get(markers[0]):
            bad()


def verify_uri(uri, text, label):
    try:
        data = decode_vpn_uri(uri)
        last = json.loads(data["containers"][0]["awg"]["last_config"])
        if last["config"].replace("\r\n", "\n").strip() != text.strip():
            raise ValueError
        parsed = parse_conf(text)
        for key, value in parsed["awg"].items():
            if key in last and str(last[key]) != str(value):
                raise ValueError
        if "# awg-client-preset" in text:
            expected = build_amnezia_json(parsed, "check")
            reference = json.loads(expected["containers"][0]["awg"]["last_config"])
            if any(last.get(k) != value for k, value in reference.items() if k != "config"):
                raise ValueError
            if any(data.get(k) != expected.get(k) for k in ("dns1", "dns2", "hostName")):
                raise ValueError
    except Exception:
        raise ValueError(f"{label}: ссылка vpn:// не соответствует конфигурации. Пересоберите экспорт") from None


def put_file(path, data):
    if data is None:
        path.unlink(missing_ok=True)
        return
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        tmp = Path(stream.name)
        try:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


def qr_bytes(payload, directory):
    with tempfile.TemporaryDirectory(dir=directory) as tmp:
        image = Path(tmp) / "qr.png"
        try:
            return image.read_bytes() if write_qr(payload, str(image)) else None
        except QrUnavailable:
            return None


def publish(conf, raw, undo):
    if not raw or b"[Interface]" not in raw or b"[Peer]" not in raw:
        raise ValueError(f"{conf.name}: неполный конфиг")
    name = conf.name[:-len("-am.conf")]
    text = raw.decode().replace("\r\n", "\n")
    validate_profile(text, conf.name)
    uri = build_vpn_uri(parse_conf(text), name)
    verify_uri(uri, text, conf.name)
    changes = {conf.with_name(name + ".vpn"): (uri + "\n").encode()}
    for suffix, payload in ((".conf.png", text), (".vpn.png", uri)):
        changes[conf.with_name(name + suffix)] = qr_bytes(payload, conf.parent)
    changes[conf] = raw
    for path, data in changes.items():
        if path.is_symlink():
            raise ValueError(f"Символьная ссылка {path}")
        old = path.read_bytes() if path.exists() else None
        if old != data:
            undo.callback(put_file, path, old)
            put_file(path, data)


def tree(root, mode):
    # Historical x-vpn.png can belong to either of two clients. Recreate
    # both outputs from private configs before dropping ambiguous old caches.
    with ExitStack() as undo:
        obsolete, current = set(), set()
        for conf in sorted(root.glob("*/*-am.conf")):
            name = conf.name[:-len("-am.conf")]
            if conf.is_symlink() or conf.parent.is_symlink():
                raise ValueError(f"Символьная ссылка {conf}")
            raw = conf.read_bytes()
            text = raw.decode().replace("\r\n", "\n")
            validate_profile(text, conf.name)
            link = conf.with_name(name + ".vpn")
            if mode == "--check-profiles":
                continue
            if mode in ("--repair-tree", "--migrate-tree"):
                rebuild = mode == "--repair-tree" or not link.exists() or any(
                    conf.with_name(name + ext).exists() for ext in (".png", "-vpn.png"))
                if not rebuild:
                    try:
                        verify_uri(link.read_text().strip(), text, conf.name)
                    except ValueError:
                        rebuild = True
                if rebuild:
                    publish(conf, raw, undo)
                else:
                    # Backfill previously oversized QR without rewriting a valid
                    # legacy URI or touching the authoritative configuration.
                    image = conf.with_name(name + ".conf.png")
                    if not image.exists() and not image.is_symlink() and qr_segments(text):
                        data = qr_bytes(text, conf.parent)
                        if data is not None:
                            undo.callback(put_file, image, None)
                            put_file(image, data)
                obsolete.update(conf.with_name(name + ext) for ext in (".png", "-vpn.png"))
                current.update(conf.with_name(name + ext) for ext in (".conf.png", ".vpn.png"))
            elif link.exists():
                verify_uri(link.read_text().strip(), text, conf.name)
        for path in obsolete - current:
            if path.is_file() and not path.is_symlink():
                undo.callback(put_file, path, path.read_bytes())
                path.unlink()
        undo.pop_all()


def dns_pair(value):
    parts = [str(ipaddress.IPv4Address(x.strip())) for x in value.split(",")]
    if not 1 <= len(parts) <= 2 or any(ipaddress.ip_address(x).is_unspecified for x in parts):
        raise ValueError("Ожидались один или два IPv4-адреса DNS")
    return parts[0], parts[-1]


def setting(text, key):
    matches = re.findall(r"(?m)^[ \t]*" + re.escape(key) + r"[ \t]*=[ \t]*(.*)$", text)
    if len(matches) > 1:
        raise ValueError(f"Повтор поля {key}")
    return " ".join(shlex.split(matches[0], comments=True)) if matches else ""


def native_vpn_dns(base, wg):
    # Prefer the current upstream template over potentially stale exports.
    for files in ((wg / "templates" / name for name in ("vpn-client-am.conf", "vpn-client-wg.conf")),
                  (base / "client/wireguard/vpn").glob("*.conf")):
        answers = set()
        for conf in files:
            if not conf.is_file():
                continue
            value = setting(conf.read_text().split("[Peer]", 1)[0], "DNS")
            if value and not re.search(r"[$%{}<>]", value):
                answers.add(dns_pair(value))
        if len(answers) > 1:
            raise ValueError("У штатных VPN-профилей разные DNS. Сверьте их перед обновлением")
        if answers:
            return answers.pop()
    return None


def sync_dns(services, clients, base, wg, candidate=None):
    """Repair only the historical full-profile default. Never regenerate peers."""
    old = services.read_text() if services.exists() else ""
    text = candidate.read_text() if candidate else old
    setup = base / "setup"
    mode = setting(setup.read_text(), "VPN_DNS") if setup.is_file() else ""
    native = native_vpn_dns(base, wg) if mode == "2" else None
    if mode == "2" and not native:
        print("Нет штатного DNS полного VPN. Сохраняем прежние настройки.", file=sys.stderr)
    changed = []
    with ExitStack() as undo:
        for suffix in ("", "3", "31"):
            key = "VPN" + suffix + "_DNS"
            if not setting(text, key):
                continue
            gateway = setting(old, "AZ" + suffix + "_DNS") or setting(text, "AZ" + suffix + "_DNS")
            previous = setting(old, key)
            marker = key + "_AUTO"
            managed_dns = setting(old, marker)
            legacy = dns_pair(managed_dns or gateway)
            custom = previous and dns_pair(previous) != legacy
            # Only undo a previous automatic override on a known return to redirect mode.
            keep_auto = bool(managed_dns and mode != "1" and not native)
            desired = native
            if managed_dns and not native:
                desired = legacy if keep_auto else dns_pair(gateway)
            if custom:
                value = previous
            elif desired:
                value = ",".join(desired) if native or keep_auto else gateway
            else:
                continue
            value = ",".join(str(ipaddress.IPv4Address(v.strip())) for v in value.split(","))
            text = re.sub(r"(?m)^" + key + r"=.*$", key + "=" + value, text)
            text = re.sub(r"(?m)^" + marker + r"=.*\n?", "", text)
            if not custom and (native or keep_auto):
                text = text.rstrip("\n") + "\n" + marker + "=" + value + "\n"
            if custom or desired == legacy:
                continue
            folder = clients / ("vpn" + suffix)
            if folder.is_symlink():
                raise ValueError("Недопустимая ссылка на каталог клиентов")
            for conf in sorted(folder.glob("*-am.conf")):
                if conf.is_symlink():
                    raise ValueError("Недопустимая ссылка на конфиг")
                raw = conf.read_bytes()
                dns = setting(raw.decode().split("[Peer]", 1)[0], "DNS")
                if not dns or dns_pair(dns) != legacy:
                    continue
                new, count = re.subn(rb"(?m)^[ \t]*DNS[ \t]*=[^\r\n]*",
                                     ("DNS = " + ", ".join(desired)).encode(), raw)
                if count != 1:
                    raise ValueError(f"Неоднозначный DNS в {conf.name}")
                publish(conf, new, undo)
                changed.append(str(conf.relative_to(clients)))
        if old != text:
            put_file(services, text.encode())
        undo.pop_all()
    if native:
        print("DNS штатного полного VPN", ", ".join(native))
    if changed:
        print("Обновлён DNS. Повторно импортируйте", ", ".join(changed))


def managed():
    if len(sys.argv) in (6, 7) and sys.argv[1] == "--sync-dns":
        try:
            sync_dns(*map(Path, sys.argv[2:]))
        except (ValueError, OSError, KeyError) as exc:
            sys.exit(f"DNS: {exc}")
        return True
    if len(sys.argv) != 3 or sys.argv[1] not in ("--publish", "--repair-tree", "--check-tree", "--check-profiles", "--migrate-tree"):
        return False
    path = Path(sys.argv[2])
    try:
        if sys.argv[1] == "--publish":
            with ExitStack() as undo:
                publish(path, sys.stdin.buffer.read(), undo)
                undo.pop_all()
        else:
            tree(path, sys.argv[1])
    except (ValueError, OSError, KeyError) as exc:
        sys.exit(f"Экспорт: {exc}")
    return True

def main():
    if managed():
        return
    ap = argparse.ArgumentParser(description="AmneziaWG .conf → QR + vpn:// URI")
    ap.add_argument("conf", help="путь к клиентскому .conf")
    ap.add_argument("--name", default="", help="имя профиля (для описания)")
    ap.add_argument("--outdir", default=".", help="куда класть артефакты")
    ap.add_argument("--qr-conf", action="store_true",
                    help="QR из сырого .conf (для нативного AmneziaWG-клиента)")
    ap.add_argument("--vpn-uri", action="store_true", help="сгенерировать vpn:// URI")
    ap.add_argument("--all", action="store_true", help="всё сразу")
    ap.add_argument("--print-uri", action="store_true", help="печатать URI в stdout")
    ap.add_argument("--snapshot", action="store_true", help="проверенный комплект для выдачи")
    args = ap.parse_args()
    if args.snapshot:
        if not args.name or Path(args.name).name != args.name:
            ap.error("Некорректное имя")
        with ExitStack() as undo:
            publish(Path(args.outdir) / (args.name + "-am.conf"), Path(args.conf).read_bytes(), undo)
            undo.pop_all()
        return

    with open(args.conf, "r", encoding="utf-8") as f:
        text = f.read()
    conf = parse_conf(text)
    name = args.name or os.path.splitext(os.path.basename(args.conf))[0]
    os.makedirs(args.outdir, exist_ok=True)
    base = os.path.join(args.outdir, name)

    do_qr = args.qr_conf or args.all
    do_uri = args.vpn_uri or args.all
    qr_missing = False

    if do_qr:
        qr_path = base + ".conf.png"
        try:
            ok = write_qr(text, qr_path)
        except QrUnavailable as exc:
            qr_missing, ok = True, False
            print("[qr]  ОШИБКА окружения: %s" % exc, file=sys.stderr)
        if ok:
            print(f"[qr]  {qr_path}  (сырой .conf — AmneziaWG native / WireGuard)")
        elif not qr_missing:
            print("[qr]  пропущен: conf не влезает в QR — используйте .conf / vpn://",
                  file=sys.stderr)

    if do_uri:
        uri = build_vpn_uri(conf, name)
        with open(base + ".vpn", "w", encoding="utf-8") as f:
            f.write(uri + "\n")
        vpn_qr = base + ".vpn.png"
        try:
            ok = write_qr(uri, vpn_qr)
        except QrUnavailable as exc:
            qr_missing, ok = True, False
            print("[uri] ОШИБКА окружения: %s" % exc, file=sys.stderr)
        if ok:
            print(f"[uri] {base}.vpn  +  {vpn_qr}  (Amnezia VPN app)")
        else:
            print(f"[uri] {base}.vpn  (QR для vpn:// пропущен)", file=sys.stderr)
        if args.print_uri:
            print(uri)

    if not (do_qr or do_uri):
        print("Укажи --qr-conf / --vpn-uri / --all", file=sys.stderr)
        sys.exit(2)

    # .conf и .vpn уже на диске — клиент НЕ полусоздан, поэтому вызывающему коду
    # умирать нельзя. Но код возврата обязан быть ненулевым: на нём висят фолбэк
    # run_export() на системный python3 и подсказка «pip install segno» в боте.
    if qr_missing:
        sys.exit(3)


if __name__ == "__main__":
    main()
