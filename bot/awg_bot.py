#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
awg_bot.py — Telegram-бот управления AntiZapret-AWG (слои 2.0 и 3.0).
Полностью кнопочный (единственная команда /start). Старается жить одним
сообщением: каждое нажатие РЕДАКТИРУЕТ текущее сообщение, а не шлёт новое.
Файлы (конфиги/QR/бэкап) — отдельными сообщениями (их редактировать нельзя).
"""

import asyncio
from pathlib import Path
import tempfile
import glob
import html
import json
import os
import re
import shlex
import socket
import subprocess
import sys
import time
from urllib.parse import parse_qs, urlsplit

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import (
    Message, FSInputFile, CallbackQuery,
    InlineKeyboardMarkup, InlineKeyboardButton,
)

TOKEN = os.environ.get("AWG_BOT_TOKEN", "")
ADMINS = {int(x) for x in os.environ.get("AWG_BOT_ADMINS", "").replace(" ", "").split(",") if x}
CLIENT_SH = os.environ.get("AWG_CLIENT_SH", "/usr/local/bin/awg-client")
OBF_SH = os.environ.get("AWG_OBF_SH", "/usr/local/bin/awg-obfuscation")
BACKUP_SH = os.environ.get("AWG_BACKUP_SH", "/usr/local/bin/awg-backup")
UPSTREAM_SH = os.environ.get("AWG_UPSTREAM_CLIENT_SH", "/root/antizapret/client.sh")
CLIENT_DIR = os.environ.get("AWG_CLIENT_DIR", "/opt/antizapret-awg/clients")
OVPN_DIR = os.environ.get("AWG_OVPN_DIR", "/root/antizapret/client/openvpn")
STATS_PY = os.environ.get("AWG_STATS_PY", "/opt/antizapret-awg/awg_stats.py")
EXPORT_PY = os.environ.get("AWG_EXPORT_PY", "/opt/antizapret-awg/awg-export.py")
VENV_PY = os.environ.get("AWG_VENV_PY", "/opt/antizapret-awg/venv/bin/python")
RUNNER_PY = os.environ.get("AWG_RUNNER_PY", "/opt/antizapret-awg/az_setup_runner.py")
DOALL_SH = os.environ.get("AWG_DOALL_SH", "/root/antizapret/doall.sh")
SERVICES_ENV = os.environ.get("AWG_SERVICES_ENV", "/etc/amnezia/amneziawg/services.env")
STATUS_FILE = os.environ.get("AWG_UPDATE_STATUS", "/opt/antizapret-awg/az-update-status.json")
INSTALL_SH_URL = os.environ.get(
    "AWG_INSTALL_SH_URL",
    "https://raw.githubusercontent.com/blindtechnique/az-awg2/main/install.sh")
LOG_DIR = "/var/log"

if not TOKEN or not ADMINS:
    print("AWG_BOT_TOKEN и AWG_BOT_ADMINS обязательны (systemd Environment=)", file=sys.stderr)
    sys.exit(1)

# ванильный AntiZapret кладёт junk-only «-am» конфиги сюда (client.sh опция 4)
VANILLA_AM_DIR = os.environ.get("AWG_VANILLA_AM_DIR", "/root/antizapret/client/amneziawg")
# client.sh не рассчитан на параллельные вызовы (бот + админ-панель) — сериализуем
CLIENT_SH_LOCK = os.environ.get("AWG_CLIENT_SH_LOCK", "/run/antizapret-client.lock")

NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
PY = VENV_PY if os.path.exists(VENV_PY) else "python3"
bot = Bot(TOKEN)
dp = Dispatcher(storage=MemoryStorage())
_pending_restore = set()


class Flow(StatesGroup):
    name = State()
    azcfg_input = State()
    vless_name = State()
    vless_access = State()
    vless_setting = State()
    vless_probe = State()


# какой config-файл AntiZapret редактирует админ (chat_id → имя файла)
_azcfg_edit = {}


UPDATE_UNIT = "az-awg-update"
UPDATE_LOG = f"{LOG_DIR}/az-awg-update.log"
UPDATE_STATUS = STATUS_FILE + ".safe"
UPDATE_ROOT = Path("/opt/antizapret-awg")
UPDATE_CLI = "/usr/local/bin/az-awg2-update"
OFFICIAL = "https://raw.githubusercontent.com/blindtechnique/az-awg2/"
UPDATE_LABELS = {
    "starting": "⏳ Загружаю обновление и готовлю резервную копию.",
    "updating": "⏳ Копия проверена. Обновляю сервер.",
    "checking": "🔎 Проверяю настройки, службы и туннели.",
    "recovering": "↩️ Проверка или установка не прошла. Возвращаю предыдущую версию.",
    "ok": "✅ Обновление установлено. Проверка пройдена.",
    "rolled_back": "↩️ Обновление отменено. Предыдущая версия восстановлена и проверена.",
    "recovery_failed": "🚨 Откат или повторная проверка не завершились успешно. Проверьте сервер по SSH.",
    "unknown": "⚠️ Нет подтверждения успешного обновления. Проверьте журнал на сервере.",
}
FINAL_CODES = {"ok": 0, "rolled_back": 2, "recovery_failed": 3}


def save_update(data):
    data = dict(data, time=int(time.time()))
    with tempfile.NamedTemporaryFile("w", dir=Path(UPDATE_STATUS).parent, delete=False) as f:
        json.dump(data, f)
    try:
        os.replace(f.name, UPDATE_STATUS)
    finally:
        Path(f.name).unlink(missing_ok=True)


def read_update():
    try:
        data = json.loads(Path(UPDATE_STATUS).read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def update_text(data):
    if not data:
        return "Пока нет сведений об обновлении через бота."
    phase = data.get("phase")
    if phase not in FINAL_CODES and phase != "unknown" and not unit_active(UPDATE_UNIT):
        phase = "unknown"
    lines = [UPDATE_LABELS.get(phase, UPDATE_LABELS["unknown"])]
    if data.get("time"):
        lines.append(time.strftime("%d.%m.%Y %H:%M:%S UTC", time.gmtime(data["time"])))
    if data.get("backup"):
        lines.append("Архив на VPS\n<code>" + html.escape(str(data["backup"])) + "</code>")
    lines.append("Журнал на VPS\n<code>" + UPDATE_LOG + "</code>")
    return "\n\n".join(lines)


def start_update():
    # A separate service keeps the running Python process alive when the bot
    # is replaced or rolled back. systemd also rejects concurrent starts.
    if not (UPDATE_ROOT / "bot.env").is_file():
        return "Не найден bot.env. Сначала обновите сервер по SSH."
    if unit_active(UPDATE_UNIT):
        return "Обновление уже выполняется. Откройте результат через несколько минут."
    try:
        fd = os.open(UPDATE_LOG, os.O_CREAT | os.O_APPEND | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        try:
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
    except OSError:
        return "Не удалось открыть журнал обновления на VPS."
    rc, _, _ = run(["systemd-run", "--collect", "--unit=" + UPDATE_UNIT,
                    "-p", "Type=exec", "-p", f"EnvironmentFile={UPDATE_ROOT}/bot.env",
                    "-p", "StandardOutput=append:" + UPDATE_LOG,
                    "-p", "StandardError=append:" + UPDATE_LOG,
                    "--", sys.executable, os.path.abspath(__file__), "--update-worker"], timeout=30)
    if rc:
        return "Не удалось подтвердить запуск. Проверьте на VPS командой systemctl status az-awg-update."
    return "⏳ Обновление запущено. Бот может перезапуститься. Итог придёт отдельным сообщением."


def run_update():
    # Credentials are read by systemd, never passed on the command line or to git.
    env = {k: v for k, v in os.environ.items() if k not in ("AWG_BOT_TOKEN", "AWG_BOT_ADMINS")}
    env["AWG_UPDATE_RESULT"] = UPDATE_STATUS

    def execute(args):
        return subprocess.run(args, stdin=subprocess.DEVNULL, env=env).returncode

    if INSTALL_SH_URL.startswith(OFFICIAL) and INSTALL_SH_URL.endswith("/install.sh"):
        # Prefer the channel recorded by the last installation over an old bot URL.
        branch_file = UPDATE_ROOT / ".layer-branch"
        branch = (branch_file.read_text().strip() if branch_file.is_file()
                  else INSTALL_SH_URL[len(OFFICIAL):-len("/install.sh")])
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]*", branch):
            raise ValueError("Недопустимая ветка")
        return execute([UPDATE_CLI, branch])
    # Keep explicitly configured mirrors. Never fall back to plain --update.
    with tempfile.TemporaryDirectory() as work:
        script = Path(work) / "install.sh"
        if execute(["curl", "-fsSL", "-o", str(script), "--", INSTALL_SH_URL]):
            return 1
        if "# AWG_SAFE_UPDATE_API=1" not in script.read_text().splitlines() or execute(["bash", "-n", str(script)]):
            print("Установщик не подтвердил поддержку отката и отчёта для бота.", flush=True)
            return 1
        return execute(["bash", str(script), "--safe-update"])


async def notify_update(text):
    pending = set(ADMINS)
    for attempt in range(30):
        for admin in list(pending):
            try:
                await bot.send_message(admin, text, parse_mode="HTML")
            except Exception:
                continue
            pending.remove(admin)
        if not pending:
            return
        if attempt < 29:
            await asyncio.sleep(10)
    print("Не всем администраторам удалось отправить результат. Он доступен в меню.", flush=True)


async def update_worker():
    save_update({"phase": "starting"})
    try:
        rc = await asyncio.to_thread(run_update)
    except (OSError, ValueError) as exc:
        print("Ошибка запуска обновления — " + type(exc).__name__, flush=True)
        rc = 1
    data = read_update()
    # A failed download or invalid argument can also exit with 2 or 3.
    # Require both the installer's explicit outcome and the corresponding exit code.
    if FINAL_CODES.get(data.get("phase")) != rc:
        data["phase"] = "unknown"
        rc = 1
    save_update(data)
    await notify_update(update_text(data))
    return rc


async def worker_main():
    try:
        return await update_worker()
    finally:
        await bot.session.close()


def is_admin(cid: int) -> bool:
    return cid in ADMINS


def run(cmd: list, timeout: int = 180, env: dict = None) -> tuple:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True,
                           timeout=timeout, stdin=subprocess.DEVNULL, env=env)
        return p.returncode, p.stdout.strip(), p.stderr.strip()
    except subprocess.TimeoutExpired:
        return 1, "", "timeout"
    except Exception as e:  # noqa: BLE001
        return 1, "", str(e)


def vanilla_file_base(name: str) -> str:
    """Реплика логики FILE_NAME из ванильного client.sh (строки 49-51):
    из ИМЕНИ клиента срезаются префиксы antizapret-/vpn- (последовательно),
    а к имени ФАЙЛА ваниль приклеивает '-(SERVER_HOST)'. Поэтому клиент
    'antizapret-client' лежит в файле 'antizapret-client-(домен)-am.conf'."""
    if name.startswith("antizapret-"):
        name = name[len("antizapret-"):]
    if name.startswith("vpn-"):
        name = name[len("vpn-"):]
    return name


def find_vanilla_file(directory: str, svc: str, name: str, suffix: str):
    """Найти файл стокового клиента: сперва точное имя с '-(хост)', затем без
    суффикса (старые версии ванили). Возвращает путь или None."""
    base = vanilla_file_base(name)
    for pat in (f"{svc}-{base}-(*){suffix}", f"{svc}-{base}{suffix}"):
        found = sorted(glob.glob(os.path.join(directory, svc, pat)))
        if found:
            return found[0]
    return None


def run_client_sh(args: list, timeout: int = 300) -> tuple:
    """Вызвать ванильный client.sh под flock — client.sh переписывает
    /etc/wireguard/*.conf и chmod 600 на каждом вызове, поэтому параллельный
    запуск (бот + админ-панель) может побить файлы. flock -w ждёт до 30с."""
    if os.path.exists("/usr/bin/flock") or os.path.exists("/bin/flock"):
        return run(["flock", "-w", "30", CLIENT_SH_LOCK, UPSTREAM_SH, *args], timeout)
    return run([UPSTREAM_SH, *args], timeout)


def vanilla_wg_names() -> list:
    """Ванильные WG/AmneziaWG клиенты — источник истины client.sh 6."""
    rc, out, _ = run_client_sh(["6"], timeout=60)
    names = []
    for s in out.splitlines():
        s = s.strip()
        # client.sh 6 печатает имена клиентов; фильтруем служебные строки
        if NAME_RE.match(s) and s not in ("antizapret", "vpn"):
            names.append(s)
    return names


OVPN_STATUS_DIR = os.environ.get("AWG_OVPN_STATUS_DIR", "/etc/openvpn/server/logs")
OVPN_STATUS_FILES = ["antizapret-udp-status.log", "antizapret-tcp-status.log",
                     "vpn-udp-status.log", "vpn-tcp-status.log"]


def _human_bytes(n: int) -> str:
    f = float(n)
    for u in ("B", "KB", "MB", "GB", "TB"):
        if f < 1024 or u == "TB":
            return f"{int(f)}B" if u == "B" else f"{f:.1f}{u}"
        f /= 1024
    return f"{f:.1f}TB"


def ovpn_status(name: str) -> str:
    """Статистика OpenVPN-клиента из status-логов AntiZapret (status-version 1).
    Секция CLIENT LIST: Common Name,Real Address,Bytes Received,Bytes Sent,
    Connected Since. Клиент может быть в нескольких файлах (udp/tcp ×
    antizapret/vpn) — суммируем и показываем, где подключён. История по
    OpenVPN не ведётся: статус-файл содержит только активные сессии."""
    import glob as _glob
    total_rx = total_tx = 0
    sessions = []
    files = [os.path.join(OVPN_STATUS_DIR, f) for f in OVPN_STATUS_FILES]
    files += _glob.glob(os.path.join(OVPN_STATUS_DIR, "*-status.log"))
    seen = set()
    for path in files:
        if path in seen or not os.path.exists(path):
            continue
        seen.add(path)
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
            if len(parts) < 5 or parts[0] != name:
                continue
            try:
                rx, tx = int(parts[2]), int(parts[3])
            except ValueError:
                continue
            total_rx += rx
            total_tx += tx
            sessions.append((tunnel, parts[1].rsplit(":", 1)[0], parts[4], rx, tx))

    if not sessions:
        return (f"📄 <b>{name}</b> · OpenVPN ⚪️ офлайн\n"
                "Сейчас не подключён. OpenVPN показывает статистику только по "
                "активным сессиям — история не сохраняется.")
    out = [f"📄 <b>{name}</b> · OpenVPN 🟢 онлайн",
           f"Трафик сессий: ↓{_human_bytes(total_rx)} ↑{_human_bytes(total_tx)}", ""]
    for tunnel, ip, since, rx, tx in sessions:
        out.append(f"🔌 {tunnel} · <code>{ip}</code> · с {since}\n"
                   f"    ↓{_human_bytes(rx)} ↑{_human_bytes(tx)}")
    return "\n".join(out)


def stats(*a) -> str:
    rc, out, err = run([PY, STATS_PY, *a])
    return out or err or "нет данных"


def server_host() -> str:
    try:
        for line in open("/root/antizapret/setup", encoding="utf-8"):
            if line.startswith("WIREGUARD_HOST="):
                h = line.split("=", 1)[1].strip().strip("'\"")
                if h:
                    return h
    except OSError:
        pass
    try:
        return socket.gethostname()
    except Exception:  # noqa: BLE001
        return "server"


# ── фоновые долгие операции (systemd-run: переживают рестарт бота) ──────────

def obf_env() -> dict:
    """awg-obfuscation.sh по умолчанию смотрит на antizapret.conf/vpn.conf,
    а в parallel-режиме серверные конфиги зовутся antizapret-awg/vpn-awg —
    передаём точные пути из services.env."""
    env = dict(os.environ)
    az, vpn = "antizapret", "vpn"
    az3, vpn3 = "antizapret-awg3", "vpn-awg3"
    try:
        for line in open(SERVICES_ENV, encoding="utf-8"):
            line = line.strip()
            if line.startswith("AZ_IFACE="):
                az = line.split("=", 1)[1].strip("'\"")
            elif line.startswith("VPN_IFACE="):
                vpn = line.split("=", 1)[1].strip("'\"")
            elif line.startswith("AZ3_IFACE="):
                az3 = line.split("=", 1)[1].strip("'\"")
            elif line.startswith("VPN3_IFACE="):
                vpn3 = line.split("=", 1)[1].strip("'\"")
    except OSError:
        pass
    env["AWG_AZ_CONF"] = f"/etc/amnezia/amneziawg/{az}.conf"
    env["AWG_VPN_CONF"] = f"/etc/amnezia/amneziawg/{vpn}.conf"
    # слой 3.0 — свои интерфейсы и свой профиль (файлы obfuscation3.*)
    env["AWG3_AZ_CONF"] = f"/etc/amnezia/amneziawg/{az3}.conf"
    env["AWG3_VPN_CONF"] = f"/etc/amnezia/amneziawg/{vpn3}.conf"
    return env


# пресеты те же, что предлагает установщик; router и low объявлены без
# header protection, паддинга и таймингов — на слое 3.0 это означает, что
# он обфусцирует ровно как 2.0
OBF_PRESETS = ("router", "low", "medium", "high", "paranoid")
# исход операции пишется сюда: /run очищается при перезагрузке, и старый
# результат не притворится свежим
OBF_RESULT_FILE = "/run/awg-obf-reconf.result"
OBF_WEAK_FOR_V3 = ("router", "low")


def layer_client_count(v3: bool):
    """Сколько ЛЮДЕЙ потеряют доступ при смене профиля этого слоя.

    None — определить не удалось. Это не то же самое, что «клиентов нет».

    Считаем имена, а не конфиги: у одного человека их обычно два (split и
    полный туннель), и «сломается 2 конфига» звучит совсем не так, как
    «сломается доступ у одного человека»."""
    names = set()
    for svc in (("antizapret3", "vpn3") if v3 else ("antizapret", "vpn")):
        # rc проверяем: awg_names его отбрасывает, и любая ошибка давала
        # успокоительный ноль ровно тогда, когда со слоем что-то не так
        rc, out, _ = run([CLIENT_SH, "list", svc])
        if rc != 0:
            return None
        names.update(s.strip() for s in out.splitlines() if NAME_RE.match(s.strip()))
    return len(names)


def obf_apply_cmd(v3: bool, preset: str = "", tpl: str = "", mode: str = "", parallel=False) -> list:
    """Команда для transient-юнита: сменить профиль слоя и перевыпустить конфиги.

    systemd-run НЕ наследует окружение бота, поэтому пути к серверным конфигам
    передаём в самой командной строке. Без них awg-obfuscation.sh пойдёт в
    antizapret.conf/vpn.conf ванильного AntiZapret и перепишет чужой слой.

    regen-all не выполняется, если профиль не лёг на сервер вовсе: иначе
    клиентам раздались бы конфиги от профиля, которого там нет. А вот при коде 3
    («в файлы легло, до туннеля не доехало») он нужен: конфиг сервера уже
    изменился, и клиенты обязаны за ним последовать.

    Исход пишется в файл, а не в лог: юнит запущен с --collect и до опроса не
    доживает, а хвост лога забивает regen-all — по строке на каждый конфиг.
    """
    env = obf_env()
    keys = ("AWG3_AZ_CONF", "AWG3_VPN_CONF") if v3 else ("AWG_AZ_CONF", "AWG_VPN_CONF")
    parts = ["%s=%s" % (k, shlex.quote(env[k])) for k in keys]
    parts.append(shlex.quote(OBF_SH))
    if v3:
        parts.append("--v3")
    # --regenerate обязателен даже при смене пресета. Без него host, MTU и fp
    # берутся из дефолтов скрипта, и первая же смена профиля из бота стирает
    # Endpoint и MTU, записанные установщиком. Явный --preset при этом сильнее
    # сохранённого — ради этого и делался приоритет флагов.
    if parallel:
        # Ignore legacy interface overrides. --v31 resolves only its own targets.
        parts = [shlex.quote(OBF_SH), "--v31"]
    parts.append("--regenerate")
    if preset:
        parts += ["--preset", shlex.quote(preset)]
        if tpl and tpl != "auto":
            parts += ["--template", shlex.quote(tpl)]
    if mode:
        if not v3 or mode not in ("on", "omit"):
            raise ValueError("Неизвестный режим awg3")
        parts += ["--random-trailers", mode, "--disable-cookies", mode]
    parts.append("--apply")
    r = shlex.quote(OBF_RESULT_FILE)
    # Код 3 от обфускатора = «в файлы легло, до туннеля не доехало». Клиентам
    # всё равно надо раздать то, что теперь в конфиге сервера, поэтому regen-all
    # выполняется и здесь — но исход помечается отдельно.
    return ["bash", "-c", "\n".join([
        ": > " + r,
        " ".join(parts),
        "rc=$?",
        'if [ "$rc" = 0 ]; then ph=applied',
        'elif [ "$rc" = 3 ]; then ph=unconfirmed',
        "else echo result=apply_failed > " + r + "; exit 1",
        "fi",
        "if " + shlex.quote(CLIENT_SH) + " regen-all " + ("awg31" if parallel else "awg3" if v3 else "awg2") + "; then echo result=$ph > " + r,
        "else echo result=regen_failed > " + r + "; exit 1",
        "fi",
    ])]


def obf_result() -> str:
    """Исход операции — из файла, а не из хвоста лога.

    regen-all печатает по строке на каждый клиентский конфиг: на сотне людей
    это сотни строк ПОСЛЕ предупреждений обфускатора, и предупреждения
    гарантированно выпадают из окна лога. Кода возврата тоже не остаётся —
    юнит запущен с --collect и до опроса не доживает."""
    try:
        for line in open(OBF_RESULT_FILE, encoding="utf-8"):
            if line.startswith("result="):
                return line.split("=", 1)[1].strip()
    except OSError:
        pass
    return ""


def obf_result_note(res: str, ver: str, logf: str) -> str:
    if res == "applied":
        return (f"✅ Профиль слоя {ver} применён, конфиги клиентов пересозданы.\n"
                f"⚠️ Каждому клиенту слоя {ver} нужно заново скачать и импортировать "
                f"конфиг.\nПорты и ключи не менялись.")
    if res == "unconfirmed":
        return (f"⚠️ Профиль записан и конфиги пересозданы, но демон не подтвердил "
                f"параметры 3.0 — туннель может работать как 2.0.\nЛог: {logf}")
    if res == "regen_failed":
        return (f"❌ Сервер уже на новом профиле, а конфиги клиентов пересоздать не "
                f"удалось: клиенты слоя {ver} сейчас без связи.\n"
                f"Повтори вручную: <code>awg-client regen-all</code>\nЛог: {logf}")
    if res == "apply_failed":
        return (f"❌ Профиль не применён. Конфиги клиентов НЕ трогались.\nЛог: {logf}")
    return (f"❓ Операция завершилась, но исход неизвестен (юнит убит?).\n"
            f"Проверь состояние: 🩺 Диагностика.\nЛог: {logf}")


def unit_active(unit: str) -> bool:
    rc, out, _ = run(["systemctl", "is-active", unit], timeout=10)
    return out.strip() in ("active", "activating")


def start_bg_unit(unit: str, cmd: list, logfile: str) -> tuple:
    """Запустить команду фоновым transient-юнитом с логом в файл.
    systemd-run --collect убирает юнит после завершения (даже failed)."""
    if unit_active(unit):
        return 1, "", "операция уже выполняется"
    open(logfile, "w").close()
    full = ["systemd-run", "--collect", f"--unit={unit}",
            "-p", f"StandardOutput=append:{logfile}",
            "-p", f"StandardError=append:{logfile}", "--"] + cmd
    return run(full, timeout=30)


def log_tail(logfile: str, lines: int = 14, width: int = 3200) -> str:
    try:
        data = open(logfile, encoding="utf-8", errors="ignore").read()
    except OSError:
        return "(лог пуст)"
    tail = "\n".join(data.splitlines()[-lines:])
    return tail[-width:] if tail else "(лог пуст)"


def read_status() -> dict:
    try:
        return json.load(open(STATUS_FILE, encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def write_status_flag(**kw):
    try:
        cur = read_status()
        cur.update(kw)
        json.dump(cur, open(STATUS_FILE, "w", encoding="utf-8"), ensure_ascii=False)
    except Exception:  # noqa: BLE001
        pass


async def watch_unit(c: CallbackQuery, unit: str, logfile: str, title: str,
                     done_note: str, back_cb: str = "upd:menu",
                     poll: float = 4.0, max_minutes: int = 95):
    """Живой прогресс: редактируем одно сообщение хвостом лога, пока юнит жив."""
    started = time.time()
    while unit_active(unit):
        if time.time() - started > max_minutes * 60:
            await show(c, f"{title}\n⚠️ Превышен лимит {max_minutes} мин — "
                          "смотри лог на сервере.", kb([back(back_cb)]))
            return
        await show(c, f"{title}\n<pre>{html.escape(log_tail(logfile))}</pre>",
                   kb([back(back_cb)]), stamp=True)
        await asyncio.sleep(poll)
    # юнит завершился (--collect убрал его; результат — по логу/статусу)
    await show(c, f"{title}\n<pre>{html.escape(log_tail(logfile))}</pre>\n\n{done_note}",
               kb([back(back_cb)]), stamp=True)



def kb(rows) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t, callback_data=d) for t, d in row] for row in rows])


def back(cb="menu:main"):
    return [("⬅️ Назад", cb)]


async def show(c: CallbackQuery, text: str, markup: InlineKeyboardMarkup, stamp: bool = False):
    """Редактировать текущее сообщение (жить одним сообщением). Если нельзя
    (текст не изменился / предыдущее — не текстовое после файла) — послать новое."""
    if stamp:
        text = f"{text}\n\n<i>обновлено {time.strftime('%H:%M:%S')}</i>"
    try:
        await c.message.edit_text(text, parse_mode="HTML", reply_markup=markup)
    except TelegramBadRequest:
        try:
            await c.message.answer(text, parse_mode="HTML", reply_markup=markup)
        except Exception:  # noqa: BLE001
            pass


# ── меню ──────────────────────────────────────────────────────────────────────

def endpoint_header(l2, l3):
    # Read on every menu opening so a standalone address change needs no bot restart.
    default = server_host()
    custom = {}
    try:
        with open(SERVICES_ENV, encoding="utf-8") as stream:
            for line in stream:
                key, _, value = line.partition("=")
                if key in ("AWG_ENDPOINT2", "AWG_ENDPOINT3", "AWG_ENDPOINT31"):
                    custom[key] = value.strip().strip("'\"")
    except OSError:
        pass
    rows = [("2.0", "2", l2), (primary_version(), "3", l3), ("3.1", "31", has_parallel31())]
    hosts = [(label, custom.get("AWG_ENDPOINT" + slot) or default) for label, slot, on in rows if on]
    if not any(custom.values()):
        return " · <code>" + html.escape(default) + "</code>"
    return "".join(f"\nAWG {label} · <code>{html.escape(host)}</code>" for label, host in hosts)


def standalone_vless():
    root = Path(STATS_PY).parent
    return ((root / ".vless-tools").is_file() and not (root / ".layer-branch").exists()
            and not Path(SERVICES_ENV).exists())


def menu_header() -> str:
    if standalone_vless():
        return "🔐 <b>AntiZapret · VLESS Reality</b>\nВыбери действие:"
    # в шапке показываем, какие слои реально подняты
    _l2, _l3 = layers_available()
    ver = " + ".join(v for v, on in (("2.0", _l2), (primary_version(), _l3)) if on)
    if has_parallel31():
        ver += " + 3.1"
    return (f"🔐 <b>AntiZapret-AWG {ver}</b>{endpoint_header(_l2, _l3)}\n"
            "Выбери действие:")


def main_menu() -> InlineKeyboardMarkup:
    if standalone_vless():
        rows = [[("ℹ️ Информация", "info:server"), ("🩺 Диагностика", "doctor:run")]]
        if os.access(VLESS, os.X_OK):
            rows.insert(0, [("🔐 VLESS Reality", "vl:menu")])
        return kb(rows)
    return kb([
        [("👥 Клиенты", "clients:menu")],
        *([[("🔐 VLESS Reality", "vl:menu")]] if os.access(VLESS, os.X_OK) else []),
        [("ℹ️ Информация", "info:server"), ("🩺 Диагностика", "doctor:run")],
        [("⚙️ Настройки AntiZapret", "azcfg:menu")],
        [("🔄 Обновление", "upd:menu")],
        [("🛡 Обфускация", "obf:menu")],
        [("💾 Бэкап", "backup:run"), ("♻️ Восстановить", "restore:ask")],
    ])


def upd_menu() -> InlineKeyboardMarkup:
    return kb([
        [("🔎 Проверить обновления", "upd:check")],
        [("📋 Обновить списки АнтиЗапрета", "upd:doall")],
        [("🛡 Безопасное обновление AWG", "upd:awg")],
        [("📋 Результат обновления", "upd:result")],
        [("🛠 Перенастроить обфускацию", "reconf:preset")],
        back(),
    ])


def has_openvpn() -> bool:
    """OpenVPN установлен, если есть серверные конфиги AntiZapret."""
    import glob as _g
    return bool(_g.glob("/etc/openvpn/server/antizapret-*.conf")
                or _g.glob("/etc/openvpn/server/vpn-*.conf"))


def has_wireguard() -> bool:
    """Стоковый WireGuard установлен, если есть его серверные конфиги."""
    return os.path.exists("/etc/wireguard/antizapret.conf") \
        or os.path.exists("/etc/wireguard/vpn.conf")


def has_awg_layer() -> bool:
    """Наш слой AmneziaWG 2.0 установлен."""
    return os.path.exists(SERVICES_ENV)


def primary_version():
    """Read the actual profile so upgrades never relabel existing clients."""
    path = os.path.join(os.path.dirname(SERVICES_ENV), "obfuscation3.env")
    try:
        with open(path, encoding="utf-8") as stream:
            for line in stream:
                if line.startswith("AWG_RandomTrailers="):
                    return "3.1" if line.split("=", 1)[1].strip().strip("'\"") == "on" else "3.0"
        return "3.0"
    except OSError:
        return "3.x"


def has_parallel31():
    try:
        with open(SERVICES_ENV, encoding="utf-8") as stream:
            return any(line.strip() in ("LAYER31=1", "LAYER31='1'", 'LAYER31="1"')
                       for line in stream)
    except OSError:
        return False


def layers_available() -> tuple:
    """(есть_2_0, есть_3_0) по services.env.

    Слои независимы: 2.0 живёт на kernel-модуле, 3.0 — на userspace-демоне
    amneziawg-go, у каждого свои интерфейсы, порты и профиль обфускации.
    Установщик мог поднять любой из них или оба сразу.
    """
    l2, l3 = True, False
    try:
        for line in open(SERVICES_ENV, encoding="utf-8"):
            line = line.strip()
            if line.startswith("LAYER2="):
                l2 = line.split("=", 1)[1].strip("'\"") == "1"
            elif line.startswith("LAYER3="):
                l3 = line.split("=", 1)[1].strip("'\"") == "1"
    except OSError:
        pass
    return l2, l3


# человекочитаемые названия сервисов обоих слоёв
SVC_TITLE = {
    "antizapret":  "AmneziaWG 2.0 · AntiZapret",
    "vpn":         "AmneziaWG 2.0 · Полный VPN",
    "antizapret31": "AmneziaWG 3.1 · AntiZapret",
    "vpn31": "AmneziaWG 3.1 · Полный VPN",
    "antizapret3": f"AmneziaWG {primary_version()} · AntiZapret",
    "vpn3":        f"AmneziaWG {primary_version()} · Полный VPN",
}
SVC_TAG = {"antizapret": "🌐", "vpn": "🔒", "antizapret3": "🌐³", "vpn3": "🔒³", "antizapret31": "🌐³·¹", "vpn31": "🔒³·¹"}

# Сколько клиентов на страницу списка. Десять умещаются на экран телефона
# целиком, вместе с навигацией и «Назад».
CLIENTS_PER_PAGE = 10


def render_doctor(out: str, err: str = "") -> str:
    """awg-doctor --json → аккуратный экран в стиле остальных.

    Сырой вывод скрипта в чат не годится: там ANSI-раскраска, которая в Telegram
    превращается в мусор вида «[1;32m», и никакой структуры. Поэтому берём JSON
    и рисуем сами — разделы жирным, статусы кружками, итог отдельной строкой.
    """
    try:
        data = json.loads(out)
    except (ValueError, TypeError):
        # скрипт не смог даже стартовать (слой не установлен и т.п.)
        msg = (err or out or "").strip() or "не удалось получить результат"
        return f"🩺 <b>Диагностика</b>\n\n{html.escape(msg[:1500])}"

    icon = {"OK": "🟢", "FAIL": "🔴", "WARN": "🟡", "INFO": "ℹ️"}
    lines, first = [], True
    for ch in data.get("checks", []):
        st, text = ch.get("status", ""), html.escape(ch.get("text", ""))
        if st == "SECTION":
            lines.append(("" if first else "\n") + f"<b>{text}</b>")
            first = False
        else:
            lines.append(f"{icon.get(st, '•')} {text}")

    problems = data.get("problems", 0)
    total = sum(1 for ch in data.get("checks", []) if ch.get("status") in ("OK", "FAIL", "WARN"))
    warns = sum(1 for ch in data.get("checks", []) if ch.get("status") == "WARN")
    if problems:
        tail = f"🔴 <b>Проблем: {problems}</b> из {total} проверок"
    elif warns:
        tail = f"🟡 <b>Есть замечания</b> · {warns}"
    elif not total:
        tail = "Нет активных проверок."
    else:
        tail = f"🟢 <b>Всё в порядке</b> · пройдено проверок {total}"
    return "🩺 <b>Диагностика</b>\n" + tail + "\n\n" + "\n".join(lines)


async def show_doctor(c, body, markup):
    # Each diagnostic line has balanced HTML. Keep controls on the last page.
    chunks = [""]
    for line in body.splitlines(keepends=True):
        if len(chunks[-1]) + len(line) > 3900 and chunks[-1]:
            chunks.append("")
        chunks[-1] += line
    if len(chunks) == 1:
        return await show(c, body, markup, stamp=True)
    await show(c, chunks[0], None)
    for chunk in chunks[1:-1]:
        await c.message.answer(chunk, parse_mode="HTML")
    return await c.message.answer(chunks[-1], parse_mode="HTML", reply_markup=markup)


def render_selftest(out: str) -> str:
    """awg-selftest → тот же стиль: файл строкой, замечания под ним."""
    body = []
    for ln in (out or "").splitlines():
        s = ln.strip()
        if not s:
            continue
        if s.startswith("✓"):
            body.append("🟢 " + html.escape(s[1:].strip()))
        elif s.startswith("✗"):
            body.append("🔴 " + html.escape(s[1:].strip()))
        elif s.startswith(("конфигов с проблемами", "проверено")):
            body.append("\n<b>" + html.escape(s) + "</b>")
        else:
            body.append("   <i>" + html.escape(s) + "</i>")
    if not body:
        body = ["клиентских конфигов не найдено"]
    return "📄 <b>Проверка выдаваемых конфигов</b>\n\n" + "\n".join(body)[:3500]


def clients_menu() -> InlineKeyboardMarkup:
    # показываем только те типы клиентов, что реально доступны на сервере
    # (пользователь мог поставить AntiZapret без OpenVPN и/или без WireGuard)
    rows = []
    if has_awg_layer():
        # подпись зависит от того, какие слои подняты: 2.0, 3.0 или оба
        _l2, _l3 = layers_available()
        _lbl = "➕ AmneziaWG " + " / ".join(v for v, on in (("2.0", _l2), (primary_version(), _l3)) if on)
        if has_parallel31():
            _lbl += " / 3.1"
        rows.append([(_lbl, "awg:menu")])
    row2 = []
    if has_wireguard():
        row2.append(("➕ Стоковый WG", "vanilla:add"))
    if has_openvpn():
        row2.append(("➕ OpenVPN", "ovpn:menu"))
    if row2:
        rows.append(row2)
    # временные клиенты — только для слоя (наш механизм TTL) или OpenVPN
    if has_awg_layer() or has_openvpn():
        rows.append([("⏳ Временный клиент", "temp:menu")])
    rows.append([("📋 Список клиентов", "clients:list")])
    rows.append(back())
    return kb(rows)


def client_menu(svc: str, name: str) -> InlineKeyboardMarkup:
    return kb([
        [("ℹ️ Информация", f"clinfo:{svc}:{name}")],
        [("📥 Скачать конфиг", f"cldl:{svc}:{name}")],
        [("🗑 Удалить", f"cldel:{svc}:{name}")],
        [("⬅️ К списку", "clients:list")],
    ])


# ── списки ────────────────────────────────────────────────────────────────────

def awg_names(svc: str) -> list:
    rc, out, _ = run([CLIENT_SH, "list", svc])
    return [s.strip() for s in out.splitlines() if NAME_RE.match(s.strip())]


def ovpn_names() -> list:
    rc, out, _ = run_client_sh(["3"], timeout=60)
    return [s.strip() for s in out.splitlines()
            if NAME_RE.match(s.strip()) and s.strip() != "antizapret-server"]


# ── отправка артефактов (отдельными сообщениями) ─────────────────────────────

def profile_note(path: str) -> str:
    with open(path, encoding="utf-8") as conf:
        fields = {k.strip(): v.strip() for line in conf
                  for k, sep, v in [line.partition("=")] if sep}
    flags = [f"{k}={fields[k]}" for k in ("RandomTrailers", "DisableCookies")
             if fields.get(k) in ("on", "off")]
    if flags:
        return ("\n\nAmneziaWG 3.1 · " + ", ".join(flags) +
                ". Нужен совместимый клиент, например AmneziaVPN 5.0.1.5+.")
    if any(fields.get(k) for k in ("HeaderProtectionKey", "ContentPaddingAddition",
                                    "RekeyAfterTime", "RekeyTimeout", "RejectAfterTime",
                                    "KeepaliveTimeout", "MaxHandshakeAttempts")):
        return ("\n\nAmneziaVPN 5.0.1.5+ может показать «version 3.1». "
                "В этом профиле RandomTrailers и DisableCookies отсутствуют.")
    return ""


def svc_is_v3(svc: str) -> bool:
    """Слой 3.0: у него отдельные сервисы и отдельный профиль обфускации."""
    return svc in ("antizapret3", "vpn3", "antizapret31", "vpn31")


CLIENT_PRESETS = {
    "testa": "TestA · QUIC Initial (МТС)",
    "testb": "TestB · DNS-ответ, 128 байт",
    "testc": "TestC · Случайные 64 байта",
}


def preset_note(preset):
    return " · " + CLIENT_PRESETS[preset].split(" · ")[0] if preset in CLIENT_PRESETS else ""


def endpoint_note(path: str) -> str:
    # The user may have kept older files. Show exactly what this attachment uses.
    with open(path, encoding="utf-8") as conf:
        for line in conf:
            match = re.fullmatch(r"(?i)\s*Endpoint\s*=\s*([a-z0-9._:\[\]-]+:\d+)\s*(?:#.*)?", line.strip())
            if match:
                return "\nEndpoint = " + match[1]
    return ""


async def send_awg_files(chat: int, svc: str, name: str):
    # Use one private snapshot throughout asynchronous delivery. Historical
    # QR paths can be ambiguous even when the original .conf is correct.
    original = Path(CLIENT_DIR) / svc / f"{svc}-{name}-am.conf"
    if not original.is_file() or original.is_symlink():
        await bot.send_message(chat, "Конфиг клиента не найден. Обновите список.")
        return False
    with tempfile.TemporaryDirectory() as tmp:
        base = os.path.join(tmp, f"{svc}-{name}")
        conf = base + "-am.conf"
        rc, _, _ = run([sys.executable, EXPORT_PY, original.as_posix(), "--name", f"{svc}-{name}",
                        "--outdir", tmp, "--snapshot"])
        if rc or not os.path.isfile(conf) or not os.path.isfile(base + ".vpn"):
            await bot.send_message(chat, "Не удалось проверить экспорт. Запустите awg-client repair-exports.")
            return False
        await send_snapshot(chat, svc, name, conf, base + ".conf.png", base + ".vpn")


def amnezia_qr_parts(uri):
    """AmneziaVPN qrCodeUtils framing, big-endian QDataStream QByteArray."""
    import base64
    import struct
    if not uri.startswith("vpn://"):
        return []
    data = base64.urlsafe_b64decode(uri[6:] + "=" * (-len(uri[6:]) % 4))
    count = (len(data) + 849) // 850
    if not 1 <= count <= 10:
        return []  # Keep the file and URI for very large configurations.
    parts = []
    for index in range(count):
        block = data[index * 850:(index + 1) * 850]
        header = struct.pack(">hBBI", 1984, count, index, len(block))
        parts.append(base64.urlsafe_b64encode(header + block).rstrip(b"=").decode())
    return parts


async def send_qr_series(chat, uri):
    try:
        import segno
        parts = amnezia_qr_parts(uri)
    except (ImportError, ValueError):
        return
    with tempfile.TemporaryDirectory() as tmp:
        for i, part in enumerate(parts, 1):
            image = Path(tmp) / f"amnezia-{i}.png"
            segno.make(part, error="m", micro=False).save(str(image), scale=7, border=4)
            await bot.send_photo(chat, FSInputFile(image),
                                 caption=f"AmneziaVPN · QR {i}/{len(parts)}. Сканируй по порядку в одном сеансе.")


async def send_snapshot(chat, svc, name, conf, qr, vpn):
    if os.path.exists(conf):
        with open(conf, encoding="utf-8") as stream:
            markers = {line.strip() for line in stream if line.lstrip().startswith("# awg-client-preset")}
            preset = next((preset_note(key) for key in CLIENT_PRESETS
                           if "# awg-client-preset = " + key in markers), "")
        await bot.send_document(
            chat, FSInputFile(conf, filename=f"{name}.conf"),
            caption=f"📄 {svc}/{name} — AmneziaWG" + preset + endpoint_note(conf)
                    + (profile_note(conf) if svc_is_v3(svc) else ""))
    # getsize > 0 — страховка от битого нулевого PNG: send_photo на пустом файле
    # роняет хендлер целиком, и пользователь остаётся с «⏳ Создаю…» навсегда.
    native_qr = os.path.exists(qr) and os.path.getsize(qr) > 0
    if native_qr:
        # Telegram may rescale a photo. Keep the original module grid available
        # for dense profiles and fall back to a document if the photo is refused.
        original = os.path.isfile(conf) and os.path.getsize(conf) > 2953
        try:
            await bot.send_photo(chat, FSInputFile(qr),
                                 caption="📱 QR — отсканируй в приложении AmneziaWG")
        except TelegramBadRequest:
            original = True
        if original:
            try:
                await bot.send_document(
                    chat, FSInputFile(qr, filename=f"{name}-QR.png"),
                    caption="QR без сжатия. Если фото не читается, откройте этот PNG в полном размере. "
                            "Он содержит приватный ключ, как и файл .conf.")
            except TelegramBadRequest:
                await bot.send_message(chat, "Telegram отклонил PNG. Используйте файл .conf или ссылку.")
    else:
        # Молча пропасть QR не должен: экспортёр теперь не падает на слишком
        # длинном конфиге, а просто не делает картинку — объясняем, что дальше.
        await bot.send_message(chat, "Для AmneziaWG импортируй файл .conf. Одиночный QR создать не удалось.")
    if os.path.exists(vpn):
        with open(vpn, encoding="utf-8") as stream:
            uri = stream.read().strip()
        if len(uri) > 4096:
            await bot.send_document(chat, FSInputFile(vpn, filename=f"{name}-vpn.txt"),
                                    caption="🔗 Скопируй ссылку vpn:// целиком из файла в AmneziaVPN.")
        else:
            await bot.send_message(chat, "🔗 <b>Ссылка vpn:// для приложения Amnezia</b>:",
                                   parse_mode="HTML")
            await bot.send_message(chat, f"<code>{html.escape(uri)}</code>", parse_mode="HTML")
        if not native_qr and os.path.isfile(conf):
            await send_qr_series(chat, uri)


def ensure_vanilla_client_dirs():
    """Ваниль НЕ делает mkdir для /root/antizapret/client/* — каталоги приходят
    из setup. Если их нет (старая установка, ручная чистка), рендер в client.sh
    падает на редиректе '>' с ERR-trap. Создаём заранее — это безопасно."""
    base = os.path.dirname(VANILLA_AM_DIR.rstrip("/"))
    for tree in ("amneziawg", "wireguard"):
        for svc in ("antizapret", "vpn"):
            os.makedirs(os.path.join(base, tree, svc), exist_ok=True)


def run_export(conf: str, name: str, outdir: str) -> tuple:
    """awg-export.py: сперва venv-python бота, при неудаче — системный python3
    (segno/qrcode могут стоять только в одном из них). Возвращает (rc, лог)."""
    cmd_tail = [EXPORT_PY, conf, "--name", name, "--outdir", outdir, "--all"]
    rc, out, err = run([PY] + cmd_tail, timeout=60)
    if rc != 0 and PY != "python3":
        rc, out, err = run(["python3"] + cmd_tail, timeout=60)
    return rc, (err or out or "").strip()


async def send_vanilla_wg_files(chat: int, name: str):
    """Стоковый WG-клиент: для обоих туннелей (antizapret split + vpn full)
    отдаём обфусцированный «-am» .conf, QR и ссылку vpn:// для приложения Amnezia.
    URI/QR генерим на лету через awg-export.py из готового -am конфига ванили.
    Если файлов нет — самолечение: mkdir каталогов + повторный client.sh 4
    (он идемпотентен: для существующего клиента ключи сохраняются, файлы
    профилей пересоздаются заново)."""
    def _find_all() -> dict:
        return {svc: find_vanilla_file(VANILLA_AM_DIR, svc, name, "-am.conf")
                for svc in ("antizapret", "vpn")}

    confs = _find_all()
    regen_tail = ""
    if not all(confs.values()):
        ensure_vanilla_client_dirs()
        rc, out, err = run_client_sh(["4", name])
        regen_tail = (err or out or "").strip()[-700:]
        confs = _find_all()

    sent = 0
    for svc, label in (("antizapret", "AntiZapret (split)"), ("vpn", "Полный VPN")):
        conf = confs.get(svc)
        if not conf:
            continue
        sent += 1
        await bot.send_document(chat, FSInputFile(conf, filename=os.path.basename(conf)),
                                caption=f"📄 {label} — AmneziaWG (сток)")
        # сгенерировать QR (.png) и vpn:// (.vpn + -vpn.png) рядом с конфигом
        base = os.path.splitext(conf)[0]                 # …/svc-name-(host)-am
        rc, elog = run_export(conf, os.path.basename(base), os.path.dirname(conf))
        qr, vpn = base + ".conf.png", base + ".vpn"
        if rc != 0 and not (os.path.exists(qr) or os.path.exists(vpn)):
            hint = ("нет модуля QR — выполните: "
                    "<code>/opt/antizapret-awg/venv/bin/pip install segno</code>"
                    if "ModuleNotFoundError" in elog or "ImportError" in elog else "")
            await bot.send_message(
                chat, f"⚠️ {label}: QR/URI не сгенерированы. {hint}\n"
                      f"<code>{html.escape(elog[-500:])}</code>", parse_mode="HTML")
            continue
        if os.path.exists(qr) and os.path.getsize(qr) > 0:
            await bot.send_photo(chat, FSInputFile(qr),
                                 caption=f"📱 {label}: QR для AmneziaWG")
        else:
            await bot.send_message(
                chat, f"ℹ️ {label}: QR не сгенерирован — конфиг не влезает в "
                      f"QR-код. Используй файл .conf или ссылку vpn:// ниже.")
        if os.path.exists(vpn):
            uri = open(vpn, encoding="utf-8").read().strip()
            await bot.send_message(chat, f"🔗 <b>{label} — ссылка vpn://</b> (Amnezia):",
                                   parse_mode="HTML")
            for chunk in (uri[i:i + 3800] for i in range(0, len(uri), 3800)):
                await bot.send_message(chat, f"<code>{html.escape(chunk)}</code>",
                                       parse_mode="HTML")
    if not sent:
        msg = "⚠️ «-am» конфиги стокового клиента не найдены и пересоздать их не удалось."
        if not os.path.exists("/etc/wireguard/templates/antizapret-client-am.conf"):
            msg += ("\n\nПричина: на сервере нет шаблонов "
                    "<code>/etc/wireguard/templates/*-am.conf</code> — установленный "
                    "AntiZapret старой версии, без AmneziaWG-профилей. "
                    "Обновите AntiZapret из терминала (🔎 Проверка обновлений подскажет команду), "
                    "затем нажмите «Скачать» ещё раз.")
        elif regen_tail:
            msg += f"\n\nВывод client.sh:\n<code>{html.escape(regen_tail)}</code>"
        await bot.send_message(chat, msg, parse_mode="HTML")


async def send_ovpn_files(chat: int, name: str):
    sent = 0
    for sub, label in (("antizapret", "split-routing"), ("vpn", "полный туннель")):
        conf = find_vanilla_file(OVPN_DIR, sub, name, ".ovpn")
        if conf:
            await bot.send_document(chat, FSInputFile(conf, filename=os.path.basename(conf)),
                                    caption=f"📄 OpenVPN {label}")
            sent += 1
    if not sent:
        await bot.send_message(chat, "⚠️ .ovpn не найдены.")


# ── /start ───────────────────────────────────────────────────────────────────

@dp.message(Command("start"))
async def cmd_start(m: Message, state: FSMContext):
    if not is_admin(m.chat.id):
        return await m.answer("⛔️ Доступ запрещён.")
    await state.clear()
    await m.answer(menu_header(), parse_mode="HTML", reply_markup=main_menu())


# ── ввод имени клиента ───────────────────────────────────────────────────────

@dp.message(Flow.name, F.text)
async def on_name(m: Message, state: FSMContext):
    if not is_admin(m.chat.id):
        return
    name = m.text.strip()
    if not NAME_RE.match(name):
        return await m.answer("Имя: 1–32 символа (буквы, цифры, _ , -). Ещё раз:")
    data = await state.get_data()
    await state.clear()
    mid = data.get("_mid")
    try:
        await m.delete()                     # убрать введённое имя — меньше сообщений
    except Exception:  # noqa: BLE001
        pass

    async def upd(text, markup=None):        # редактируем исходное сообщение диалога
        if mid:
            try:
                return await bot.edit_message_text(text, m.chat.id, mid,
                                                   parse_mode="HTML", reply_markup=markup)
            except Exception:  # noqa: BLE001
                pass
        await m.answer(text, parse_mode="HTML", reply_markup=markup)

    kind = data.get("kind")
    if kind in ("awg", "temp_awg"):
        svc = data["svc"]; ttl = data.get("ttl")
        await upd(f"⏳ Создаю <b>{html.escape(name)}</b> ({svc})…")
        cmd = [CLIENT_SH, "add", name, svc] + (["--ttl", ttl] if ttl else [])
        preset = data.get("preset")
        if preset in CLIENT_PRESETS:
            cmd.extend(["--client-preset", preset])
        rc, out, err = run(cmd)
        if rc != 0:
            return await upd(f"❌ {html.escape(err or out)}", main_menu())
        if await send_awg_files(m.chat.id, svc, name) is False:
            return await upd("Клиент создан, но выдача файлов не завершена. Повторите скачивание.", main_menu())
        await upd(f"✅ <b>{html.escape(name)}</b> ({svc}) готов"
                  + preset_note(preset)
                  + (f" · удалится через {ttl}" if ttl else ""))
        await m.answer(menu_header(), parse_mode="HTML", reply_markup=main_menu())
    elif kind == "vanilla":
        await upd(f"⏳ Создаю стокового WG <b>{html.escape(name)}</b> (оба туннеля)…")
        # client.sh 4 создаёт клиента сразу в antizapret+vpn (split и full)
        rc, out, err = run_client_sh(["4", name])
        if rc != 0:
            return await upd(f"❌ {html.escape(err or out)[:900]}", main_menu())
        await send_vanilla_wg_files(m.chat.id, name)
        await upd(f"✅ Стоковый WG <b>{html.escape(name)}</b> готов "
                  "(AntiZapret + Полный VPN)")
        await m.answer(menu_header(), parse_mode="HTML", reply_markup=main_menu())
    elif kind in ("ovpn", "temp_ovpn"):
        days = data["days"]
        await upd(f"⏳ Создаю OpenVPN <b>{html.escape(name)}</b> ({days}д)…")
        rc, out, err = run_client_sh(["1", name, days])
        if rc != 0:
            return await upd(f"❌ {html.escape(err or out)[:900]}", main_menu())
        await send_ovpn_files(m.chat.id, name)
        await upd(f"✅ OpenVPN <b>{html.escape(name)}</b> готов")
        await m.answer(menu_header(), parse_mode="HTML", reply_markup=main_menu())


async def ask_name(c: CallbackQuery, state: FSMContext, **data):
    await state.set_state(Flow.name)
    data["_mid"] = c.message.message_id      # чтобы дальше редактировать это же сообщение
    await state.set_data(data)
    await show(c, "✍️ Введи имя клиента (буквы, цифры, _ , -):",
               kb([[("✖️ Отмена", "menu:main")]]))


@dp.message(Flow.azcfg_input, F.text)
async def on_azcfg_input(m: Message, state: FSMContext):
    if not is_admin(m.chat.id):
        return
    which = _azcfg_edit.get(m.chat.id)
    await state.clear()
    if not which:
        return await m.answer(menu_header(), parse_mode="HTML", reply_markup=main_menu())
    path = f"/root/antizapret/config/{which}.txt"
    try:
        existing = ([l.rstrip("\n") for l in open(path, encoding="utf-8")]
                    if os.path.exists(path) else [])
    except OSError:
        existing = []
    added, removed = 0, 0
    for raw in m.text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("-"):
            tgt = line[1:].strip()
            if tgt in existing:
                existing = [x for x in existing if x != tgt]
                removed += 1
        elif line not in existing:
            existing.append(line)
            added += 1
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(existing) + ("\n" if existing else ""))
    except OSError as e:
        return await m.answer(f"❌ Не удалось записать: {e}")
    await m.answer(f"✅ <b>{which}.txt</b>: добавлено {added}, удалено {removed}.\n"
                   "Чтобы применить — «📋 Обновить списки».",
                   parse_mode="HTML",
                   reply_markup=kb([[("📋 Обновить списки", "upd:doall")],
                                    [("⚙️ К настройкам", "azcfg:menu")]]))


VLESS = "/usr/local/bin/az-vless"


async def vl_call(*args):
    rc, out, _ = await asyncio.to_thread(run, [VLESS, *args])
    if rc:
        raise RuntimeError("VLESS")
    return json.loads(out) if out else None


async def vl_link(message, field, label, value):
    # Telegram keeps the copyable code span when the admin forwards the link.
    text = f"{label}\n<code>{html.escape(value)}</code>"
    if field == "page":
        text = f"{label}\n{html.escape(value)}"
    if field == "singbox":
        url = parse_qs(urlsplit(value).query)["url"][0]
        text = f"{label}\n<code>{html.escape(url)}</code>\n\nОтсканируйте QR-код или добавьте подписку по ссылке."
    await message.answer(text, parse_mode="HTML",
                         disable_web_page_preview=True, protect_content=False)
    with tempfile.TemporaryDirectory() as td:
        path = Path(td, field + ".png")
        try:
            import segno
            segno.make(value, error="m", micro=False).save(str(path), scale=8, border=4)
        except (ImportError, OSError, ValueError):
            await message.answer("QR недоступен. Ссылка отправлена выше.")
        else:
            await message.answer_photo(FSInputFile(str(path)), caption=label, protect_content=False)


VL_PAGES = {"az": "AntiZapret", "both": "AntiZapret + полный VPN", "vpn": "Только полный VPN"}


async def vl_page_link(message, name, scope):
    links = await vl_call("subscriptions", name, "--page", scope)
    if not links or not links.get("page"):
        return False
    await vl_link(message, "page", "Подключение · " + VL_PAGES[scope], links["page"])
    return True


async def vl_document(message, filename, profile):
    with tempfile.TemporaryDirectory() as td:
        path = Path(td, filename)
        path.write_text(json.dumps(profile, indent=2), encoding="utf-8")
        await message.answer_document(FSInputFile(str(path)), protect_content=False)


async def vl_send(message, name, mode="az", *, flags=()):
    data = await vl_call("export", name, *flags)
    await vl_document(message, f"{mode}-{name}.json", data[mode])
    field, label = ("link", "Полный VLESS") if mode == "vpn" else ("subscription", "Подписка AZ")
    if data.get(field):
        await vl_link(message, field, label, data[field])


async def vl_happ(message, name, *, both=False, flags=()):
    # An older CLI rejects this flag instead of exposing its combined feed as AZ.
    links = await vl_call("subscriptions", name, *flags, "--happ", "both" if both else "az")
    if not links.get("happ"):
        return False
    label = "Happ · AntiZapret и полный VPN" if both else "Happ · только AntiZapret"
    await vl_link(message, "happ", label, links["happ"])
    return True


async def vl_home(message):
    # Keep the keyboard separate so the administrator can forward just the credentials.
    await message.answer(menu_header(), parse_mode="HTML", reply_markup=main_menu())


VL_XHTTP_LINKS = {
    "xhapp": ("Happ · AntiZapret", "happ", "az"),
    "xboth": ("Happ · AntiZapret + полный VPN", "happ", "both"),
    "xng": ("v2rayNG · AntiZapret", "v2rayng", "az"),
    "xngboth": ("v2rayNG · AntiZapret + полный VPN", "v2rayng", "both"),
    "xngvpn": ("v2rayNG · Только полный VPN", "v2rayng", "vpn"),
    "xtun": ("v2rayNG · AntiZapret с TUN Xray", "v2rayng-tun", "az"),
}
VL_XHTTP_FILES = {
    "xfileh": ("JSON · Happ · AntiZapret", "happ"),
    "xfileng": ("JSON · v2rayNG · AntiZapret", "v2rayng"),
    "xfilevpn": ("JSON · полный VPN", "vpn"),
}


async def vl_xhttp(c, op, name, info=None, *, tls=False):
    nav = kb([back("vl:download:" + name)])
    info = info or await vl_call("settings")
    flag, prefix, title = ("--xhttp-tls", "tls-", "XHTTP TLS") if tls else ("--xhttp", "", "XHTTP Reality")
    if not info.get("tls_port" if tls else "xhttp_port"):
        return await show(c, "XHTTP выключен. Откройте «Настройки VLESS», чтобы включить его.", nav)
    if op == "xhttp":
        rows = []
        if info.get("base"):
            rows.extend([(label, f"vl:{key}:{name}")] for key, (label, _, _) in VL_XHTTP_LINKS.items())
        rows.extend([(label, f"vl:{key}:{name}")] for key, (label, _) in VL_XHTTP_FILES.items())
        rows = [[(label, action.replace("vl:", "vl:" + prefix, 1)) for label, action in row] for row in rows]
        text = f"{title} · {name}"
        if not info.get("base"):
            text += "\nДля подписок настройте HTTPS. Сейчас доступны файлы JSON."
        parent = "vl:user:" if sum(bool(info.get(k)) for k in ("port", "xhttp_port", "tls_port")) == 1 and info.get("port") == 0 else "vl:download:"
        return await show(c, text, kb(rows + [back(parent + name)]))
    if op in VL_XHTTP_LINKS:
        label, target, scope = VL_XHTTP_LINKS[op]
        option = "--v2rayng" if target == "v2rayng" and scope != "az" else "--happ"
        links = await vl_call("subscriptions", name, flag, option, scope)
        if not links.get(target):
            return await show(c, "Подписка XHTTP недоступна. Проверьте HTTPS и пул FakeDNS.", nav)
        await vl_link(c.message, target, label + " · " + title, links[target])
    else:
        _, target = VL_XHTTP_FILES[op]
        if target == "vpn":
            profile = (await vl_call("export", name, flag))["vpn"]
        else:
            profile = await vl_call("export", name, flag, "--android", target)
        await vl_document(c.message, f"xhttp-{prefix}{target}-{name}.json", profile)
    return await vl_home(c.message)


@dp.message(Flow.vless_name, F.text)
async def vl_name(m: Message, state: FSMContext):
    if not is_admin(m.chat.id) or m.chat.type != "private" or m.from_user.id != m.chat.id:
        return
    parts = m.text.strip().split()
    if (len(parts) not in (1, 2) or not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", parts[0])
            or (len(parts) == 2 and not re.fullmatch(r"[1-9][0-9]{0,3}", parts[1]))):
        return await m.answer("Введите имя и, при необходимости, срок в днях. Например, ivan 7")
    await state.clear()
    try:
        await vl_call("add", parts[0], "--days", parts[1] if len(parts) == 2 else "0")
    except RuntimeError:
        return await m.answer("Создание не подтверждено. Проверьте список и диагностику VLESS.", reply_markup=main_menu())
    await m.answer("Клиент создан. Полный VPN можно получить отдельно в карточке клиента.",
                   reply_markup=kb([[("Открыть клиента", "vl:user:" + parts[0])], back("vl:menu")]))
    try:
        try:
            sent = await vl_page_link(m, parts[0], "az")
        except RuntimeError:
            sent = False  # Older CLI without --page.
        if not sent and not await vl_happ(m, parts[0]):
            await m.answer("Подписка Happ недоступна. Отправляю профиль AntiZapret.")
            await vl_send(m, parts[0])
    except (RuntimeError, ValueError, OSError):
        await m.answer("Клиент уже создан. Проверьте выдачу в его карточке.")
    finally:
        await vl_home(m)


VL_FIELDS = {
    "xhttp-tls-port": "XHTTP TLS использует домен и сертификат штатной HTTPS-подписки. Укажите её порт или отдельный свободный порт. Для отключения отправьте 0",
    "only-tls": "Порт XHTTP TLS. Можно указать порт штатной подписки. Оба входа REALITY отключатся, прежние профили REALITY перестанут работать",
    "subscription-port": "HTTPS-порт штатной подписки. Прежние порты и ссылки сохранятся",
    "only-tcp": "Порт TCP Reality. После подтверждения XHTTP Reality отключится",
    "only-xhttp": "Порт XHTTP Reality, например 443. После подтверждения все входы TCP Reality отключатся",
    "both-tcp": "Два порта через пробел, сначала TCP Reality, затем XHTTP. Например 443 24443",
    "both-xhttp": "Два порта через пробел, сначала XHTTP, затем TCP Reality. Например 24443 443",
    "xhttp-port": "Укажите отдельный TCP-порт для XHTTP, например 24443. Для отключения отправьте 0. "
                  "После подтверждения VLESS переподключится",
    "happ-az-flag": "Значок AntiZapret в Happ. Отправьте код страны (EE), флаг (🇪🇪) или минус для отключения",
    "happ-vpn-flag": "Значок полного VPN в Happ, подписке и ссылке vless://. Отправьте код страны (RU), флаг (🇷🇺) или минус для отключения",
    "key-days": "Смена ключей REALITY в днях от 1 до 3650, либо 0 для отключения",
    "update-hours": "Интервал обновления подписок в целых часах от 1 до 8760",
    "title": "Название подписки до 25 символов. Для возврата к домену отправьте один знак минус",
    "host": "Публичный адрес выдачи", "port": "TCP-порт REALITY", "sni": "Домен SNI",
    "sid-days": "Интервал смены Short ID в днях от 1 до 3650, либо 0 для отключения",
}
VL_CLIENT = {"fingerprint": "uTLS обычных профилей", "happ-fingerprint": "uTLS Happ", "sniffing": "Sniffing"}
VL_BACK = "vl:settings"


def vl_overview(info):
    def names(values):
        return ", ".join(map(str, values)) or "нет"

    reality = bool(info["port"] or info.get("xhttp_port"))
    lines = [f"REALITY · {info['host']} · SNI {info['sni']}" if reality else "REALITY выключен",
             f"TCP Reality · {info['port'] or 'выключен'}",
             f"Прежние порты · {names(info['old_ports'])}",
             f"Прежние SNI · {names(info['old_sni'])}",
             "Подписка · " + info["titles"]["az"] + (" (авто)" if info["automatic_title"] else ""),
             "Значок AntiZapret · " + (info.get("happ_flags", {}).get("az") or "нет"),
             "Значок VPN (full) · " + (info.get("happ_flags", {}).get("vpn") or "нет"),
             "С полным VPN · " + info["titles"]["both"],
             f"Обновление подписок · каждые {info['update_hours']} ч",
             f"Клиентов · {info['clients']}",
             "", "Публичный ключ REALITY", info["public_key"],
             (f"Смена ключей каждые {info['key_days']} дн. · {info['next_keys']}" if info["key_days"]
              else "Автосмена ключей выключена"),
             "", "Для новых клиентов",
             f"uTLS · {info['fingerprint']} · Happ {info['happ_fingerprint']}",
             f"Sniffing · {info['sniffing']}", "",
             f"Метка Short ID · {info['sid_label']} · прежних {info['old_ids']} · запас {info['reserve']}",
             (f"Смена каждые {info['sid_days']} дн. · {info['next_rotation']}" if info["sid_days"]
              else "Автосмена Short ID выключена")]
    cert = info.get("certificate")
    if "primary" in info:
        label = {"tcp": "TCP Reality", "xhttp": "XHTTP Reality", "tls": "XHTTP TLS"}
        lines.insert(1, "Основной транспорт · " + label[info["primary"]])
        lines.append("HTTPS подписки · " + (info.get("base") or "не настроен"))
    if info.get("tls_port"):
        lines.insert(1, f"XHTTP TLS · TCP {info['tls_port']} · домен подписки")
    if "xhttp_port" in info:
        port = info["xhttp_port"]
        lines.insert(1, f"XHTTP · TCP {port}" if port else "XHTTP · выключен")
    if cert:
        lines.extend(["", "HTTPS подписки · " + (cert["domain"] or "не настроен")])
        if cert["managed"]:
            lines.extend(["Срок · " + (cert["expires"] or "не определён"),
                          "Автопродление · " + ("включено" if cert["automatic"] else "проверьте Certbot")])
        else:
            lines.append("Нет сертификата под управлением установщика.")
    lines.extend(info.get("notes", []))
    if info.get("result"):
        lines.append(info["result"])
    return html.escape("\n".join(lines))


async def vl_preview(message, *args):
    report = await vl_call("settings", *args, "--prepare", str(message.chat.id))
    rows = []
    if report.get("nonce"):
        rows.append([("Применить в течение 2 минут", "vl:save:" + report["nonce"])])
    else:
        report["result"] = "Изменений нет."
    await message.answer("<b>План VLESS</b>\n" + vl_overview(report), parse_mode="HTML",
                         reply_markup=kb(rows + [back(VL_BACK)]))


@dp.message(Flow.vless_probe, F.text)
async def vl_probe_input(m: Message, state: FSMContext):
    if not is_admin(m.chat.id) or m.chat.type != "private" or m.from_user.id != m.chat.id:
        return
    domain = m.text.strip().lower()
    nav = kb([back("vl:doctor")])
    if len(domain) > 253 or not re.fullmatch(r"(?:[a-z0-9][a-z0-9-]{0,62}\.)+[a-z][a-z0-9-]{0,62}", domain):
        return await m.answer("Введите только домен, например youtube.com", reply_markup=nav)
    await state.clear()
    _, out, err = await asyncio.to_thread(run, ["/usr/local/bin/awg-doctor", "--vless-only",
                                                "--json", "--vless-domain", domain])
    await m.answer(f"<b>{domain}</b> · TCP 443\n" + render_doctor(out, err), parse_mode="HTML", reply_markup=nav)


@dp.message(Flow.vless_setting, F.text)
async def vl_setting_input(m: Message, state: FSMContext):
    if not is_admin(m.chat.id) or m.chat.type != "private" or m.from_user.id != m.chat.id:
        return
    key = (await state.get_data()).get("field")
    await state.clear()
    if key not in VL_FIELDS:
        return
    try:
        value = m.text.strip()
        if key == "only-tls":
            if not 1 <= int(value) <= 65535:
                raise ValueError("Проверьте порт")
            return await vl_preview(m, "--port", "0", "--xhttp-port", "0", "--xhttp-tls-port", str(int(value)), "--primary", "tls")
        if key.startswith(("only-", "both-")):
            primary = key.split("-")[1]
            ports = list(map(int, value.split()))
            if len(ports) != (2 if key.startswith("both-") else 1) or not all(1 <= n <= 65535 for n in ports):
                raise ValueError("Проверьте порты")
            tcp, xp = (ports + [0])[:2]
            if primary == "xhttp":
                tcp, xp = xp, tcp
            return await vl_preview(m, "--port", str(tcp), "--xhttp-port", str(xp), "--primary", primary)
        await vl_preview(m, "--" + key + "=" + ("" if key == "title" and value == "-" else value))
    except (ValueError, RuntimeError, OSError):
        await m.answer("Введите код страны, флаг или минус." if key in ("happ-az-flag", "happ-vpn-flag") else
                       "План не готов. Проверьте значение, доступность SNI и занятость порта.",
                       reply_markup=kb([back(VL_BACK)]))


async def vl_settings(c, state, op, value):
    nav = kb([back(VL_BACK)])
    if op == "settings":
        info = await vl_call("settings")
        xhttp = []
        if "xhttp_port" in info:
            status = f"порт {info['xhttp_port']}" if info["xhttp_port"] else "выключен"
            xhttp = [[("XHTTP · " + status, "vl:field:xhttp-port")]]
        if "primary" in info:
            xhttp.insert(0, [("Входы и основной транспорт", "vl:inputs")])
            if info.get("base"):
                xhttp.append([("Порт HTTPS-подписки", "vl:field:subscription-port")])
                if "tls_port" in info:
                    xhttp.append([("XHTTP TLS · свой домен", "vl:field:xhttp-tls-port")])
        return await show(c, "<b>Настройки VLESS</b>\n" + vl_overview(info), kb([
            [("Адрес", "vl:field:host"), ("Порт TCP Reality", "vl:field:port"), ("SNI", "vl:field:sni")],
            *xhttp,
            [("uTLS", "vl:choice:fingerprint"), ("uTLS Happ", "vl:choice:happ-fingerprint")],
            [("Sniffing", "vl:choice:sniffing")],
            [("Новый Short ID", "vl:newid"), ("Автосмена", "vl:field:sid-days")],
            [("Ключи REALITY", "vl:keys")],
            [("Значок AntiZapret", "vl:field:happ-az-flag"), ("Значок VPN", "vl:field:happ-vpn-flag")],
            [("Название подписки", "vl:field:title"), ("Интервал", "vl:field:update-hours")],
            [("Статус HTTPS подписки", "vl:cert:status")],
            [("Отключить прежние значения", "vl:history")], back("vl:menu")]))
    if op == "inputs":
        info = await vl_call("settings")
        rows = []
        for key, field, title in (("tcp", "port", "TCP Reality"), ("xhttp", "xhttp_port", "XHTTP Reality"),
                                  ("tls", "tls_port", "XHTTP TLS")):
            if info.get(field) and info["primary"] != key:
                rows.append([("Сделать основным " + title + " без смены портов", "vl:primary:" + key)])
        if "tls_port" in info and info.get("base"):
            rows.append([("Оставить только XHTTP TLS", "vl:field:only-tls")])
        return await show(c, "Основной транспорт используется при создании клиента. "
                          "Для сохранения обоих типов подписок оставьте оба входа включёнными.\n"
                          f"TCP Reality · {info['port'] or 'выключен'}\nXHTTP Reality · {info['xhttp_port'] or 'выключен'}"
                          f"\nXHTTP TLS · {info.get('tls_port') or 'выключен'}\nНастройки REALITY ниже сохраняют вход TLS.",
                          kb(rows + [[("REALITY · только TCP", "vl:field:only-tcp")],
                                     [("REALITY · только XHTTP", "vl:field:only-xhttp")],
                                     [("Оба · основной TCP Reality", "vl:field:both-tcp")],
                                     [("Оба · основной XHTTP", "vl:field:both-xhttp")], back(VL_BACK)]))
    if op == "primary" and value in ("tcp", "xhttp", "tls"):
        return await vl_preview(c.message, "--primary", value)
    if op == "save" and re.fullmatch("[a-f0-9]{32}", value):
        report = await vl_call("settings", "--confirm", value, "--admin", str(c.from_user.id))
        return await show(c, vl_overview(report), nav)
    if op == "field" and value in VL_FIELDS:
        await state.set_state(Flow.vless_setting)
        await state.update_data(field=value)
        return await show(c, VL_FIELDS[value] + ". Введите новое значение.", nav)
    if op == "newid":
        return await vl_preview(c.message, "--rotate-sid")
    if op == "history":
        return await show(c, "Сначала обновите подписки и файлы. Какую группу прежних значений отключить?",
                          kb([[("Порты", "vl:retire:ports"), ("SNI", "vl:retire:sni"),
                               ("Short ID", "vl:retire:ids")], back(VL_BACK)]))
    if op == "retire" and value in ("ports", "sni", "ids"):
        return await vl_preview(c.message, "--retire", value)
    if op == "cert" and value == "status":
        info = await vl_call("settings", "--certificate", "status")
        return await show(c, vl_overview(info), nav)
    if op == "keys":
        info = await vl_call("settings")
        text = ("<b>Ключи REALITY · X25519</b>\nПубличный ключ\n<code>" + html.escape(info["public_key"])
                + "</code>\n\nПриватный ключ остаётся на сервере. После смены обновите подписки "
                  "и заново выдайте отдельные файлы. Старые профили перестанут подключаться.")
        return await show(c, text, kb([[("Создать новую пару", "vl:newkeys")],
                                       [("Автосмена ключей", "vl:field:key-days")], back(VL_BACK)]))
    if op == "newkeys":
        return await vl_preview(c.message, "--rotate-keys")
    field, _, option = value.partition(":")
    if field in VL_CLIENT:
        choices = (("auto", "on", "route", "off") if field == "sniffing"
                   else ("chrome", "firefox", "safari", "ios", "android", "edge"))
        if op == "choice":
            labels = {"auto": "Штатный режим", "on": "Включить", "route": "Только маршрутизация",
                      "off": "Выключить анализ"}
            buttons = [(labels.get(x, x), "vl:scope:" + field + ":" + x) for x in choices]
            note = " · Android сохраняет восстановление FakeDNS" if field == "sniffing" else ""
            return await show(c, VL_CLIENT[field] + note,
                              kb([buttons[i:i+2] for i in range(0, len(buttons), 2)] + [back(VL_BACK)]))
        if option in choices:
            if op == "scope":
                return await show(c, VL_CLIENT[field] + " · " + option, kb([
                    [("Только новые клиенты", "vl:future:" + value)],
                    [("Новые и существующие", "vl:everyone:" + value)], back(VL_BACK)]))
            if op in ("future", "everyone"):
                return await vl_preview(c.message, "--" + field, option, *(["--existing"] if op == "everyone" else []))
    return await show(c, "Откройте настройки заново.", nav)


def vl_status(info):
    reasons = []
    if info.get("expired"):
        reasons.append("срок истёк")
    if info.get("exhausted"):
        reasons.append("лимит исчерпан")
    return ", ".join(reasons)


VL_FORMATS = {"happ": "Happ · JSON", "v2rayng": "v2rayNG · оба режима", "singbox": "sing-box",
              "vpn": "Полный VPN · vless:// и подписка"}


def vl_transport_menu(name, info, key):
    if not key:
        rows = [[(label, f"vl:tls:{name}:{k}")] for k, label in VL_FORMATS.items()]
        return (f"Подключение · {name}\nВыберите формат. Изменения коснутся только этого клиента. "
                "После изменения обновите подписку или получите новую разовую ссылку.",
                kb(rows + [back("vl:user:" + name)]))
    fp, split = info["transport"][key]
    mode = "личные настройки" if key in info["custom"] else "по умолчанию"
    text = f"{VL_FORMATS[key]} · {name}\nuTLS · {fp} · {mode}"
    prefix = f"vl:settls:{name}:{key}:"
    choices = [("✓ " + f if f == fp else f, prefix + f + (":on" if split else ":off"))
               for f in ("chrome", "firefox", "safari", "ios", "android", "edge")]
    rows = [choices[i:i+2] for i in range(0, len(choices), 2)]
    if key == "vpn":
        text += "\nСсылка vless:// не передаёт разбиение TLS."
    else:
        text += "\n" + ("Разбиение записи TLS" if key == "singbox" else "Фрагментация ClientHello в Xray")
        text += " · " + ("вкл." if split else "выкл.")
        rows.append([("Выключить разбиение" if split else "Включить разбиение",
                      prefix + fp + (":off" if split else ":on"))])
    rows.extend([[("Вернуть настройки по умолчанию", prefix + "default")], back("vl:tls:" + name)])
    return text, kb(rows)


def vl_page(users, page):
    names = sorted(users, key=str.casefold)
    pages = max(1, (len(names) + CLIENTS_PER_PAGE - 1) // CLIENTS_PER_PAGE)
    page = min(max(0, page), pages - 1)
    start = page * CLIENTS_PER_PAGE
    chunk = names[start:start + CLIENTS_PER_PAGE]
    rows = [[("➕ Создать", "vl:add"), ("🩺 Диагностика", "vl:doctor")],
            [("⚙️ Настройки VLESS", VL_BACK)]]
    for name in chunk:
        info = users[name]
        reason = vl_status(info)
        suffix = " · " + reason if reason else (" ⏳" if info["expires"] else "")
        rows.append([(name + suffix, "vl:user:" + name)])
    active = sum(not vl_status(info) for info in users.values())
    text = f"VLESS Reality\nКлиентов {len(names)}, активны {active}."
    if pages > 1:
        rows.append([("⬅️", f"vl:page:{(page-1) % pages}"),
                     (f"стр. {page+1}/{pages}", f"vl:page:{page}"),
                     ("➡️", f"vl:page:{(page+1) % pages}")])
        text += f" Показаны {start+1}–{start+len(chunk)}."
    return text, kb(rows + [back()])


@dp.message(Flow.vless_access, F.text)
async def vl_access_input(m: Message, state: FSMContext):
    if not is_admin(m.chat.id) or m.chat.type != "private" or m.from_user.id != m.chat.id:
        return
    data = await state.get_data()
    name, op = data["client"], data["operation"]
    value = m.text.strip()
    nav = back("vl:user:" + name)
    if op == "renew" and re.fullmatch(r"[0-9]{1,5}", value) and int(value) <= 36500:
        label = f"Продлить на {int(value)} дн." if int(value) else "Снять ограничение срока"
    elif op == "quota" and re.fullmatch(r"[0-9]{1,10}([.,][0-9]{1,3})?", value):
        label = f"Установить общий лимит {value} ГБ" if float(value.replace(",", ".")) else "Снять лимит трафика"
    else:
        return await m.answer("Проверьте число и повторите ввод.", reply_markup=kb([nav]))
    try:
        nonce = await vl_call("prepare", op, name, str(m.from_user.id), value)
    except (RuntimeError, ValueError, OSError):
        return await m.answer("Проверьте значение и доступность клиента.", reply_markup=kb([nav]))
    await state.clear()
    await m.answer(f"{label} для {name}?", reply_markup=kb([
        [("Подтвердить в течение 2 минут", "vl:confirm:" + nonce)], nav]))


async def vl_menu(c, state, action):
    if c.message.chat.type != "private" or c.from_user.id != c.message.chat.id:
        return await c.message.answer("VLESS доступен администратору в личном чате.")
    await state.clear()
    nav = kb([back("vl:menu")])
    try:
        op, _, name = action.partition(":")
        if op in ("settings", "inputs", "primary", "save", "field", "keys", "newkeys", "newid", "history", "retire", "cert", "choice", "scope", "future", "everyone"):
            return await vl_settings(c, state, op, name)
        if op == "add":
            await state.set_state(Flow.vless_name)
            return await show(c, "Введите имя. Для временного клиента добавьте срок в днях, например ivan 7.", nav)
        if op == "probe":
            await state.set_state(Flow.vless_probe)
            return await show(c, "Введите домен из своего списка AntiZapret. Проверим выдачу Fake IP и соединение по TCP 443.",
                              kb([back("vl:doctor")]))
        if op == "doctor":
            _, out, err = await asyncio.to_thread(run, ["/usr/local/bin/awg-doctor", "--vless-only", "--json"])
            return await show_doctor(c, render_doctor(out, err), kb([[("Проверить Fake IP", "vl:probe")], back("vl:menu")]))
        if op == "confirm":
            await vl_call("confirm", name, str(c.from_user.id))
            return await show(c, "Готово. Изменения сохранены.", nav)
        try:
            users = await vl_call("list", "--all")
        except RuntimeError:
            # A tools-only upgrade can leave the previous VLESS CLI installed.
            users = await vl_call("list")
        modern = all(isinstance(v, dict) for v in users.values())
        if not modern:
            users = {n: dict(expires=v) for n, v in users.items()}
        if op in ("menu", "page"):
            return await show(c, *vl_page(users, int(name) if name.isdigit() else 0))
        if op in ("tls", "settls"):
            name, _, value = name.partition(":")
            if name not in users or not modern:
                return await show(c, "Клиент недоступен.", nav)
            if op == "tls":
                return await show(c, *vl_transport_menu(name, users[name], value))
            key, _, choice = value.partition(":")
            nonce = await vl_call("prepare", "transport", name, str(c.from_user.id), value)
            desc = "вернуть настройки по умолчанию"
            if choice != "default":
                fp, split = choice.split(":")
                desc = "uTLS " + fp
                if key != "vpn":
                    desc += ", разбиение " + ("включено" if split == "on" else "выключено")
            return await show(c, f"{name} · {VL_FORMATS[key]}\n{desc}\nПосле применения обновите подписку "
                              "или получите новую ссылку.", kb([
                                  [("Применить в течение 2 минут", "vl:confirm:" + nonce)],
                                  back(f"vl:tls:{name}:{key}")]))
        if name not in users:
            return await show(c, "Клиент недоступен.", nav)
        info = users[name]
        if op == "connect":
            rows = [[(label, f"vl:connect-{scope}:{name}")] for scope, label in VL_PAGES.items()]
            return await show(c, f"Подключение · {name}\nВыберите доступ для получателя ссылки.",
                              kb(rows + [back("vl:user:" + name)]))
        if op.startswith("connect-") and op[8:] in VL_PAGES:
            if not await vl_page_link(c.message, name, op[8:]):
                return await show(c, "Этот вариант недоступен. Проверьте HTTPS и включённые входы.",
                                  kb([back("vl:connect:" + name)]))
            return await vl_home(c.message)
        if op in ("renew", "quota"):
            await state.set_state(Flow.vless_access)
            await state.update_data(client=name, operation=op)
            prompt = ("Введите число дней. Срок продлевается от даты окончания, а для истёкшего или бессрочного "
                      "клиента отсчитывается от сегодняшнего дня. 0 снимает ограничение. Расход сохраняется."
                      if op == "renew" else
                      "Введите общий лимит в ГБ для обоих режимов, например 10 или 0,5. "
                      "Учитываются оба направления с момента включения лимита. Изменение объёма сохраняет расход. "
                      "0 снимает лимит. Проверка примерно каждые 15 секунд. При исчерпании блокируются новые "
                      "подключения. Открытые потоки могут продолжать передачу.")
            return await show(c, prompt, kb([back("vl:user:" + name)]))
        if op.startswith("tls-") and op[4:] in ("xhttp", *VL_XHTTP_LINKS, *VL_XHTTP_FILES):
            return await vl_xhttp(c, op[4:], name, tls=True)
        if op == "xhttp" or op in VL_XHTTP_LINKS or op in VL_XHTTP_FILES:
            return await vl_xhttp(c, op, name)
        tcp_flags = ("--tcp",) if "primary" in info else ()
        if not info.get("tcp", True) and op in ("tcp", "vpnsub", "vpnlink", "send", "sendvpn", "happ",
                                                "happfull", "v2rayng", "v2rayng-tun", "singbox"):
            return await show(c, "TCP Reality выключен. Откройте список доступных конфигов.", nav)
        if op in ("download", "tcp"):
            parent = "vl:user:" + name
            xhttp = False
            if op == "download" and modern:
                try:
                    settings = await vl_call("settings")
                    xhttp = bool(settings.get("xhttp_port") or settings.get("tls_port"))
                except RuntimeError:
                    # Keep the original downloads available with older CLI versions.
                    pass
            if xhttp:
                choices = [("tcp", "TCP Reality", "tcp", settings.get("port", 1)),
                           ("xhttp", "XHTTP Reality", "xhttp", settings.get("xhttp_port")),
                           ("tls", "XHTTP TLS", "tls-xhttp", settings.get("tls_port"))]
                choices.sort(key=lambda item: item[0] != settings.get("primary"))
                rows = [[(label, f"vl:{action}:{name}")] for _, label, action, enabled in choices if enabled]
                if len(rows) == 1:
                    return await vl_xhttp(c, "xhttp", name, settings, tls=bool(settings.get("tls_port")))
                return await show(c, f"Скачать конфиг · {name}\nВыберите транспорт. Срок и лимит общие.",
                                  kb(rows + [back(parent)]))
            if op == "tcp":
                parent = "vl:download:" + name
            return await show(c, f"Скачать конфиг · {name}\nПодписку можно обновлять в приложении. Ссылка vless:// добавляет один профиль.", kb([
                [("Happ · AntiZapret", "vl:happ:" + name)],
                [("Happ · AntiZapret + полный VPN", "vl:happfull:" + name)],
                [("v2rayNG · AntiZapret", "vl:v2rayng:" + name)],
                [("v2rayNG · AntiZapret с TUN Xray", "vl:v2rayng-tun:" + name)],
                [("sing-box · AntiZapret", "vl:singbox:" + name)],
                [("JSON и ссылка · AntiZapret", "vl:send:" + name)],
                [("Подписка · только полный VPN", "vl:vpnsub:" + name)],
                [("vless:// · полный VPN", "vl:vpnlink:" + name)],
                [("JSON и ссылка · полный VPN", "vl:sendvpn:" + name)],
                back(parent)]))
        if op == "vpnsub":
            links = await vl_call("subscriptions", name, "--vpn-only")
            if not links.get("vpn"):
                return await show(c, "Подписка недоступна. Проверьте HTTPS-адрес подписок.", nav)
            await vl_link(c.message, "vpn", "Подписка · полный VPN", links["vpn"])
            return await vl_home(c.message)
        if op == "vpnlink":
            data = await vl_call("export", name, *tcp_flags)
            await vl_link(c.message, "link", "Полный VPN · vless://", data["link"])
            return await vl_home(c.message)
        if op in ("send", "sendvpn"):
            await vl_send(c.message, name, "vpn" if op == "sendvpn" else "az", flags=tcp_flags)
            return await vl_home(c.message)
        if op in ("happ", "happfull"):
            if not await vl_happ(c.message, name, both=op == "happfull", flags=tcp_flags):
                return await show(c, "Подписка недоступна. Проверьте HTTPS-адрес --base и пул FakeDNS.", nav)
            return await vl_home(c.message)
        if op in ("v2rayng", "v2rayng-tun", "singbox"):
            links = await vl_call("subscriptions", name, *tcp_flags)
            if not links.get(op):
                return await show(c, "Подписка недоступна. Проверьте HTTPS-адрес --base и пул FakeDNS.", nav)
            label = {"v2rayng": "v2rayNG · AntiZapret",
                     "singbox": "sing-box · AntiZapret",
                     "v2rayng-tun": "v2rayNG · AntiZapret с TUN Xray"}[op]
            await vl_link(c.message, op, label, links[op])
            return await vl_home(c.message)
        if op in ("delete", "rotate", "reset-quota"):
            nonce = await vl_call("prepare", op, name, str(c.from_user.id))
            label = {"delete": "Удалить оба профиля", "rotate": "Заменить все ссылки подписок",
                     "reset-quota": "Обнулить расход лимита, сохранив общую статистику"}[op]
            return await show(c, f"{label} для {name}?", kb([
                [("Подтвердить в течение 2 минут", "vl:confirm:" + nonce)], back("vl:user:" + name)]))
        lines = [await asyncio.to_thread(stats, "client", name, "vless")]
        reason = vl_status(info)
        lines.append("\n⏸ Доступ приостановлен · " + reason if reason else "\n🟢 Доступ открыт")
        lines.append(time.strftime("До %Y-%m-%d %H:%M UTC", time.gmtime(info["expires"]))
                     if info["expires"] else "Без ограничения срока")
        rows = [] if reason else [[("📥 Скачать конфиг", "vl:download:" + name)]]
        if not reason and info.get("pages"):
            rows.insert(0, [("🔗 Страница подключения", "vl:connect:" + name)])
        if modern:
            rows.append([("⚙️ Настройки подключения", "vl:tls:" + name)])
            rows.append([("📅 Срок и продление", "vl:renew:" + name), ("📊 Лимит", "vl:quota:" + name)])
            if info.get("limit"):
                used = info["up"] + info["down"]
                lines.append(f"Расход лимита · {_human_bytes(used)} из {_human_bytes(info['limit'])}")
                rows.append([("Обнулить расход лимита", "vl:reset-quota:" + name)])
            else:
                lines.append("Без лимита трафика")
        page = sorted(users, key=str.casefold).index(name) // CLIENTS_PER_PAGE
        rows.extend([[("Заменить все ссылки подписок", "vl:rotate:" + name)],
                     [("Удалить", "vl:delete:" + name)], back(f"vl:page:{page}" if page else "vl:menu")])
        return await show(c, "\n".join(lines), kb(rows))
    except (RuntimeError, ValueError, OSError):
        return await show(c, "Операция VLESS не подтверждена. Проверьте список и az-vless doctor.", kb([back()]))


# ── все callbacks (через show() — редактирование одного сообщения) ───────────

@dp.callback_query()
async def on_cb(c: CallbackQuery, state: FSMContext):
    if not is_admin(c.message.chat.id):
        return await c.answer("⛔️", show_alert=True)
    d = c.data or ""
    await c.answer()

    if d.startswith("vl:"):
        return await vl_menu(c, state, d[3:])

    if standalone_vless() and d not in ("menu:main", "info:server", "doctor:run"):
        await state.clear()
        return await show(c, menu_header(), main_menu())

    if d == "menu:main":
        await state.clear()
        return await show(c, menu_header(), main_menu())

    if d == "info:server":
        return await show(c, await asyncio.to_thread(stats, "server"),
                          kb([[("🔄 Обновить", "info:server")], back()]), stamp=True)

    if d == "clients:menu":
        return await show(c, "👥 <b>Клиенты</b>", clients_menu())

    if d == "clients:list" or d.startswith("clients:list:"):
        # Страница: раньше список рисовался одним экраном с жёстким срезом [:80].
        # На сервере с сотней клиентов это молча теряло хвост, а листать сотню
        # кнопок в одном сообщении всё равно невозможно.
        page = 0
        if d.startswith("clients:list:"):
            try: page = max(0, int(d.rsplit(":", 1)[1]))
            except ValueError: page = 0
        az = [("antizapret", n) for n in awg_names("antizapret")]
        vp = [("vpn", n) for n in awg_names("vpn")]
        # клиенты слоя 3.0 живут в тех же каталогах, просто другие сервисы
        for _s3 in ("antizapret3", "vpn3", "antizapret31", "vpn31"):
            az += [(_s3, n) for n in awg_names(_s3)]
        van = [("vanilla", n) for n in vanilla_wg_names()]
        ov = [("ovpn", n) for n in ovpn_names()]
        allc = az + vp + van + ov
        pages = max(1, (len(allc) + CLIENTS_PER_PAGE - 1) // CLIENTS_PER_PAGE)
        page = min(page, pages - 1)
        chunk = allc[page * CLIENTS_PER_PAGE:(page + 1) * CLIENTS_PER_PAGE]
        rows = []
        for svc, n in chunk:
            tag = {**SVC_TAG, "vanilla": "🅰️", "ovpn": "📄"}[svc]
            rows.append([(f"{tag} {n}", f"cli:{svc}:{n}")])
        if not rows:
            rows = [[("(клиентов нет)", "clients:menu")]]
        if pages > 1:
            # По краям листаем по кругу: с первой страницы «назад» уводит на
            # последнюю. Так до хвоста списка добираться одним нажатием.
            prev_p = (page - 1) % pages
            next_p = (page + 1) % pages
            rows.append([("⬅️", f"clients:list:{prev_p}"),
                         (f"стр. {page + 1}/{pages}", f"clients:list:{page}"),
                         ("➡️", f"clients:list:{next_p}")])
        rows.append(back("clients:menu"))
        legend = ("Выбери клиента:\n"
                  "🌐 AWG 2.0 · AntiZapret (split)   🔒 AWG 2.0 · полный VPN\n")
        if layers_available()[1]:
            legend += f"🌐³ AWG {primary_version()} · AntiZapret   🔒³ AWG {primary_version()} · полный VPN\n"
        if has_parallel31():
            legend += "🌐³·¹ AWG 3.1 · AntiZapret   🔒³·¹ AWG 3.1 · полный VPN\n"
        legend += "🅰️ сток WG   📄 OpenVPN"
        if pages > 1:
            legend += f"\n\nВсего {len(allc)}, показаны {page * CLIENTS_PER_PAGE + 1}–{page * CLIENTS_PER_PAGE + len(chunk)}."
        return await show(c, legend, kb(rows))

    if d.startswith("cli:"):
        _, svc, name = d.split(":", 2)
        tag = {**SVC_TITLE,
               "vanilla": "Стоковый WG · AntiZapret + Полный VPN",
               "ovpn": "OpenVPN"}.get(svc, svc)
        return await show(c, f"👤 <b>{html.escape(name)}</b>\n{tag}", client_menu(svc, name))

    if d.startswith("clinfo:"):
        _, svc, name = d.split(":", 2)
        if svc == "ovpn":
            # живые сессии (гео/IP/трафик сейчас) + накопленная история из БД
            live = ovpn_status(name)
            hist = stats("client", name, "openvpn")
            body = live
            if hist and "не найден" not in hist:
                body = live + "\n\n— — —\n" + hist
            return await show(c, body,
                              kb([[("🔄 Обновить", f"clinfo:{svc}:{name}")],
                                  [("⬅️ Назад", f"cli:{svc}:{name}")]]), stamp=True)
        # Имя клиента уникально только внутри слоя: 'phone' может быть и в 2.0,
        # и в 3.0, и в ванили. Поэтому статистику всегда просим с origin.
        origin = {"vanilla": "vanilla", "antizapret3": "awg3", "vpn3": "awg3",
                  "antizapret31": "awg31", "vpn31": "awg31"}.get(svc, "awg2")
        args = ["client", name, origin]
        return await show(c, stats(*args),
                          kb([[("🔄 Обновить", f"clinfo:{svc}:{name}")],
                              [("⬅️ Назад", f"cli:{svc}:{name}")]]), stamp=True)

    if d.startswith("cldl:"):
        _, svc, name = d.split(":", 2)
        await show(c, f"📥 Отправляю конфиг <b>{html.escape(name)}</b>…",
                   kb([[("⬅️ Назад", f"cli:{svc}:{name}")]]))
        if svc == "ovpn":
            await send_ovpn_files(c.message.chat.id, name)
        elif svc == "vanilla":
            await send_vanilla_wg_files(c.message.chat.id, name)
        else:
            await send_awg_files(c.message.chat.id, svc, name)
        # после файлов — заново открыть меню отдельным сообщением
        await bot.send_message(c.message.chat.id, menu_header(),
                               parse_mode="HTML", reply_markup=main_menu())
        return

    if d.startswith("cldel:"):
        _, svc, name = d.split(":", 2)
        if svc == "ovpn":
            rc, out, err = run_client_sh(["2", name], timeout=120)
        elif svc == "vanilla":
            rc, out, err = run_client_sh(["5", name], timeout=120)  # WG delete
        else:
            rc, out, err = run([CLIENT_SH, "del", name, svc])
        txt = (f"🗑 Удалён: {html.escape(name)}" if rc == 0
               else f"❌ {html.escape(err or out)[:500]}")
        return await show(c, txt, kb([[("⬅️ К списку", "clients:list")], back()]))

    if d == "awg:menu":
        # если поднят и слой 3.0 — сперва спрашиваем версию протокола,
        # иначе оставляем прежний экран без лишнего шага
        _l2, _l3 = layers_available()
        if has_parallel31():
            rows = [[(title, "awgver:" + key)] for key, title, enabled in
                    (("2", "AmneziaWG 2.0", _l2), ("3", "AmneziaWG " + primary_version(), _l3),
                     ("31", "AmneziaWG 3.1", True)) if enabled]
            return await show(c, "Выберите профиль", kb(rows + [back("clients:menu")]))
        if _l3 and _l2:
            return await show(c, "Выберите версию, которую поддерживает устройство",
                              kb([[("AmneziaWG 2.0", "awgver:2")],
                                  [(f"AmneziaWG {primary_version()}", "awgver:3")],
                                  back("clients:menu")]))
        suff = "3" if (_l3 and not _l2) else ""
        return await show(c, "AmneziaWG — тип:", kb([
            [("🌐 AntiZapret (split)", f"awgsvc:antizapret{suff}")],
            [("🔒 Полный VPN", f"awgsvc:vpn{suff}")], back("clients:menu")]))

    if d.startswith("awgver:"):
        key = d.split(":", 1)[1]
        if key not in ("2", "3", "31") or (key == "31" and not has_parallel31()):
            return
        suff = "" if key == "2" else key
        ver = {"2": "2.0", "3": primary_version(), "31": "3.1"}[key]
        return await show(c, f"AmneziaWG {ver} — тип туннеля:", kb([
            [("🌐 AntiZapret (split)", f"awgsvc:antizapret{suff}")],
            [("🔒 Полный VPN", f"awgsvc:vpn{suff}")], back("awg:menu")]))
    if d.startswith(("awgsvc:", "tempad:", "awgpreset:")):
        parts = d.split(":")
        if len(parts) != {"awgsvc": 2, "tempad": 3, "awgpreset": 4}[parts[0]]:
            return
        svc = parts[1]
        ttl = parts[2] if len(parts) >= 3 else ""
        if svc not in SVC_TITLE or ttl not in ("", "1h", "6h", "1d", "7d", "30d"):
            return
        if parts[0] == "tempad" and not ttl:
            return
        legacy = svc.endswith("3") and primary_version() == "3.0"
        if parts[0] != "awgpreset" and not legacy:
            await state.clear()
            prefix = f"awgpreset:{svc}:{ttl}:"
            previous = "temptype:" + svc if ttl else "awg:menu"
            return await show(c, SVC_TITLE[svc] + (f" · {ttl}" if ttl else "") +
                              "\n\nВыберите маскировку нового клиента. "
                              "У каждого нового TestA свой пакет QUIC. Он сохраняется при повторной выдаче. "
                              "Для TestA/B/C Jc = 0, MTU = 1280. Настройки сервера и других клиентов сохранятся.",
                              kb([[("По настройкам слоя", prefix + "default")],
                                  *[[(label, prefix + key)] for key, label in CLIENT_PRESETS.items()],
                                  back(previous)]))
        preset = parts[3] if parts[0] == "awgpreset" else "default"
        if preset != "default" and (legacy or preset not in CLIENT_PRESETS):
            return
        return await ask_name(c, state, kind="temp_awg" if ttl else "awg", svc=svc, ttl=ttl, preset=preset)

    if d == "vanilla:add":
        return await ask_name(c, state, kind="vanilla")

    if d == "ovpn:menu":
        return await show(c, "OpenVPN — срок сертификата:", kb([
            [("1 год", "ovpndays:365"), ("3 года", "ovpndays:1095")],
            [("10 лет", "ovpndays:3650")], back("clients:menu")]))
    if d.startswith("ovpndays:"):
        return await ask_name(c, state, kind="ovpn", days=d.split(":", 1)[1])

    if d == "temp:menu":
        rows = []
        if has_awg_layer():
            _l2, _l3 = layers_available()
            if has_parallel31():
                rows.extend([[(SVC_TITLE[svc], "temptype:" + svc)] for svc in ("antizapret31", "vpn31")])
            # подпись версии добавляем только когда слоёв два — иначе лишний шум
            v2 = " 2.0" if _l3 and _l2 else ""
            if _l2:
                rows.append([(f"🌐 AWG{v2} AntiZapret", "temptype:antizapret")])
                rows.append([(f"🔒 AWG{v2} Полный VPN", "temptype:vpn")])
            if _l3:
                rows.append([(f"🌐³ AWG {primary_version()} AntiZapret", "temptype:antizapret3")])
                rows.append([(f"🔒³ AWG {primary_version()} Полный VPN", "temptype:vpn3")])
        if has_openvpn():
            rows.append([("📄 OpenVPN", "temptype:ovpn")])
        rows.append(back("clients:menu"))
        return await show(c, "Временный клиент — тип:", kb(rows))
    if d.startswith("temptype:"):
        t = d.split(":", 1)[1]
        if t == "ovpn":
            return await show(c, "Срок (OpenVPN — сертификат):", kb([
                [("1 день", "tempod:1"), ("7 дней", "tempod:7")],
                [("30 дней", "tempod:30")], back("clients:menu")]))
        return await show(c, "Время жизни (авто-удаление):", kb([
            [("1 час", f"tempad:{t}:1h"), ("6 часов", f"tempad:{t}:6h")],
            [("1 день", f"tempad:{t}:1d"), ("7 дней", f"tempad:{t}:7d")],
            [("30 дней", f"tempad:{t}:30d")], back("clients:menu")]))
    if d.startswith("tempod:"):
        return await ask_name(c, state, kind="temp_ovpn", days=d.split(":", 1)[1])

    # ═══ ОБНОВЛЕНИЕ ══════════════════════════════════════════════════════════

    if d == "upd:menu":
        return await show(c, "🔄 <b>Обновление</b>", upd_menu())

    if d == "upd:check":
        await show(c, "🔎 Проверяю изменения кода на GitHub…", kb([back("upd:menu")]))
        rc, out, err = await asyncio.get_event_loop().run_in_executor(
            None, lambda: run([PY, RUNNER_PY, "check-updates"], timeout=90))
        try:
            ch = json.loads(out)
        except Exception:  # noqa: BLE001
            return await show(c, f"❌ Не удалось проверить: {html.escape((err or out)[:300])}",
                              kb([back("upd:menu")]))
        az, lay = ch.get("antizapret", {}), ch.get("layer", {})

        def _line(name, info, action):
            if not info.get("known"):
                return f"• {name}: не с чем сравнить (обновись — запомню версию)"
            if info.get("changed"):
                return f"• {name}: 🟢 есть изменения кода → {action}"
            return f"• {name}: ✅ актуально, обновлять не обязательно"

        txt = ("🔎 <b>Проверка обновлений (код, не списки)</b>\n\n"
               + _line("AntiZapret", az, "обнови из терминала (см. ниже)") + "\n"
               + _line("Слой AWG 2.0/3", lay, "кнопка «Обновить AWG 2.0/3»") + "\n\n"
               "Полное обновление AntiZapret делается штатной командой в терминале "
               "сервера:\n<code>bash &lt;(wget -qO- --no-hsts --inet4-only "
               "https://raw.githubusercontent.com/GubernievS/AntiZapret-VPN/main/"
               "setup.sh)</code>\n\n"
               "Списки блокировок — отдельной кнопкой «Обновить списки».")
        return await show(c, txt, kb([back("upd:menu")]))

    # ═══ НАСТРОЙКИ ANTIZAPRET (штатные функции GubernievS) ═══════════════════

    if d == "azcfg:menu":
        rows = []
        if has_openvpn():
            rows.append([("🩹 Патч OpenVPN (анти-цензура)", "azcfg:patch")])
            rows.append([("⚡ OpenVPN DCO вкл/выкл", "azcfg:dco")])
        rows.append([("📝 include-hosts (в туннель)", "azcfg:edit:include-hosts")])
        rows.append([("📝 exclude-hosts (мимо туннеля)", "azcfg:edit:exclude-hosts")])
        rows.append([("📝 include-ips (IP в туннель)", "azcfg:edit:include-ips")])
        rows.append(back())
        note = ("⚙️ <b>Настройки AntiZapret</b>\n"
                "Штатные функции. Правки списков хостов/IP применяются после "
                "«🔄 Обновление → 📋 Обновить списки».")
        if not has_openvpn():
            note += "\n\n(OpenVPN не установлен — патч и DCO скрыты.)"
        return await show(c, note, kb(rows))

    if d == "azcfg:patch":
        return await show(c, "🩹 <b>Анти-цензурный патч OpenVPN</b> (только UDP)\n"
                          "0) Нет — снять патч\n"
                          "1) Strong — рекомендуется\n"
                          "2) Error-free — если Strong рвёт связь (роутеры MikroTik)",
                          kb([[("0", "azcfg:patchset:0"), ("1", "azcfg:patchset:1"),
                               ("2", "azcfg:patchset:2")], back("azcfg:menu")]))
    if d.startswith("azcfg:patchset:"):
        val = d.split(":")[2]
        logf = f"{LOG_DIR}/az-patch-openvpn.log"
        rc, _, err = start_bg_unit("az-patch-openvpn",
                                   ["bash", "/root/antizapret/patch-openvpn.sh", val], logf)
        if rc != 0:
            return await show(c, f"❌ {html.escape(err)[:300]}", kb([back("azcfg:menu")]))
        return await watch_unit(c, "az-patch-openvpn", logf,
                                f"🩹 <b>Патч OpenVPN → {val}…</b>",
                                "✅ Готово (клиентам может понадобиться переподключение).",
                                back_cb="azcfg:menu")

    if d == "azcfg:dco":
        return await show(c, "⚡ <b>OpenVPN DCO</b> (Data Channel Offload, ускорение)\n"
                          "Требуется OpenVPN 2.7.",
                          kb([[("Включить", "azcfg:dcoset:y"),
                               ("Выключить", "azcfg:dcoset:n")], back("azcfg:menu")]))
    if d.startswith("azcfg:dcoset:"):
        val = d.split(":")[2]
        logf = f"{LOG_DIR}/az-dco.log"
        rc, _, err = start_bg_unit("az-dco",
                                   ["bash", "/root/antizapret/openvpn-dco.sh", val], logf)
        if rc != 0:
            return await show(c, f"❌ {html.escape(err)[:300]}", kb([back("azcfg:menu")]))
        return await watch_unit(c, "az-dco", logf,
                                f"⚡ <b>DCO → {'вкл' if val=='y' else 'выкл'}…</b>",
                                "✅ Готово.", back_cb="azcfg:menu")

    if d.startswith("azcfg:edit:"):
        which = d.split(":", 2)[2]
        path = f"/root/antizapret/config/{which}.txt"
        cur = ""
        try:
            cur = open(path, encoding="utf-8").read().strip()
        except OSError:
            pass
        shown = cur if cur else "(пусто)"
        if len(shown) > 1500:
            shown = shown[:1500] + "\n…(первые 1500 символов)"
        titles = {"include-hosts": "домены В туннель",
                  "exclude-hosts": "домены МИМО туннеля",
                  "include-ips": "IP/подсети В туннель"}
        return await show(c, f"📝 <b>{which}.txt</b> — {titles.get(which, '')}\n\n"
                          f"<pre>{html.escape(shown)}</pre>\n\n"
                          "После правок нужно «📋 Обновить списки».",
                          kb([[("➕ Добавить строки", f"azcfg:add:{which}")],
                              [("🗑 Очистить файл", f"azcfg:clear:{which}")],
                              back("azcfg:menu")]))

    if d.startswith("azcfg:add:"):
        which = d.split(":", 2)[2]
        _azcfg_edit[c.from_user.id] = which
        await state.set_state(Flow.azcfg_input)
        return await show(c, f"✏️ Пришли строки для добавления в <b>{which}.txt</b> "
                          "(каждая с новой строки). Строка вида «-значение» — удалить её.",
                          kb([back("azcfg:menu")]))

    if d.startswith("azcfg:clear:"):
        which = d.split(":", 2)[2]
        path = f"/root/antizapret/config/{which}.txt"
        try:
            open(path, "w", encoding="utf-8").close()
        except OSError as e:
            return await show(c, f"❌ {e}", kb([back("azcfg:menu")]))
        return await show(c, f"🗑 <b>{which}.txt</b> очищен.\n"
                          "Применится после «📋 Обновить списки».",
                          kb([[("📋 Обновить списки сейчас", "upd:doall")],
                              back("azcfg:menu")]))

    # ── списки АнтиЗапрета (doall.sh) — быстро и безопасно
    if d == "upd:doall":
        logf = f"{LOG_DIR}/az-doall.log"
        rc, _, err = start_bg_unit("az-doall", ["bash", DOALL_SH], logf)
        if rc != 0:
            return await show(c, f"❌ {html.escape(err)[:400]}", kb([back("upd:menu")]))
        return await watch_unit(c, "az-doall", logf, "📋 <b>Обновление списков…</b>",
                                "✅ Списки обновлены (custom-хук обновил и правила слоя AmneziaWG).")

    if d == "upd:result":
        return await show(c, update_text(read_update()),
                          kb([[("🔄 Обновить статус", "upd:result")], back("upd:menu")]))
    if (d in ("upd:awg", "updawg:go", "updawg:safe") and INSTALL_SH_URL.startswith(OFFICIAL)
            and not os.access(UPDATE_CLI, os.X_OK)):
        return await show(c, "В установленной версии AWG нет команды безопасного обновления. "
                          "Для обновления самого AWG воспользуйтесь инструкцией в README через SSH.",
                          kb([back("upd:menu")]))
    if d in ("upd:awg", "updawg:go"):
        return await show(c, "🛡 <b>Безопасное обновление AWG</b>\n\n"
                          "Сначала сохраню и проверю бэкап. После установки проверю настройки, "
                          "клиентов и туннели. При ошибке верну предыдущую версию и повторю проверку.\n\n"
                          "Возможен короткий разрыв связи. Итог получат администраторы.",
                          kb([[("✅ Обновить с откатом при ошибке", "updawg:safe")], back("upd:menu")]))
    if d == "updawg:safe":
        message = await asyncio.to_thread(start_update)
        return await show(c, message, kb([[("📋 Результат обновления", "upd:result")], back("upd:menu")]))

    # ── перенастройка обфускации кнопками (порты и клиентские ключи не меняются)
    #    reconf:*  — слой 2.0, reconf3:* — слой 3.0. Шаги и вид меню одинаковые.
    if d == "reconf:preset":
        _l2, _l3 = layers_available()
        if _l3 and _l2:
            # оба слоя: сперва спрашиваем, какому менять профиль
            return await show(c, "🛠 <b>Перенастройка обфускации</b>\nКакой слой:",
                              kb([[("AmneziaWG 2.0", "reconf:preset:2")],
                                  [("AmneziaWG " + primary_version(), "reconf3:preset")],
                                  back("upd:menu")]))
        if _l3 and not _l2:
            d = "reconf3:preset"
    if d in ("reconf:preset", "reconf:preset:2", "reconf3:preset"):
        p = "reconf3" if d.startswith("reconf3") else "reconf"
        ttl = " " + primary_version() if p == "reconf3" else ""
        # Для слоя 3.0 «поменьше шума» значит не то, что для 2.0: router и low
        # объявлены с header_protection=False, content_padding=None и
        # timings=False. Выбрав их, владелец получает слой 3.0 без единого
        # признака 3.0 — и потом ищет поломку там, где её нет.
        hint = ("\n\n⚠️ <b>router</b> и <b>low</b> — без header protection, "
                "паддинга и таймингов: без опций 3.1 слой работает как 2.0.\n"
                "Полный набор функций начинается с <b>medium</b>." if p == "reconf3" else "")
        return await show(c, f"🛠 <b>Перенастройка обфускации{ttl}</b>\n"
                          f"Интенсивность:{hint}",
                          kb([[("router", f"{p}:p:router"), ("low", f"{p}:p:low")],
                              [("medium", f"{p}:p:medium"), ("high", f"{p}:p:high")],
                              [("paranoid", f"{p}:p:paranoid")], back("obf:menu")]))
    if d.startswith("reconf:p:") or d.startswith("reconf3:p:"):
        p, _, preset = d.split(":", 2)
        return await show(c, f"Пресет <b>{preset}</b>. Мимикрия:",
                          kb([[("авто", f"{p}:t:{preset}:auto"),
                               ("quic", f"{p}:t:{preset}:quic"),
                               ("tls", f"{p}:t:{preset}:tls")],
                              [("web", f"{p}:t:{preset}:web"),
                               ("voip", f"{p}:t:{preset}:voip"),
                               ("dns", f"{p}:t:{preset}:dns")],
                              [("mixed", f"{p}:t:{preset}:mixed")],
                              back(f"{p}:preset")]))
    if d.startswith("reconf:t:") or d.startswith("reconf3:t:") \
            or d in ("obf:regen", "obf:regen:3", "obf:31:on", "obf:31:omit"):
        # Шаг подтверждения. Раньше выбор шаблона применял профиль СРАЗУ, и одно
        # случайное нажатие отключало всех клиентов слоя без единого вопроса.
        # Кнопка «новые сигнатуры» делала то же самое и вовсе без экрана: она
        # зовёт --regenerate, а тот сам ставит APPLY=1 и перезапускает интерфейсы.
        mode = d.split(":")[-1] if d.startswith("obf:31:") else ""
        if mode:
            v3, preset, tpl = True, "", ""
            go = "obf:31:go:" + mode
            btn, home = "Да, сменить antizapret3 и vpn3", "obf:menu"
        elif d.startswith("obf:regen"):
            v3 = d.endswith(":3"); preset = ""; tpl = ""
            go = "obf:regen:go:3" if v3 else "obf:regen:go"
            btn, home = "🎲 Да, перевыпустить сигнатуры", "obf:menu"
        else:
            p, _, preset, tpl = d.split(":", 3)
            v3 = p == "reconf3"
            go = f"{p}:go:{preset}:{tpl}"
            btn, home = "✅ Да, сменить профиль", f"{p}:preset"
        ver, other = ("3.x (antizapret3 и vpn3)", "2.0") if v3 else ("2.0", "3.x")
        n = layer_client_count(v3)
        who = (f"<b>{n}</b>" if n is not None
               else "<b>не удалось определить</b> — проверь <code>awg-client list</code>")
        if mode:
            what = ("Включить RandomTrailers и DisableCookies. Нужны клиенты 3.1. "
                    "Сервер перестанет отправлять cookie-ответы при нагрузке."
                    if mode == "on" else "Убрать оба поля 3.1. Это создаст новый профиль.")
            weak = ""
        elif preset:
            what = f"Новый профиль: <b>{preset}</b> / {tpl}"
            weak = ("\n⚠️ Пресет <b>{}</b> объявлен без header protection. Слой awg3 "
                    "сохранит выбранные опции 3.1.".format(preset)
                    if v3 and preset in OBF_WEAK_FOR_V3 else "")
        else:
            what = ("Пресет остаётся прежним. Параметры генерируются заново "
                    "(I-пакеты и H-диапазоны).")
            weak = ""
        return await show(
            c,
            f"⚠️ <b>Смена профиля обфускации — слой {ver}</b>\n"
            f"{what}{weak}\n\n"
            f"Параметры обфускации обязаны совпадать на сервере и у клиента, "
            f"поэтому <b>все выданные конфиги слоя {ver} перестанут работать</b>.\n"
            f"• затронуто людей: {who}\n"
            f"• конфиги пересоздадутся сами, но каждому придётся заново скачать "
            f"свой (Клиенты → имя → Скачать конфиг)\n"
            f"• туннели слоя {ver} на время операции разорвутся\n"
            f"• слой {other} продолжит работать: его профиль не меняется",
            kb([[(btn, go)], back(home)]))

    if d.startswith("reconf:go:") or d.startswith("reconf3:go:") \
            or d.startswith("obf:regen:go") or d in ("obf:31:go:on", "obf:31:go:omit"):
        mode = d.split(":")[-1] if d.startswith("obf:31:go:") else ""
        if mode:
            v3, preset, tpl = True, "", ""
        elif d.startswith("obf:regen:go"):
            v3 = d.endswith(":3"); preset = ""; tpl = ""
        else:
            p, _, preset, tpl = d.split(":", 3)
            v3 = p == "reconf3"
        ver = "awg3" if v3 else "2.0"
        # Операция долгая: смена профиля перезапускает интерфейсы, а regen-all
        # на сотне клиентов идёт минутами. В обработчике callback её держать
        # нельзя — Telegram оборвёт запрос, а бот всё это время глухой.
        # Юнит заодно служит замком: второй админ получит отказ, а не гонку.
        unit = "awg-obf-reconf"
        logf = f"{LOG_DIR}/awg-obf-reconf.log"
        rc, _, err = start_bg_unit(unit, obf_apply_cmd(v3, preset, tpl, mode), logf)
        if rc != 0:
            return await show(c, f"❌ {html.escape(err)[:400]}", kb([back("obf:menu")]))
        title = (f"🛠 <b>Меняю профиль {ver} на {preset}/{tpl}…</b>" if preset
                 else f"🎲 <b>Перевыпускаю сигнатуры слоя {ver}…</b>")
        await watch_unit(c, unit, logf, title, "", back_cb="obf:menu")
        return await show(c, f"🛠 <b>Слой {ver}</b>\n"
                          f"<pre>{html.escape(log_tail(logf))}</pre>\n\n"
                          f"{obf_result_note(obf_result(), ver, logf)}",
                          kb([back("obf:menu")]), stamp=True)

    if d in ("doctor:run", "doctor:deep", "doctor:selftest"):
        deep = d == "doctor:deep"
        if d == "doctor:selftest":
            await show(c, "🩺 Проверяю выдаваемые конфиги…", kb([back()]))
            rc, out, err = run([PY, "/opt/antizapret-awg/awg-selftest.py", "--all"],
                               timeout=120)
            body = render_selftest(out or err)
        else:
            await show(c, "🩺 Проверяю связность…" +
                       ("\n<i>глубокая проверка поднимает клиента в namespace, "
                        "это до минуты</i>" if deep else ""), kb([back()]))
            rc, out, err = await asyncio.to_thread(run, ["/usr/local/bin/awg-doctor", "--json"]
                               + (["--deep"] if deep else []), timeout=240)
            body = render_doctor(out, err)
        rows = [[("🔄 Ещё раз", d)]]
        if d != "doctor:deep" and not standalone_vless():
            rows.append([("🔬 Глубокая проверка", "doctor:deep")])
        if d != "doctor:selftest" and not standalone_vless() and Path("/opt/antizapret-awg/awg-selftest.py").is_file():
            rows.append([("📄 Проверить конфиги клиентов", "doctor:selftest")])
        if os.path.isfile(VLESS):
            rows.append([("Проверить Fake IP VLESS", "vl:probe")])
        rows.append(back())
        return await show_doctor(c, body, kb(rows))

    if d.startswith("parallel31:"):
        if not has_parallel31():
            return await show(c, "Отдельный слой 3.1 не установлен", kb([back("obf:menu")]))
        action = d.split(":", 1)[1]
        if action == "show":
            _, out, err = run([OBF_SH, "--v31", "--show"])
            rows = [[(p, "parallel31:ask:" + p)] for p in ("router", "low", "medium", "high", "paranoid")]
            rows.append([("Обновить сигнатуры", "parallel31:ask:keep")])
            rows.append(back("obf:menu"))
            return await show(c, "<b>Отдельный слой 3.1</b>\n<code>" +
                              html.escape((out or err)[:3300]) + "</code>\nВыберите новый пресет", kb(rows))
        step, _, preset = action.partition(":")
        if preset not in ("router", "low", "medium", "high", "paranoid", "keep"):
            return
        if step == "ask":
            return await show(c, "Изменится только отдельный профиль 3.1. "
                              "Всем его клиентам нужно будет заново импортировать конфиги.",
                              kb([[("Да, сменить профиль 3.1", "parallel31:go:" + preset)],
                                  back("parallel31:show")]))
        if step != "go":
            return
        cmd = obf_apply_cmd(True, "" if preset == "keep" else preset, parallel=True)
        logf = f"{LOG_DIR}/awg-obf-reconf.log"
        rc, _, err = start_bg_unit("awg-obf-reconf", cmd, logf)
        if rc:
            return await show(c, html.escape(err)[:400], kb([back("obf:menu")]))
        await watch_unit(c, "awg-obf-reconf", logf, "Обновляю отдельный профиль 3.1", "", back_cb="obf:menu")
        return await show(c, obf_result_note(obf_result(), "3.1", logf), kb([back("obf:menu")]))

    if d == "obf:menu":
        # у слоёв 2.0 и 3.0 отдельные профили (obfuscation.env / obfuscation3.env):
        # разные интерфейсы, разные датапасы. Если стоят оба — показываем оба ряда.
        _l2, _l3 = layers_available()
        # «Сменить» раньше вело на obf:regen, который пресет НЕ меняет — он
        # лишь перевыпускает сигнатуры внутри прежнего пресета. Смена пресета
        # жила в меню обновлений, где её никто не искал.
        rows = []
        if _l2:
            rows.append([("👁 Показать 2.0", "obf:show"), ("🎲 Новые сигнатуры 2.0", "obf:regen")]
                        if _l3 else [("👁 Показать", "obf:show"),
                                     ("🎲 Новые сигнатуры", "obf:regen")])
        if has_parallel31():
            rows.append([("Отдельный профиль 3.1", "parallel31:show")])
        if _l3:
            if primary_version() == "3.0" and not has_parallel31():
                rows.append([("Перевести действующий 3.0 на 3.1 с заменой конфигов", "obf:31:on")])
            rows.append([("👁 Показать awg3", "obf:show:3"),
                         ("🎲 Новые сигнатуры awg3", "obf:regen:3")])
        rows.append([("🛠 Сменить пресет", "reconf:preset")])
        rows.append(back())
        return await show(c, "🛡 Обфускация:", kb(rows))
    if d in ("obf:show", "obf:show:3"):
        v3 = d.endswith(":3")
        rc, out, err = run([OBF_SH] + (["--v3"] if v3 else []) + ["--show"], env=obf_env())
        head = f"🛡 <b>AmneziaWG {primary_version()}</b>\n" if v3 else ""
        return await show(c, f"{head}<code>{html.escape((out or err)[:3500])}</code>",
                          kb([back("obf:menu")]))
    if d == "backup:run":
        if c.message.chat.id <= 0:
            return await show(c, "Получить ключи можно только в личном чате.", kb([back()]))
        await show(c, "💾 Создаю бэкап…", kb([back()]))
        rc, out, err = run([BACKUP_SH, "backup", "--telegram"], timeout=300)
        path = out.splitlines()[-1].strip() if out else ""
        if rc == 0 and os.path.exists(path):
            await bot.send_document(c.message.chat.id, FSInputFile(path, filename=os.path.basename(path)),
                                    caption="Копия содержит приватные ключи. Храните её в защищённом месте. Настройки бота сохраняются отдельно.")
            return await show(c, "✅ Бэкап отправлен.", kb([back()]))
        return await show(c, f"❌ {html.escape(err or out)[:800]}", kb([back()]))

    if d == "restore:ask":
        _pending_restore.add(c.message.chat.id)
        return await show(c, "♻️ Пришли подписанный .tar.gz этого сервера. Для старых копий, .enc и переноса используй SSH.",
                          kb([[("✖️ Отмена", "menu:main")]]))


# ── приём файла бэкапа ───────────────────────────────────────────────────────

@dp.message(F.document)
async def on_document(m: Message):
    if not is_admin(m.chat.id) or m.chat.id not in _pending_restore:
        return
    fn = (m.document.file_name or "").lower()
    if not fn.endswith((".tar.gz", ".tgz")):
        return await m.answer("Нужен .tar.gz от «Бэкап».")
    _pending_restore.discard(m.chat.id)
    if m.chat.id <= 0:
        return await m.answer("Восстановление доступно только в личном чате.")
    with tempfile.TemporaryDirectory() as work:
        dst = os.path.join(work, "backup.tar.gz")
        f = await bot.get_file(m.document.file_id)
        await bot.download_file(f.file_path, dst)
        note = await m.answer("Проверяю подпись и состав копии перед восстановлением…")
        rc, out, err = run([BACKUP_SH, "restore", dst, "--telegram"], timeout=300)
    await note.edit_text("✅ Восстановлено." if rc == 0 else f"❌ {html.escape(err or out)[:800]}",
                         parse_mode="HTML")
    await m.answer(menu_header(), parse_mode="HTML", reply_markup=main_menu())


# Compatibility with completion markers left by the previous bot.
async def report_pending():
    """После рестарта бота (перезагрузка сервера / обновление слоя) — отчитаться
    о завершившихся фоновых операциях. Флаг reported ставится ТОЛЬКО после
    успешной отправки: сразу после ребута сеть может быть не готова, поэтому
    ждём и повторяем — иначе отчёт потеряется навсегда."""
    st = read_status()
    # (сообщение, каким флагом пометить после успешной отправки)
    jobs = []
    if st.get("awg_upd") == "ok" and not st.get("awg_reported"):
        jobs.append(("✅ <b>Слой AWG 2.0/3 обновлён</b>, бот перезапущен. "
                     "Клиенты и обфускация не менялись.",
                     dict(awg_reported=True, awg_upd=None)))
    elif st.get("awg_upd") == "fail" and not st.get("awg_reported"):
        jobs.append(("❌ <b>Обновление AWG 2.0/3 не удалось.</b> "
                     "Лог: /var/log/az-awg-update.log",
                     dict(awg_reported=True, awg_upd=None)))
    if not jobs:
        return
    for text, flag in jobs:
        sent = False
        for attempt in range(30):                 # до ~5 минут ожидания сети
            for admin in ADMINS:
                try:
                    await bot.send_message(admin, text, parse_mode="HTML")
                    sent = True
                except Exception:  # noqa: BLE001
                    pass
            if sent:
                write_status_flag(**flag)          # помечаем ТОЛЬКО после отправки
                break
            await asyncio.sleep(10)


async def main():
    from aiogram.types import BotCommand
    await bot.set_my_commands([BotCommand(command="start", description="Меню")])
    print(f"AntiZapret-AWG bot up. Admins: {sorted(ADMINS)}")
    # в фоне: ретраи ожидания сети не должны задерживать старт polling
    asyncio.create_task(report_pending())
    await dp.start_polling(bot)


if __name__ == "__main__":
    if sys.argv[1:] == ["--update-worker"]:
        sys.exit(asyncio.run(worker_main()))
    asyncio.run(main())
