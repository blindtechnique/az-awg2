# SPDX-License-Identifier: GPL-3.0-or-later
"""Unattended update of an existing installation. Keep the verified archive on failure."""
import fcntl
import hashlib
import json
import time
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile

import awg_archive as archive
import awg_rollback as rollback

BIN = Path(__file__).resolve().parent
ETC = Path("/etc/amnezia/amneziawg")
DEST = Path("/opt/antizapret-awg")
UNIT = Path("/etc/systemd/system/awg-bot.service")
PREFIX = ".layer-"
LOCK = Path("/run/antizapret-awg.lock")


def report(phase, target):
    # Bot reporting is optional. A messaging failure must never roll back a healthy server.
    path = os.environ.get("AWG_UPDATE_RESULT")
    if path:
        data = dict(phase=phase, backup=str(target), time=int(time.time()))
        try:
            archive.atomic(Path(path), json.dumps(data).encode())
        except OSError:
            print("Не удалось записать статус для бота", file=sys.stderr)


def check(condition, message):
    if not condition:
        raise RuntimeError(message)


def run(*args, **kwargs):
    return subprocess.run(args, stdin=subprocess.DEVNULL, check=True, **kwargs)


def active(name):
    return subprocess.run(["systemctl", "is-active", "--quiet", name]).returncode == 0


def files(root):
    return {p.relative_to(root): hashlib.sha256(p.read_bytes()).digest() for p in root.rglob("*") if p.is_file()}


def verify_profiles(stage):
    # Adding/removing the doctor's temporary peer can change blank lines.
    for saved in (stage / "amneziawg").iterdir():
        current = ETC / saved.name
        old, new = saved.read_bytes(), current.read_bytes()
        if saved.suffix == ".conf":
            old, new = ([line for line in data.splitlines() if line.strip()] for data in (old, new))
        check(old == new, f"Изменился файл {current}")
    check(files(stage / archive.CLIENTS) == files(DEST / "clients"), "Изменились файлы клиентов")


def verify_saved(stage, bot_active):
    verify_profiles(stage)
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


def check_live(services):
    for iface, (unit, port, _, _) in services.items():
        check(active(unit), f"Служба {unit} не активна")
        archive.verify_live(ETC, iface, port)


class UpdateFailure(RuntimeError):
    def __init__(self, message, code):
        super().__init__(message)
        self.code = code


def recover(stage, target, entries, before, services, cause):
    print(f"Ошибка обновления или проверки — {cause}", file=sys.stderr, flush=True)
    report("recovering", target)
    print(f"Возвращаю предыдущую версию из {target}", flush=True)
    try:
        rollback.restore(stage, ETC, DEST, entries, before, active, run)
    except Exception as exc:
        report("recovery_failed", target)
        raise UpdateFailure(f"Откат не завершён. Проверьте службы и архив {target}. Ошибка — {exc}", 3) from exc
    print("Файлы возвращены. Повторно проверяю службы и туннели.", flush=True)
    try:
        # Older installed doctors may return 0 on errors or lack --strict.
        run("bash", BIN / "awg-doctor.sh", "--deep", "--strict")
        check_live(services)
        verify_profiles(stage)
        for path, item, src in entries:
            check(rollback.matches(path, item, src), f"Не восстановлен файл {path}")
        if before[3] is not None:
            check(active("awg-bot") == before[3], "Проверьте состояние Telegram-бота")
    except Exception as exc:
        report("recovery_failed", target)
        raise UpdateFailure(f"Файлы возвращены, но повторная проверка не прошла. "
                            f"Проверьте сервер вручную. Архив {target}. Ошибка — {exc}", 3) from exc
    report("rolled_back", target)
    raise UpdateFailure(f"Обновление отменено. Предыдущая версия восстановлена и проверена. "
                        f"Архив — {target}", 2) from cause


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
    run("bash", BIN / "awg-backup.sh", "backup", target, "--include-legacy-bot", "--for-update")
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
        entries = rollback.load(stage, DEST)
        before = rollback.status(services, active, bot_active)
        try:
            report("updating", target)
            print(f"2/3 Обновляю {branch} до {revision[:12]} без диалога", flush=True)
            run("bash", repo / "install.sh", "--update", env=dict(os.environ, AWG_VERIFY_UPDATE="1"))
            report("checking", target)
            print("3/3 Проверяю установленную версию, настройки и туннели", flush=True)
            check((DEST / (PREFIX + "branch")).read_text().strip() == branch and
                  (DEST / (PREFIX + "rev")).read_text().strip() == short
                  and revision == git("rev-parse", "HEAD"), "Не совпадает установленная версия")
            verify_saved(stage, bot_active)
            run("bash", DEST / "awg-doctor.sh", "--deep", "--strict")
            verify_saved(stage, bot_active)
            check_live(services)
        except (Exception, KeyboardInterrupt) as exc:
            recover(stage, target, entries, before, services, exc)
    report("ok", target)
    print(f"Обновление и проверка прошли успешно. Резервная копия — {target}")


def main(repo):
    check(os.geteuid() == 0, "Запустите от root")
    # Public lock excludes client edits, expiry and other updates throughout
    # the transaction. Nested backup, bot refresh and doctor share a private one.
    public = Path(os.environ.get("AWG_LOCK", LOCK))
    with public.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        base = Path(os.environ.get("AWG_BACKUP_DIR", "/root"))
        for tree in (ETC, DEST):
            check(not base.resolve().is_relative_to(tree.resolve()), "Выберите каталог копий вне файлов AWG")
        folder = Path(tempfile.mkdtemp(prefix="az-awg2-before-update-", dir=base.resolve()))
        print(f"Каталог резервной копии — {folder}", flush=True)
        previous = os.environ.get("AWG_LOCK")
        os.environ["AWG_LOCK"] = str(folder / "operations.lock")
        try:
            update(repo, folder)
        finally:
            if previous is None:
                os.environ.pop("AWG_LOCK", None)
            else:
                os.environ["AWG_LOCK"] = previous
            (folder / "operations.lock").unlink(missing_ok=True)


if __name__ == "__main__":
    try:
        main(Path(sys.argv[1]))
    except UpdateFailure as exc:
        print(exc, file=sys.stderr)
        sys.exit(exc.code)
    except BlockingIOError:
        sys.exit("Другая операция AWG уже выполняется. Повторите позже")
    except (RuntimeError, OSError, ValueError, tarfile.TarError, subprocess.CalledProcessError) as exc:
        sys.exit(f"safe-update: {exc}")
