"""Install only shared management tools. Never invoke AWG installation or expiry."""
import argparse
import fcntl
import getpass
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess as sp
import sys
import tempfile
import time
from contextlib import closing

ROOT = Path(__file__).resolve().parents[1]
DEST = Path("/opt/antizapret-awg")
UNITS = Path("/etc/systemd/system")
BIN = Path("/usr/local/bin")
AWG = Path("/etc/amnezia/amneziawg/services.env")
LOCK = Path("/run/antizapret-awg.lock")
BACKUPS = Path("/var/backups/az-vless-tools")
BOT = "awg-bot.service"
TIMER = "awg-stats.timer"
SCRIPTS = ("awg_stats.py", "awg-doctor.sh", "awg-doctor-deep.py", "awg2-verify-profile.py")


def require(ok, message):
    if not ok:
        raise ValueError(message)


def ctl(*args, check=True):
    return sp.run(["systemctl", *args], check=check, capture_output=True, text=True).stdout.strip()


def state(unit):
    return (ctl("is-enabled", unit, check=False), ctl("is-active", unit, check=False))


def confirm(prompt, default=False):
    answer = input(prompt + (" [Да/нет] " if default else " [да/Нет] ")).strip().lower()
    return answer in ("да", "д", "y", "yes") if answer else default


def credentials():
    require(sys.stdin.isatty(), "Для создания бота нужен терминал")
    token = getpass.getpass("Токен Telegram-бота (ввод скрыт): ").strip()
    admins = input("Telegram ID администраторов через запятую: ").replace(" ", "")
    require(re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token), "Неверный формат токена")
    require(re.fullmatch(r"[1-9][0-9]*(,[1-9][0-9]*)*", admins), "Неверные ID")
    return f"AWG_BOT_TOKEN={token}\nAWG_BOT_ADMINS={admins}\n".encode()


def smoke(python):
    # Import the real handlers without polling Telegram or using production credentials.
    return python.is_file() and sp.run(
        [python, "-IB", "-c", "import runpy,segno,aiogram.types as t; "
         "assert hasattr(t,'CopyTextButton'); runpy.run_path(__import__('sys').argv[1])",
         ROOT / "bot/awg_bot.py"],
        env=dict(os.environ, AWG_BOT_TOKEN="123456:offline", AWG_BOT_ADMINS="1"),
        capture_output=True, timeout=30).returncode == 0


def bot_python(existing, files):
    normal = DEST / "venv/bin/python"
    private = DEST / "vless-bot-venv/bin/python"
    if existing:
        unit = (UNITS / BOT).read_text()
        python = next((p for p in (normal, private)
                       if f"ExecStart={p} {DEST}/bot/awg_bot.py" in unit), None)
        require(python, "Нестандартная служба бота. Проверьте ExecStart")
        if smoke(python):
            return python
        require(python == normal, "Проверьте зависимости vless-bot-venv")
        # Older main installations may lack Telegram copy buttons. Keep all
        # Environment/EnvironmentFile entries and the original AWG interpreter.
        files[UNITS / BOT] = (unit.replace(f"ExecStart={normal} ", f"ExecStart={private} ").encode(),
                              (UNITS / BOT).stat().st_mode & 0o777)
    elif smoke(normal):
        return normal
    # Do not pip-install into the working AWG environment.
    if not smoke(private):
        if sp.run([sys.executable, "-c", "import ensurepip,venv"], capture_output=True).returncode:
            sp.run(["apt-get", "install", "-y", "--no-upgrade", "--no-install-recommends", "python3-venv"],
                   env=dict(os.environ, NEEDRESTART_MODE="l"), check=True)
        sp.run([sys.executable, "-m", "venv", private.parents[1]], check=True)
        sp.run([private, "-m", "pip", "install", "-q", "-r", ROOT / "bot/requirements.txt"], check=True)
        require(smoke(private), "Не удалось проверить зависимости бота")
    return private


def snapshot(db, target):
    if db.exists():
        with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as src, \
                closing(sqlite3.connect(target)) as dst:
            src.backup(dst)
            require(dst.execute("PRAGMA integrity_check").fetchall() == [("ok",)],
                    "Копия базы не прошла проверку")


def replace(path, data, mode):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(data)
            f.flush()
            os.fchmod(f.fileno(), mode)
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


def deploy(files, start_bot, existing):
    link = BIN / "awg-doctor"
    target = DEST / "awg-doctor.sh"
    require(not os.path.lexists(link) or (link.is_symlink() and link.resolve() == target),
            f"Занят путь {link}")
    for path in files:
        require(not path.is_symlink() and (not path.exists() or path.is_file()), f"Проверьте {path}")
    before = {u: state(u) for u in (TIMER, BOT)}
    for unit in ([TIMER] + ([BOT] if start_bot or existing else [])):
        require(before[unit][0] in ("enabled", "disabled", "not-found", "") and
                before[unit][1] in ("active", "inactive", "failed"), f"Проверьте состояние {unit}")
    restart = existing and before[BOT][1] == "active"
    BACKUPS.mkdir(mode=0o700, parents=True, exist_ok=True)
    backup = Path(tempfile.mkdtemp(prefix=time.strftime("%Y%m%d-%H%M%S-"), dir=BACKUPS))
    print("Резервная копия", backup)
    db = DEST / "stats.db"
    snapshot(db, backup / "stats.db")
    changed, touched = [], []
    created_link = False
    reload_units = False
    try:
        for path, (data, mode) in files.items():
            saved = backup / path.relative_to("/")
            if path.exists():
                if path.read_bytes() == data and path.stat().st_mode & 0o777 == mode:
                    continue
                saved.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, saved)
            replace(path, data, mode)
            changed.append((path, saved))
            reload_units |= path.parent == UNITS
        if not link.is_symlink():
            link.symlink_to(target)
            created_link = True
        sp.run([sys.executable, "-I", DEST / "awg_stats.py", "init"],
               env=dict(os.environ, AWG_STATS_DB=str(db)), umask=0o077, check=True)
        if reload_units:
            ctl("daemon-reload")
        if before[TIMER] != ("enabled", "active"):
            touched.append(TIMER)
            ctl("enable", "--now", TIMER)
        ctl("is-active", "--quiet", TIMER)
        if start_bot or (restart and any(p in (DEST / "bot/awg_bot.py", UNITS / BOT) for p, _ in changed)):
            touched.append(BOT)
            if start_bot:
                ctl("enable", "--now", BOT)
            else:
                ctl("restart", BOT)
            time.sleep(2)
            ctl("is-active", "--quiet", BOT)
    except BaseException:
        # Undo unit changes while newly installed unit files still exist.
        # Schema changes are additive. Never roll live counters back to the snapshot.
        for unit in reversed(touched):
            if before[unit][1] != "active":
                ctl("stop", unit, check=False)
            if before[unit][0] != "enabled":
                ctl("disable", unit, check=False)
        if created_link:
            link.unlink(missing_ok=True)
        for path, saved in reversed(changed):
            if saved.exists():
                replace(path, saved.read_bytes(), saved.stat().st_mode & 0o777)
            else:
                path.unlink(missing_ok=True)
        if reload_units:
            ctl("daemon-reload")
        for unit in touched:
            if before[unit][1] == "active":
                ctl("restart", unit)
        raise


def install(args):
    az = BIN / "az-vless"
    require(os.access(az, os.X_OK), "Сначала установите VLESS через bash install.sh --vless")
    help_text = sp.run([az, "stats", "--help"], capture_output=True, timeout=10).stdout
    require(b"--record" in help_text, "Сначала обновите старый модуль через --vless-update")
    bot_unit = UNITS / BOT
    original = bot_unit.read_bytes() if bot_unit.is_file() else None
    existing = original is not None
    env = DEST / "bot.env"
    print("Общий Доктор и накопительная статистика. Включим ежеминутный сбор.")
    print("Копия базы и заменяемых файлов будет в", BACKUPS)
    print("Интерфейсы, ключи, клиенты, таймер истечения и ветка AWG сохраняются.")
    if existing:
        print("Сохраним настройки бота. При смене кода работающий бот перезапустится, остановленный останется выключенным.")
        print("Состояние бота", ctl("is-active", BOT, check=False))
    else:
        print("Можно подключить Telegram-бота отдельно. Для нового бота могут понадобиться python3-venv и зависимости.")
    files = {DEST / name: ((ROOT / "overlay/bin" / name).read_bytes(), 0o755) for name in SCRIPTS}
    if not AWG.exists() and not (DEST / ".layer-branch").exists():
        files[DEST / ".vless-tools"] = (b"standalone\n", 0o600)
    for name in ("awg-stats.service", TIMER):
        unit = UNITS / name
        if not unit.exists():
            data = (ROOT / "bot" / name).read_bytes()
            data = data.replace(b"/opt/antizapret-awg/venv/bin/python", b"/usr/bin/python3")
            files[unit] = (data.replace(b"/opt/antizapret-awg", os.fsencode(DEST)), 0o644)
        elif name.endswith(".service"):
            require(f"{DEST}/awg_stats.py poll" in unit.read_text(), f"Проверьте {unit}")
            dbs = re.findall(r'AWG_STATS_DB=([^\s"\']+)', unit.read_text())
            require(all(Path(path) == DEST / "stats.db" for path in dbs),
                    "Нестандартная база AWG. Проверьте AWG_STATS_DB до обновления")
    if args.plan:
        print("Бот", "обновить" if existing else ("подключить" if args.bot else "по выбору"))
        return
    if not args.yes and not confirm("Установить или обновить инструменты?", True):
        return
    start = not existing and (args.bot or (not args.yes and confirm(
        "Запустить бота с сохранённым bot.env?" if env.exists() else "Добавить Telegram-бота?")))
    if start or existing:
        if start and not env.exists():
            files[env] = (credentials(), 0o600)
        python = bot_python(existing, files)
        files[DEST / "bot/awg_bot.py"] = ((ROOT / "bot/awg_bot.py").read_bytes(), 0o755)
        if start:
            unit = (ROOT / "bot" / BOT).read_text().replace("/opt/antizapret-awg", str(DEST))
            unit = unit.replace(str(DEST / "venv/bin/python"), str(python))
            files[UNITS / BOT] = (unit.encode(), 0o644)
    with LOCK.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        current = bot_unit.read_bytes() if bot_unit.is_file() else None
        require(original == current and not (env in files and env.exists()),
                "Настройки бота изменились. Повторите запуск")
        deploy(files, start, existing)
    # ingest-vless takes the same lock. Run it only after releasing ours.
    if sp.run([az, "stats", "--record"], capture_output=True, timeout=20).returncode:
        raise ValueError("Инструменты установлены, но первый опрос не удался. Проверьте az-vless stats --record")
    print("Статистика VLESS записана. Проверка через awg-doctor.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan", action="store_true", help="показать план без записи")
    parser.add_argument("--yes", action="store_true", help="обновить инструменты без подтверждения")
    parser.add_argument("--bot", action="store_true", help="также подключить нового бота, если его ещё нет")
    args = parser.parse_args()
    try:
        require(os.geteuid() == 0, "Нужен root")
        install(args)
    except (KeyboardInterrupt, EOFError):
        sys.exit("Ввод прерван")
    except (ValueError, OSError, sqlite3.Error, sp.SubprocessError) as exc:
        sys.exit(f"Инструменты VLESS: {exc}. Повторный запуск: bash install.sh --vless-tools")
