# SPDX-License-Identifier: GPL-3.0-or-later
"""Unattended update of an existing installation. Keep the verified archive on failure."""
import fcntl
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile

import awg_archive as archive

BIN = Path(__file__).resolve().parent
ETC = Path("/etc/amnezia/amneziawg")
DEST = Path("/opt/antizapret-awg")
UNIT = Path("/etc/systemd/system/awg-bot.service")
PREFIX = ".layer-"
LOCK = Path("/run/antizapret-awg-update.lock")


def check(condition, message):
    if not condition:
        raise RuntimeError(message)


def run(*args, **kwargs):
    return subprocess.run(args, stdin=subprocess.DEVNULL, check=True, **kwargs)


def active(name):
    return subprocess.run(["systemctl", "is-active", "--quiet", name]).returncode == 0


def files(root):
    return {p.relative_to(root): hashlib.sha256(p.read_bytes()).digest() for p in root.rglob("*") if p.is_file()}


def verify_saved(stage, bot_active):
    # Adding/removing the doctor's temporary peer can change blank lines.
    for saved in (stage / "amneziawg").iterdir():
        current = ETC / saved.name
        old, new = saved.read_bytes(), current.read_bytes()
        if saved.suffix == ".conf":
            old, new = ([line for line in data.splitlines() if line.strip()] for data in (old, new))
        check(old == new, f"Изменился файл {current}")
    check(files(stage / archive.CLIENTS) == files(DEST / "clients"), "Изменились файлы клиентов")
    state = stage / archive.STATE
    for name in ("expiry.tsv", "stats.db"):
        saved, current = state / name, DEST / name
        if saved.exists():
            check(current.is_file(), f"Пропал {name}")
            if name == "expiry.tsv":
                check(saved.read_bytes() == current.read_bytes(), "Изменились сроки клиентов")
    # The installer synchronizes its bot answers with the running configuration.
    answers = archive.env(DEST / "install-state.env")
    for key, value in archive.env(state / "install-state.env").items():
        if key not in ("AWG_BOT_INSTALL", "AWG_BOT_ADMINS", "AWG_BOT_TOKEN"):
            check(answers.get(key) == value, f"Изменился параметр {key}")
    check(UNIT.is_file() == (bot_active is not None), "Изменилось наличие Telegram-бота")
    if bot_active is not None:
        check(active("awg-bot") == bot_active, "Изменилось состояние Telegram-бота")
    official = "https://raw.githubusercontent.com/blindtechnique/az-awg2/"
    bot = archive.env(DEST / "bot.env")
    for key, value in archive.env(state / "bot.env").items():
        if key == "AWG_INSTALL_SH_URL" and value in ("", official + "main/install.sh", official + "beta/install.sh"):
            value = official + (DEST / (PREFIX + "branch")).read_text().strip() + "/install.sh"
        check(bot.get(key) == value, f"Изменился параметр бота {key}")


def update(repo, folder):
    def git(*args):
        return run("git", "-C", repo, *args, capture_output=True, text=True).stdout.strip()

    revision = git("rev-parse", "HEAD")
    short = git("rev-parse", "--short=12", "HEAD")
    branch = git("branch", "--show-current")
    check(branch and branch == os.environ.get("AWG_REPO_BRANCH", branch), "Проверьте ветку Git")
    check((ETC / "services.env").is_file() and DEST.is_dir(), "Сначала установите AWG")
    check(not any((ETC / name).exists() for name in (".restore-in-progress", ".migrate-in-progress")),
          "Сначала завершите восстановление или миграцию")
    bot_active = active("awg-bot") if UNIT.is_file() else None
    print("1/3 Создаю и проверяю резервную копию", flush=True)
    target = folder / "backup.tar.gz"
    run("bash", BIN / "awg-backup.sh", "backup", target, "--include-legacy-bot")
    if os.environ.get("BACKUP_PASS"):
        target = Path(str(target) + ".enc")
    with tempfile.TemporaryDirectory(dir=folder) as tmp:
        stage = Path(tmp) / "stage"
        archive.unpack(target, stage, DEST / ".backup-signing-key")
        os.environ.pop("BACKUP_PASS", None)
        config = stage / "amneziawg"
        services = archive.validate(config, archive.env(config / "services.env"))
        if bot_active is not None:
            bot = archive.env(stage / archive.STATE / "bot.env")
            check(bot.get("AWG_BOT_TOKEN") and bot.get("AWG_BOT_ADMINS"),
                  "В копии нет действующих настроек бота")
        print(f"Копия проверена — {target}", flush=True)
        print(f"2/3 Обновляю {branch} до {revision[:12]} без диалога", flush=True)
        run("bash", repo / "install.sh", "--update", env=dict(os.environ, AWG_VERIFY_UPDATE="1"))
        print("3/3 Проверяю установленную версию, настройки и туннели", flush=True)
        check((DEST / (PREFIX + "branch")).read_text().strip() == branch and
              (DEST / (PREFIX + "rev")).read_text().strip() == short
              and revision == git("rev-parse", "HEAD"), "Не совпадает установленная версия")
        verify_saved(stage, bot_active)
        run("bash", DEST / "awg-doctor.sh", "--deep", "--strict")
        verify_saved(stage, bot_active)
        for iface, (unit, port, _, _) in services.items():
            check(active(unit), f"Служба {unit} не активна")
            archive.verify_live(ETC, iface, port)
    print(f"Обновление и проверка прошли успешно. Резервная копия — {target}")


def main(repo):
    check(os.geteuid() == 0, "Запустите от root")
    with LOCK.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        base = Path(os.environ.get("AWG_BACKUP_DIR", "/root"))
        folder = Path(tempfile.mkdtemp(prefix="az-awg2-before-update-", dir=base.resolve()))
        print(f"Каталог резервной копии — {folder}", flush=True)
        try:
            update(repo, folder)
        except BaseException:
            print(f"Обновление или проверка не завершены. Проверьте вывод и {folder}. "
                  "Автоматического отката нет.", file=sys.stderr)
            raise


if __name__ == "__main__":
    try:
        main(Path(sys.argv[1]))
    except BlockingIOError:
        sys.exit("Другое обновление уже выполняется")
    except (RuntimeError, OSError, ValueError, tarfile.TarError, subprocess.CalledProcessError) as exc:
        sys.exit(f"safe-update: {exc}")
