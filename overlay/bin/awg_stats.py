#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
awg_stats.py — сбор и хранение статистики AmneziaWG в SQLite (низкая нагрузка).

Собирает `awg show <iface> dump` по интерфейсам antizapret/vpn, сопоставляет
peer-pubkey с именем клиента (по комментарию '# name' в серверном конфиге) и
ведёт точный учёт трафика с обработкой СБРОСА счётчиков (рестарт интерфейса
обнуляет rx/tx — считаем это новым базовым уровнем, а не отрицательным дельтой).

Схема:
  peers   (pubkey PK, name, iface, first_seen, last_seen)
  totals  (pubkey PK, rx_life, tx_life, last_rx, last_tx, last_handshake, endpoint)
  daily   (pubkey, day, rx, tx, PRIMARY KEY(pubkey, day))
  samples (ts, pubkey, rx, tx, handshake)   — сырьё для графиков, авто-прунинг

Использование:
  awg_stats.py init
  awg_stats.py poll            # один опрос (запускать по таймеру/из бота)
  awg_stats.py overview        # сводка по всем клиентам
  awg_stats.py client <name>   # детально по клиенту
  awg_stats.py client <name> vless  # оба режима одного клиента VLESS
  awg_stats.py prune [days]    # удалить сырые сэмплы старше N дней (default 14)

Онлайн = последний handshake < 180 секунд назад.
"""

import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from collections import namedtuple
from datetime import datetime, timezone

DB_PATH = os.environ.get("AWG_STATS_DB", "/opt/antizapret-awg/stats.db")
AWG_DIR = os.environ.get("AWG_DIR", "/etc/amnezia/amneziawg")
VLESS = "/usr/local/bin/az-vless"

# ── замок на состояние слоя ──────────────────────────────────────────────────
# Тот же файл, что берут awg-backup.sh и awg-client.sh: flock(1) и fcntl.flock
# — это один и тот же flock(2), они видят друг друга. Нужен, потому что
# восстановление кладёт stats.db поверх живой базы и сносит её журналы -wal
# и -shm; поллер, пишущий в этот момент, получил бы порванную базу.
AWG_LOCK = os.environ.get("AWG_LOCK", "/run/antizapret-awg.lock")


def state_lock():
    """Взять замок неблокирующе. Возвращает открытый файл или None.

    Держать его надо ровно до конца записи, поэтому файл возвращается наружу:
    закроется — отпустится. Ждать нельзя: у oneshot-юнита TimeoutStartSec по
    умолчанию 90 с, и ожидание кончилось бы SIGTERM посреди транзакции.
    """
    try:
        import fcntl
    except ImportError:          # не Linux — защищать нечего
        return None
    try:
        fh = open(AWG_LOCK, "w")
    except OSError as e:
        print("[awg-stats] не открыть %s: %s — тик без защиты" % (AWG_LOCK, e),
              file=sys.stderr)
        return None
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        raise BusyError()
    return fh


class BusyError(Exception):
    """Состояние слоя занято другой операцией — тик пропускается."""



def _have(binary: str) -> bool:
    from shutil import which
    return which(binary) is not None


def _ifaces():
    """Список опрашиваемых интерфейсов: (iface, binary, origin).

    * наш слой AmneziaWG 2.0 — интерфейсы из services.env, бинарник awg;
    * ванильный WireGuard AntiZapret — antizapret/vpn, бинарник wg.
      В parallel-режиме имена НЕ пересекаются (наши antizapret-awg/vpn-awg),
      так что оба слоя видны одновременно. wg может отсутствовать (на серверах,
      где ваниль ставит только amneziawg-tools) — тогда просто пропускаем.
    """
    env = os.path.join(AWG_DIR, "services.env")
    az, vpn, mode = "antizapret", "vpn", "replace"
    az3, vpn3, layer2 = "antizapret-awg3", "vpn-awg3", "1"
    # None означает «в services.env строки нет» — тогда решаем по факту наличия
    # конфигов. Жёсткий дефолт "0" молча выключал опрос слоя 3.0 на установках,
    # где эта строка почему-либо не записалась: карточки 3.0 оставались пустыми
    # навсегда, и понять почему было невозможно.
    layer31 = False
    layer3 = None
    try:
        for line in open(env, encoding="utf-8"):
            line = line.strip()
            if line.startswith("LAYER31="):
                layer31 = line.split("=", 1)[1].strip().strip("'\"") == "1"
            if line.startswith("AZ_IFACE="):
                az = line.split("=", 1)[1].strip().strip("'\"")
            elif line.startswith("VPN_IFACE="):
                vpn = line.split("=", 1)[1].strip().strip("'\"")
            elif line.startswith("AZ3_IFACE="):
                az3 = line.split("=", 1)[1].strip().strip("'\"")
            elif line.startswith("VPN3_IFACE="):
                vpn3 = line.split("=", 1)[1].strip().strip("'\"")
            elif line.startswith("LAYER2="):
                layer2 = line.split("=", 1)[1].strip().strip("'\"")
            elif line.startswith("LAYER3="):
                layer3 = line.split("=", 1)[1].strip().strip("'\"")
            elif line.startswith("MODE="):
                mode = line.split("=", 1)[1].strip().strip("'\"")
    except OSError:
        pass

    result = [(az, "awg", "awg2"), (vpn, "awg", "awg2")] if layer2 == "1" else []
    # слой 3.0: интерфейсы userspace-датапаса. Счётчики rx/tx/handshake amneziawg-go
    # отдаёт через тот же UAPI, что читает `awg show`, поэтому бинарник тот же.
    if layer3 is None:
        layer3 = "1" if any(os.path.exists(os.path.join(AWG_DIR, i + ".conf"))
                            for i in (az3, vpn3)) else "0"
    if layer3 == "1":
        result += [(az3, "awg", "awg3"), (vpn3, "awg", "awg3")]
    if layer31:
        result += [("az-awg31", "awg", "awg31"), ("vpn-awg31", "awg", "awg31")]
    # ванильные WG-интерфейсы добавляем только когда они НЕ совпадают с нашими
    # (в parallel/keep — не совпадают; в legacy replace наши имена = ванильные,
    #  отдельного ванильного слоя там нет). Опрашиваем через wg, если он есть.
    if mode in ("parallel", "keep") and _have("wg"):
        result += [("antizapret", "wg", "vanilla"), ("vpn", "wg", "vanilla")]
    return result


IFACES = _ifaces()
ONLINE_WINDOW = 180          # сек: свежий handshake = онлайн
SAMPLE_RETENTION_DAYS = 14

SCHEMA = """
CREATE TABLE IF NOT EXISTS peers (
    pubkey TEXT PRIMARY KEY, name TEXT, iface TEXT,
    origin TEXT DEFAULT 'awg2',
    first_seen INTEGER, last_seen INTEGER
);
CREATE TABLE IF NOT EXISTS totals (
    pubkey TEXT PRIMARY KEY, rx_life INTEGER DEFAULT 0, tx_life INTEGER DEFAULT 0,
    last_rx INTEGER DEFAULT 0, last_tx INTEGER DEFAULT 0,
    last_handshake INTEGER DEFAULT 0, endpoint TEXT
);
CREATE TABLE IF NOT EXISTS daily (
    pubkey TEXT, day TEXT, rx INTEGER DEFAULT 0, tx INTEGER DEFAULT 0,
    PRIMARY KEY (pubkey, day)
);
CREATE TABLE IF NOT EXISTS samples (
    ts INTEGER, pubkey TEXT, rx INTEGER, tx INTEGER, handshake INTEGER
);
CREATE INDEX IF NOT EXISTS idx_samples_ts ON samples(ts);
CREATE TABLE IF NOT EXISTS connections (
    pubkey TEXT, ts INTEGER, ip TEXT, rx_start INTEGER, tx_start INTEGER
);
CREATE INDEX IF NOT EXISTS idx_conn_pubkey ON connections(pubkey, ts);
CREATE TABLE IF NOT EXISTS geoip (
    ip TEXT PRIMARY KEY, city TEXT, country TEXT, isp TEXT, ts INTEGER
);
CREATE TABLE IF NOT EXISTS vless_clients (
    identity TEXT PRIMARY KEY, name TEXT NOT NULL, active INTEGER NOT NULL, seen INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS vless_cursor (
    email TEXT PRIMARY KEY, invocation TEXT NOT NULL, identity TEXT NOT NULL,
    up INTEGER NOT NULL, down INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS vless_daily (
    identity TEXT, mode TEXT, day TEXT, up INTEGER NOT NULL, down INTEGER NOT NULL, activity INTEGER,
    PRIMARY KEY(identity, mode, day)
);
"""


def db():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def init_db():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    with db() as c:
        c.executescript(SCHEMA)
        # миграция БД прошлых версий: добавить peers.origin, если её нет
        cols = [r[1] for r in c.execute("PRAGMA table_info(peers)").fetchall()]
        if "origin" not in cols:
            c.execute("ALTER TABLE peers ADD COLUMN origin TEXT DEFAULT 'awg2'")


def ingest_vless(snapshot):
    """One atomic checkpoint. Xray counters belong to an invocation and email,
    historical traffic belongs to the credential pair. Never modify AWG rows."""
    generation = snapshot["invocation"]
    users, traffic = snapshot["users"], snapshot["traffic"]
    if not re.fullmatch(r"[0-9a-f]{32}", generation) or not int(generation, 16):
        raise ValueError("invalid invocation")
    if not isinstance(users, dict) or not isinstance(traffic, dict):
        raise ValueError("invalid snapshot")
    now = int(time.time())
    day = datetime.fromtimestamp(now, timezone.utc).date().isoformat()
    init_db()
    with db() as c:
        c.execute("UPDATE vless_clients SET active=0 WHERE active=1")
        owners = {}
        for name, user in users.items():
            uid = user["identity"]
            if (not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", name)
                    or not re.fullmatch(r"[0-9a-f]{64}", uid) or type(user["active"]) is not bool):
                raise ValueError("invalid client")
            c.execute("""INSERT INTO vless_clients VALUES(?,?,?,?)
                         ON CONFLICT(identity) DO UPDATE SET name=excluded.name,
                         active=excluded.active,seen=excluded.seen""", (uid, name, user["active"], now))
            for mode in ("az", "vpn"):
                owners[name + "@" + mode] = uid
        previous = {email: (uid, up, down) for email, uid, up, down in c.execute(
            "SELECT email,identity,up,down FROM vless_cursor WHERE invocation=?", (generation,))}
        c.execute("DELETE FROM vless_cursor")
        for email, values in traffic.items():
            old_uid, old_up, old_down = previous.get(email, ("", 0, 0))
            uid = owners.get(email, old_uid)
            if not uid:  # unknown or unrelated Xray account
                continue
            up, down = values.get("uplink", 0), values.get("downlink", 0)
            if any(type(n) is not int or n < 0 for n in (up, down)):
                raise ValueError("invalid counter")
            c.execute("INSERT INTO vless_cursor VALUES(?,?,?,?,?)", (email, generation, uid, up, down))
            du = up - old_up if up >= old_up else up
            dd = down - old_down if down >= old_down else down
            if du or dd:
                c.execute("""INSERT INTO vless_daily VALUES(?,?,?,?,?,?)
                             ON CONFLICT(identity,mode,day) DO UPDATE SET
                             up=up+excluded.up,down=down+excluded.down,activity=excluded.activity""",
                          (uid, email.rsplit("@", 1)[1], day, du, dd, now))


def refresh_vless():
    if not os.path.isfile(VLESS):
        return False
    try:
        return subprocess.run([VLESS, "stats", "--record"], timeout=10, capture_output=True).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


VlessRow = namedtuple("VlessRow", "name active seen up down today activity")


def vless_rows(c, today):
    rows = c.execute("""SELECT name,active,seen,coalesce(sum(up),0),coalesce(sum(down),0),
                        coalesce(sum(CASE WHEN day=? THEN up+down END),0),max(activity)
                        FROM vless_clients LEFT JOIN vless_daily USING(identity)
                        GROUP BY identity ORDER BY active DESC,seen DESC""", (today,)).fetchall()
    return [VlessRow(*row) for row in rows]


def vless_card(c, name):
    row = c.execute("""SELECT identity,active,seen FROM vless_clients WHERE name=?
                       ORDER BY active DESC,seen DESC,rowid DESC LIMIT 1""", (name,)).fetchone()
    if not row:
        return f"📊 <b>{name}</b> · VLESS\nПока нет сохранённых показаний."
    uid, active, seen = row
    today = datetime.now(timezone.utc).date().isoformat()
    parts = dict((mode, (up, down, day, ts)) for mode, up, down, day, ts in c.execute(
        """SELECT mode,sum(up),sum(down),sum(CASE WHEN day=? THEN up+down ELSE 0 END),max(activity)
           FROM vless_daily WHERE identity=? GROUP BY mode""", (today, uid)))
    up, down, day = (sum(x[i] for x in parts.values()) for i in range(3))
    ts = max((x[3] for x in parts.values()), default=0)
    lines = [f"📊 <b>{name}</b> · VLESS" + ("" if active else " · архив"),
             f"Всего ↓{human(down)} ↑{human(up)} (Σ {human(up+down)})",
             f"Сегодня (UTC) {human(day)}", "", "↓ скачано · ↑ отправлено клиентом"]
    for mode, label in (("az", "AntiZapret"), ("vpn", "VPN (full)")):
        u, d, _, _ = parts.get(mode, (0, 0, 0, 0))
        lines.append(f"{label} ↓{human(d)} ↑{human(u)}")
    lines += ["", "Последний трафик " + dt(ts), "Снимок " + dt(seen)]
    return "\n".join(lines)


# ── маппинг pubkey → имя клиента ─────────────────────────────────────────────

WG_DIR = os.environ.get("WG_DIR", "/etc/wireguard")


def _conf_path(iface: str, origin: str) -> str:
    """Наши awg-конфиги лежат в AWG_DIR, ванильные wg — в /etc/wireguard."""
    base = WG_DIR if origin == "vanilla" else AWG_DIR
    return os.path.join(base, f"{iface}.conf")


def load_names() -> dict:
    """Серверные конфиги: '# name' (наши) или '# Client = name' (ваниль) над каждым
    [Peer] → {pubkey: (name, iface, origin)}. Ключи уникальны, коллизий нет."""
    mapping = {}
    for iface, _bin, origin in IFACES:
        path = _conf_path(iface, origin)
        if not os.path.exists(path):
            continue
        # Имя клиента может стоять ДО [Peer] (ваниль: '# Client = name', затем
        # '# PrivateKey = ...', затем [Peer]) или ПОСЛЕ (наш слой: [Peer], '# name').
        # Поэтому не сбрасываем name на [Peer]; сбрасываем ПОСЛЕ каждого PublicKey.
        name = None
        for line in open(path, encoding="utf-8", errors="ignore"):
            s = line.strip()
            if s.startswith("#") and len(s) > 1:
                c = s[1:].strip()
                low = c.lower()
                if low.startswith("privatekey") or low.startswith("presharedkey"):
                    continue                       # служебные комментарии ванили — не имя
                name = c.split("=", 1)[1].strip() if low.startswith("client =") else c
            elif s.startswith("PublicKey"):
                pk = s.split("=", 1)[1].strip()
                mapping[pk] = (name or pk[:8], iface, origin)
                name = None                        # готово к следующему peer
    return mapping


# ── парсинг awg dump ─────────────────────────────────────────────────────────

def dump_iface(iface: str, binary: str = "awg") -> str:
    try:
        return subprocess.run([binary, "show", iface, "dump"],
                              capture_output=True, text=True, timeout=15).stdout
    except Exception:  # noqa: BLE001
        return ""


def parse_dump(text: str) -> list:
    """Строки peer: pubkey psk endpoint allowed-ips handshake rx tx keepalive.
    Первая строка — сам интерфейс (пропускаем)."""
    peers = []
    for i, line in enumerate(text.splitlines()):
        f = line.split("\t")
        if i == 0 or len(f) < 8:
            continue
        peers.append({
            "pubkey": f[0], "endpoint": f[2],
            "handshake": int(f[4] or 0), "rx": int(f[5] or 0), "tx": int(f[6] or 0),
        })
    return peers


# ── опрос ────────────────────────────────────────────────────────────────────

def poll(dump_override: dict = None):
    """Один цикл сбора. dump_override={iface: dumptext} — для тестов."""
    init_db()
    names = load_names()
    now = int(time.time())
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    new_ips = set()
    with db() as c:
        for iface, binary, origin in IFACES:
            text = (dump_override[iface] if dump_override and iface in dump_override
                    else dump_iface(iface, binary))
            for p in parse_dump(text):
                pk = p["pubkey"]
                name, ifc, org = names.get(pk, (pk[:8], iface, origin))
                c.execute("""INSERT INTO peers(pubkey,name,iface,origin,first_seen,last_seen)
                             VALUES(?,?,?,?,?,?)
                             ON CONFLICT(pubkey) DO UPDATE SET name=?,iface=?,origin=?,last_seen=?""",
                          (pk, name, ifc, org, now, now, name, ifc, org, now))
                row = c.execute("SELECT last_rx,last_tx FROM totals WHERE pubkey=?",
                                (pk,)).fetchone()
                if row is None:
                    c.execute("""INSERT INTO totals(pubkey,rx_life,tx_life,last_rx,last_tx,
                                 last_handshake,endpoint) VALUES(?,?,?,?,?,?,?)""",
                              (pk, p["rx"], p["tx"], p["rx"], p["tx"],
                               p["handshake"], p["endpoint"]))
                    drx, dtx = p["rx"], p["tx"]
                else:
                    last_rx, last_tx = row
                    # сброс счётчика (рестарт iface) → дельта = текущее значение
                    drx = p["rx"] - last_rx if p["rx"] >= last_rx else p["rx"]
                    dtx = p["tx"] - last_tx if p["tx"] >= last_tx else p["tx"]
                    c.execute("""UPDATE totals SET rx_life=rx_life+?, tx_life=tx_life+?,
                                 last_rx=?, last_tx=?, last_handshake=?, endpoint=?
                                 WHERE pubkey=?""",
                              (drx, dtx, p["rx"], p["tx"], p["handshake"],
                               p["endpoint"], pk))
                if drx or dtx:
                    c.execute("""INSERT INTO daily(pubkey,day,rx,tx) VALUES(?,?,?,?)
                                 ON CONFLICT(pubkey,day) DO UPDATE SET rx=rx+?, tx=tx+?""",
                              (pk, day, drx, dtx, drx, dtx))
                c.execute("INSERT INTO samples(ts,pubkey,rx,tx,handshake) VALUES(?,?,?,?,?)",
                          (now, pk, p["rx"], p["tx"], p["handshake"]))
                # событие подключения: смена endpoint-IP или первое появление
                cur_ip = (p["endpoint"] or "").rsplit(":", 1)[0].strip("[]")
                if cur_ip and cur_ip not in ("(none)", ""):
                    last_conn = c.execute(
                        "SELECT ip FROM connections WHERE pubkey=? ORDER BY ts DESC LIMIT 1",
                        (pk,)).fetchone()
                    if last_conn is None or last_conn[0] != cur_ip:
                        c.execute("""INSERT INTO connections(pubkey,ts,ip,rx_start,tx_start)
                                     VALUES(?,?,?,?,?)""", (pk, now, cur_ip, p["rx"], p["tx"]))
                        new_ips.add(cur_ip)
        # ── OpenVPN: статус-логи AntiZapret (status-version 1). Пишем в те же
        # таблицы с origin='openvpn' и синтетическим ключом ovpn:<tunnel>:<cn>,
        # чтобы клиент получил ту же историю/гео/трафик, что и WireGuard.
        for entry in parse_openvpn_status():
            pk = f"ovpn:{entry['tunnel']}:{entry['cn']}"
            now_hs = now                       # активная сессия = «онлайн сейчас»
            c.execute("""INSERT INTO peers(pubkey,name,iface,origin,first_seen,last_seen)
                         VALUES(?,?,?,?,?,?)
                         ON CONFLICT(pubkey) DO UPDATE SET name=?,iface=?,origin=?,last_seen=?""",
                      (pk, entry["cn"], entry["tunnel"], "openvpn", now, now,
                       entry["cn"], entry["tunnel"], "openvpn", now))
            row = c.execute("SELECT last_rx,last_tx FROM totals WHERE pubkey=?",
                            (pk,)).fetchone()
            rx, tx = entry["rx"], entry["tx"]
            if row is None:
                c.execute("""INSERT INTO totals(pubkey,rx_life,tx_life,last_rx,last_tx,
                             last_handshake,endpoint) VALUES(?,?,?,?,?,?,?)""",
                          (pk, rx, tx, rx, tx, now_hs, entry["ip"]))
                drx, dtx = rx, tx
            else:
                last_rx, last_tx = row
                # OpenVPN обнуляет счётчики при переподключении → дельта=текущее
                drx = rx - last_rx if rx >= last_rx else rx
                dtx = tx - last_tx if tx >= last_tx else tx
                c.execute("""UPDATE totals SET rx_life=rx_life+?, tx_life=tx_life+?,
                             last_rx=?, last_tx=?, last_handshake=?, endpoint=?
                             WHERE pubkey=?""",
                          (drx, dtx, rx, tx, now_hs, entry["ip"], pk))
            if drx or dtx:
                c.execute("""INSERT INTO daily(pubkey,day,rx,tx) VALUES(?,?,?,?)
                             ON CONFLICT(pubkey,day) DO UPDATE SET rx=rx+?, tx=tx+?""",
                          (pk, day, drx, dtx, drx, dtx))
            c.execute("INSERT INTO samples(ts,pubkey,rx,tx,handshake) VALUES(?,?,?,?,?)",
                      (now, pk, rx, tx, now_hs))
            if entry["ip"] and entry["ip"] not in ("(none)", ""):
                last_conn = c.execute(
                    "SELECT ip FROM connections WHERE pubkey=? ORDER BY ts DESC LIMIT 1",
                    (pk,)).fetchone()
                if last_conn is None or last_conn[0] != entry["ip"]:
                    c.execute("""INSERT INTO connections(pubkey,ts,ip,rx_start,tx_start)
                                 VALUES(?,?,?,?,?)""", (pk, now, entry["ip"], rx, tx))
                    new_ips.add(entry["ip"])
    for ip in new_ips:      # гео-резолв вне транзакции (свои соединения к БД)
        geoip(ip)
    prune(SAMPLE_RETENTION_DAYS)


OVPN_STATUS_DIR = os.environ.get("AWG_OVPN_STATUS_DIR", "/etc/openvpn/server/logs")


def parse_openvpn_status() -> list:
    """Разобрать все status-логи OpenVPN AntiZapret (status-version 1).
    Возвращает [{tunnel, cn, ip, rx, tx, since}] по активным сессиям."""
    import glob as _glob
    out = []
    for path in _glob.glob(os.path.join(OVPN_STATUS_DIR, "*-status.log")):
        tunnel = os.path.basename(path).replace("-status.log", "")
        try:
            lines = open(path, encoding="utf-8", errors="ignore").read().splitlines()
        except OSError:
            continue
        in_clients = False
        for ln in lines:
            if ln.startswith("OpenVPN CLIENT LIST"):
                in_clients = True
                continue
            if ln.startswith("ROUTING TABLE") or ln.startswith("GLOBAL STATS"):
                in_clients = False
                continue
            if not in_clients or ln.startswith(("Updated", "Common Name")) or "," not in ln:
                continue
            parts = ln.split(",")
            if len(parts) < 5:
                continue
            try:
                rx, tx = int(parts[2]), int(parts[3])
            except ValueError:
                continue
            out.append({"tunnel": tunnel, "cn": parts[0],
                        "ip": parts[1].rsplit(":", 1)[0], "rx": rx, "tx": tx,
                        "since": parts[4]})
    return out


def geoip(ip: str) -> dict:
    """GeoIP через ip-api.com (бесплатно, без ключа), с кэшем в SQLite. Best-effort."""
    if not ip or ip.startswith(("10.", "192.168.", "127.")) or ip.startswith("172.16."):
        return {"city": "", "country": "", "isp": "локальный"}
    with db() as c:
        row = c.execute("SELECT city,country,isp FROM geoip WHERE ip=?", (ip,)).fetchone()
        if row:
            return {"city": row[0], "country": row[1], "isp": row[2]}
    city = country = isp = ""
    try:
        import urllib.request
        url = f"http://ip-api.com/json/{ip}?fields=city,country,isp"
        with urllib.request.urlopen(url, timeout=4) as r:
            import json as _j
            d = _j.loads(r.read().decode())
            city, country, isp = d.get("city", ""), d.get("country", ""), d.get("isp", "")
    except Exception:  # noqa: BLE001
        pass
    with db() as c:
        c.execute("""INSERT INTO geoip(ip,city,country,isp,ts) VALUES(?,?,?,?,?)
                     ON CONFLICT(ip) DO UPDATE SET city=?,country=?,isp=?,ts=?""",
                  (ip, city, country, isp, int(time.time()), city, country, isp, int(time.time())))
    return {"city": city, "country": country, "isp": isp}


def geo_str(ip: str) -> str:
    g = geoip(ip)
    parts = [x for x in (g.get("city"), g.get("country")) if x]
    loc = ", ".join(parts)
    isp = g.get("isp", "")
    if loc and isp:
        return f"{loc} · {isp}"
    return loc or isp or "?"


def prune(days: int = SAMPLE_RETENTION_DAYS):
    cutoff = int(time.time()) - days * 86400
    with db() as c:
        c.execute("DELETE FROM samples WHERE ts < ?", (cutoff,))


# ── форматирование ───────────────────────────────────────────────────────────

def human(n: int) -> str:
    n = float(n or 0)
    for u in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024:
            return f"{n:.1f}{u}" if u != "B" else f"{int(n)}B"
        n /= 1024
    return f"{n:.1f}PB"


def ago(ts: int) -> str:
    if not ts:
        return "никогда"
    d = int(time.time()) - ts
    if d < 60:
        return f"{d}с назад"
    if d < 3600:
        return f"{d//60}м назад"
    if d < 86400:
        return f"{d//3600}ч назад"
    return f"{d//86400}д назад"


# ── запросы ──────────────────────────────────────────────────────────────────

def overview() -> str:
    init_db()
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    now = int(time.time())
    with db() as c:
        rows = c.execute("""
            SELECT p.name, p.iface, p.origin, t.rx_life, t.tx_life, t.last_handshake, p.pubkey
            FROM peers p LEFT JOIN totals t ON p.pubkey=t.pubkey
            ORDER BY (t.rx_life+t.tx_life) DESC""").fetchall()
        vl = vless_rows(c, today)
        if not rows and not vl:
            return "Пока нет данных (клиенты не подключались)."
        ranked = []
        online = 0
        for name, iface, origin, rxl, txl, hs, pk in rows:
            is_on = hs and (now - hs) < ONLINE_WINDOW
            online += 1 if is_on else 0
            dot = "🟢" if is_on else "⚪️"
            # 🅰️ ваниль AntiZapret · 🅾️ наш слой 2.0 · 🅾️³ наш слой 3.0
            tag = {"vanilla": "🅰️", "awg31": "🅾️³·¹", "awg3": "🅾️³"}.get(origin, "🅾️")
            drow = c.execute("SELECT rx,tx FROM daily WHERE pubkey=? AND day=?",
                             (pk, today)).fetchone()
            td = human((drow[0] if drow else 0) + (drow[1] if drow else 0))
            ranked.append(((rxl or 0)+(txl or 0), f"{dot}{tag} {name} [{iface}]  ↓{human(rxl)} ↑{human(txl)} "
                           f"· сегодня {td} · {ago(hs)}"))
        for name, active, seen, up, down, day, ts in vl:
            label = "VLESS" if active else "VLESS · архив"
            ranked.append((up+down, f"{name} [{label}] ↓{human(up)} ↑{human(down)} "
                           f"· сегодня {human(day)} · трафик {ago(ts)}"))
        out = ["👥 Клиенты (по объёму трафика):", ""]
        if vl:
            out.append("На сервере ↓ получено от клиента, ↑ отправлено клиенту")
        out.extend(line for _, line in sorted(ranked, key=lambda row: -row[0]))
        tot = c.execute("SELECT SUM(rx_life),SUM(tx_life) FROM totals").fetchone()
        # Existing totals use the server perspective (RX from the client).
        rx = (tot[0] or 0) + sum(r.up for r in vl)
        tx = (tot[1] or 0) + sum(r.down for r in vl)
        out += ["", f"Онлайн: {online}/{len(rows)}" + (" (без VLESS)" if vl else "") +
                f" · всего ↓{human(rx)} ↑{human(tx)}"]
        if vl:
            out.append(f"VLESS · клиентов {sum(r.active for r in vl)} · снимок {dt(max(r.seen for r in vl))}")
        return "\n".join(out)


def dt(ts: int) -> str:
    """Точные дата и время (до минуты), локальное время сервера."""
    if not ts:
        return "—"
    try:
        return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")
    except Exception:  # noqa: BLE001
        return "—"


# как подписывать слой клиента в карточке
LAYER_TITLE = {"vanilla": "стоковый WG", "awg2": "AmneziaWG 2.0",
               "awg31": "AmneziaWG 3.1", "awg3": "AmneziaWG 3.x", "openvpn": "OpenVPN"}


def client(name: str, origin: str = None) -> str:
    """Карточка клиента: сводка по ВСЕМ его интерфейсам внутри слоя.

    Одно имя — это, как правило, несколько peer'ов с разными ключами. У
    ванильного AntiZapret их сразу два (antizapret и vpn), у нашего слоя тоже
    может быть два. Раньше здесь стоял `LIMIT 1` без сортировки, то есть бралась
    произвольная строка — фактически первая по rowid. Если человек ходил через
    полный VPN, а первой оказывалась запись antizapret, карточка показывала
    нули при живом трафике: ровно то, что выглядит как «статистика не работает».
    Топ-5 в информации о сервере этим не страдал, потому что считает JOIN'ом по
    всем строкам сразу.
    """
    init_db()
    now = int(time.time())
    with db() as c:
        if origin == "vless":
            return vless_card(c, name)
        if origin:
            prows = c.execute("""SELECT pubkey,iface,origin FROM peers
                                 WHERE name=? AND origin=? ORDER BY iface""",
                              (name, origin)).fetchall()
        else:
            prows = c.execute("""SELECT pubkey,iface,origin FROM peers
                                 WHERE name=? ORDER BY origin, iface""",
                              (name,)).fetchall()
        if not prows:
            if origin is None and c.execute("SELECT 1 FROM vless_clients WHERE name=?", (name,)).fetchone():
                return vless_card(c, name)
            # клиент может существовать в серверном конфиге, но ещё ни разу
            # не подключался — тогда его нет в БД статистики
            for pk2, (nm, ifc, org2) in load_names().items():
                if nm == name and (origin is None or org2 == origin):
                    layer2 = LAYER_TITLE.get(org2, "AmneziaWG 2.0")
                    return (f"📊 <b>{name}</b> [{ifc} · {layer2}] ⚪️\n"
                            "Клиент создан, но ещё ни разу не подключался —\n"
                            "статистика появится после первого handshake.")
            return f"Клиент '{name}' не найден."

        # Отсеиваем peer'ов, которых уже нет в серверных конфигах. del_client
        # не трогает stats.db, поэтому клиент, пересозданный под тем же именем,
        # тащил бы в сумму трафик своего удалённого предшественника. Если живых
        # не осталось вовсе — показываем что есть, чтобы история не пропала.
        live = set(load_names())
        alive = [p for p in prows if p[0] in live]
        if alive:
            prows = alive

        # по каждому peer'у собираем итоги, потом складываем
        per = []          # (iface, origin, rx, tx, hs, endpoint, pubkey)
        for pk, ifc, org in prows:
            r = c.execute("""SELECT rx_life,tx_life,last_handshake,endpoint
                             FROM totals WHERE pubkey=?""", (pk,)).fetchone() or (0, 0, 0, "")
            per.append((ifc, org, r[0] or 0, r[1] or 0, r[2] or 0, r[3] or "", pk))

        rx = sum(p[2] for p in per)
        tx = sum(p[3] for p in per)
        hs = max(p[4] for p in per)
        is_on = hs and (now - hs) < ONLINE_WINDOW
        # адрес и слой берём у самого свежего peer'а — именно через него человек
        # ходит сейчас (или ходил последним)
        live = max(per, key=lambda p: p[4])
        cur_ip = (live[5] or "").rsplit(":", 1)[0].strip("[]")
        layer = LAYER_TITLE.get(live[1], "AmneziaWG 2.0")
        ifaces = "+".join(dict.fromkeys(p[0] for p in per))

        out = [f"📊 <b>{name}</b> [{ifaces} · {layer}] {'🟢 онлайн' if is_on else '⚪️ офлайн'}",
               f"Последняя активность: {dt(hs)} ({ago(hs)})",
               f"Всего трафика: ↓{human(rx)} ↑{human(tx)} (Σ {human(rx + tx)})"]

        # разбивка по интерфейсам — без неё непонятно, каким конфигом человек
        # реально пользуется, а какой лежит мёртвым грузом
        if len(per) > 1:
            out.append("По интерфейсам:")
            for ifc, org, prx, ptx, phs, _ep, _pk in sorted(per, key=lambda p: -(p[2] + p[3])):
                mark = "🟢" if phs and (now - phs) < ONLINE_WINDOW else ("·" if phs else "⚪️")
                tail = "" if phs else " — ни разу не подключался"
                out.append(f"  {mark} {ifc}: ↓{human(prx)} ↑{human(ptx)}{tail}")

        conn = c.execute("""SELECT ts,ip,rx_start,tx_start FROM connections
                            WHERE pubkey=? ORDER BY ts DESC LIMIT 1""", (live[6],)).fetchone()
        if conn and is_on:
            srx = max(0, live[2] - conn[2]); stx = max(0, live[3] - conn[3])
            out.append(f"Сессия с {dt(conn[0])}: ↓{human(srx)} ↑{human(stx)}")
        if cur_ip:
            out.append(f"IP сейчас: <code>{cur_ip}</code> · {geo_str(cur_ip)}")

        # история подключений — общая по всем ключам клиента
        marks = ",".join("?" for _ in per)
        conns = c.execute(f"""SELECT ts,ip FROM connections WHERE pubkey IN ({marks})
                              ORDER BY ts DESC LIMIT 10""",
                          tuple(p[6] for p in per)).fetchall()
        if conns:
            out.append("\n🔌 Подключения (последние 10):")
            for ts, ip in conns:
                out.append(f"  {dt(ts)} · <code>{ip}</code> · {geo_str(ip)}")
        return "\n".join(out)


def _cpu_pct():
    try:
        def snap():
            with open("/proc/stat") as stream:
                f = stream.readline().split()[1:]
            v = list(map(int, f)); idle = v[3] + v[4]; return sum(v), idle
        t1, i1 = snap(); time.sleep(0.3); t2, i2 = snap()
        dt = t2 - t1; di = i2 - i1
        return 100.0 * (dt - di) / dt if dt else 0.0
    except Exception:  # noqa: BLE001
        return 0.0


def _mem():
    try:
        m = {}
        with open("/proc/meminfo") as stream:
            for line in stream:
                k, v = line.split(":"); m[k] = int(v.split()[0]) * 1024
        total = m["MemTotal"]; avail = m.get("MemAvailable", m["MemFree"])
        return total, total - avail
    except Exception:  # noqa: BLE001
        return 0, 0


def _uptime():
    try:
        with open("/proc/uptime") as stream:
            s = int(float(stream.read().split()[0]))
        d, s = divmod(s, 86400); h, s = divmod(s, 3600); m = s // 60
        return f"{d}д {h}ч {m}м"
    except Exception:  # noqa: BLE001
        return "?"


def server_info() -> str:
    init_db()
    now = int(time.time())
    load = "?"
    try:
        with open("/proc/loadavg") as stream:
            load = " / ".join(stream.read().split()[:3])
    except Exception:  # noqa: BLE001
        pass
    cpu = _cpu_pct()
    mtot, muse = _mem()
    try:
        st = os.statvfs("/"); dtot = st.f_blocks * st.f_frsize; dfree = st.f_bfree * st.f_frsize
        dpct = 100.0 * (dtot - dfree) / dtot if dtot else 0
    except Exception:  # noqa: BLE001
        dtot = dpct = 0
    with db() as c:
        # Считаем людей и конфиги отдельно, и только тех, кто реально есть в
        # серверных конфигах. Раньше здесь стоял COUNT(*) по peers: он считал
        # строки, а строк у одного человека несколько (ваниль заводит клиента
        # сразу в antizapret и vpn), да ещё и удалённые клиенты остаются в базе
        # навсегда — del_client её не чистит. На сервере с 85 людьми выходило 126.
        live = load_names()                      # pubkey -> (name, iface, origin)
        total_configs = len(live)
        total_clients = len({v[0] for v in live.values()})
        if live:
            marks = ",".join("?" for _ in live)
            online = len({live[pk][0] for (pk,) in c.execute(
                f"SELECT pubkey FROM totals WHERE last_handshake > ? "
                f"AND pubkey IN ({marks})",
                (now - ONLINE_WINDOW, *live)).fetchall()})
        else:
            # конфиги не прочитались — честнее показать счётчик по базе, чем ноль
            total_configs = total_clients = c.execute(
                "SELECT COUNT(*) FROM peers").fetchone()[0]
            online = c.execute("SELECT COUNT(*) FROM totals WHERE last_handshake > ?",
                               (now - ONLINE_WINDOW,)).fetchone()[0]
        tot = c.execute("SELECT SUM(rx_life),SUM(tx_life) FROM totals").fetchone()
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        d24 = c.execute("SELECT SUM(rx),SUM(tx) FROM daily WHERE day=?", (day,)).fetchone()
        top = c.execute("""SELECT p.name, (t.rx_life+t.tx_life) tot FROM peers p
                           JOIN totals t ON p.pubkey=t.pubkey ORDER BY tot DESC LIMIT 5""").fetchall()
        vl = vless_rows(c, day)
    active = [r for r in vl if r.active]
    recent = sum(bool(r.activity and now-r.activity < ONLINE_WINDOW) for r in active)
    total_clients += len(active)
    total_configs += 2 * len(active)
    volume = sum(r.up+r.down for r in vl)
    vl_today = sum(r.today for r in vl)
    tot_all = human(sum(n or 0 for n in tot) + volume)
    d24_all = human(sum(n or 0 for n in d24) + vl_today)
    top += [(r.name + (" · VLESS" if r.active else " · VLESS, архив"), r.up+r.down)
            for r in vl if r.up+r.down]
    top = sorted(top, key=lambda r: -r[1])[:5]
    count = f"👥 Клиентов: {total_clients}"
    if total_configs != total_clients:
        count += f" ({total_configs} конфигов)"
    out = [
        "🖥 <b>Сервер</b>",
        f"CPU {cpu:.1f}% · RAM {100.0*muse/mtot if mtot else 0:.0f}% "
        f"({human(muse)} / {human(mtot)})",
        f"Диск {dpct:.0f}% · аптайм {_uptime()}",
        f"Load avg: {load}",
        "",
        count + f" · онлайн {online}" + (" (без VLESS)" if vl else ""),
        f"Сегодня (UTC) {d24_all} · всего {tot_all}",
    ]
    if vl:
        out += [f"VLESS · клиентов {len(active)} · активны за 3 мин {recent}",
                f"Сегодня {human(vl_today)} · всего {human(volume)}",
                f"Последний снимок VLESS {dt(max(r.seen for r in vl))}"]
    if top:
        out.append("\n🔝 Топ-5 по трафику:")
        for nm, tt in top:
            out.append(f"  {nm} — {human(tt)}")
    return "\n".join(out)


# ── CLI ──────────────────────────────────────────────────────────────────────

def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "overview"
    warning = ""
    needs_vless = cmd in ("poll", "overview", "server") or (
        cmd == "client" and (len(sys.argv) == 3 or sys.argv[3:4] == ["vless"]))
    if needs_vless and os.path.isfile(VLESS):
        if not refresh_vless():
            warning = "⚠️ Нет свежего снимка VLESS. Показаны сохранённые данные. Проверьте az-vless stats --record."
    if cmd == "ingest-vless":
        snapshot = json.load(sys.stdin)
        fh = state_lock()
        if fh is None:
            raise BusyError()
        with fh:
            ingest_vless(snapshot)
        print("saved")
        return
    if cmd == "init":
        init_db(); print(f"DB готова: {DB_PATH}")
    elif cmd == "poll":
        # Пропустить тик безопасно: следующий придёт через минуту, а счётчики
        # берутся из ядра нарастающим итогом, не из разницы с прошлым тиком.
        try:
            fh = state_lock()
        except BusyError:
            print("[awg-stats] состояние слоя занято — пропускаю тик", file=sys.stderr)
            return
        try:
            poll()
        finally:
            if fh is not None:
                fh.close()
    elif cmd == "overview":
        print(overview())
    elif cmd == "server":
        print(server_info())
    elif cmd == "client":
        if len(sys.argv) > 2:
            org = sys.argv[3] if len(sys.argv) > 3 else None
            print(client(sys.argv[2], org))
        else:
            print("Укажи имя клиента")
    elif cmd == "prune":
        prune(int(sys.argv[2]) if len(sys.argv) > 2 else SAMPLE_RETENTION_DAYS)
    else:
        print(__doc__)
    if warning:
        print(warning, file=sys.stderr if cmd == "poll" else sys.stdout)


if __name__ == "__main__":
    main()
