# SPDX-License-Identifier: GPL-3.0-or-later
"""Unattended update of an existing installation. Keep the verified archive on failure."""
import fcntl
import hashlib
import json
import time
import os
from pathlib import Path
import subprocess
import signal
import shutil
from contextlib import contextmanager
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


public_fd = None


def run(*args, **kwargs):
    # If the coordinator is killed, the watchdog must wait for its child too.
    keep = () if public_fd is None else (public_fd,)
    return subprocess.run(args, stdin=subprocess.DEVNULL, check=True, pass_fds=keep, **kwargs)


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


PROJECT_ID = "az-awg2" if rollback.AZ else "awg3"
JOURNAL = Path("/var/lib") / (PROJECT_ID + "-update")
WATCH = PROJECT_ID + "-recover"
interrupted = None


def checkpoint():
    global interrupted
    if interrupted:
        reason, interrupted = interrupted, None
        raise InterruptedError(f"Обновление прервано сигналом {reason}")


def request_stop(signum, _frame):
    # Let the current child finish before touching the same files.
    global interrupted
    interrupted = signum


def digest(path):
    result = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            result.update(block)
    return result.hexdigest()


def sync_dir(folder):
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def arm(target, before):
    # Freeze the *local* recovery code. Never execute scripts supplied by an imported archive.
    for directory in (BIN, BIN.parent / "obfuscation"):
        out = JOURNAL / directory.name
        out.mkdir(exist_ok=True)
        sources = {p.name: p for p in directory.iterdir() if p.suffix in (".py", ".sh")}
        for old in out.iterdir():
            if old.suffix in (".py", ".sh") and old.name not in sources:
                old.unlink()
        for name, src in sources.items():
            archive.atomic(out / name, src.read_bytes())
        sync_dir(out)
    service = f"""[Unit]
Description=Recover interrupted {PROJECT_ID} update
After=network-online.target
Wants=network-online.target
ConditionPathExists={JOURNAL}/pending.json
ConditionPathExists=!{JOURNAL}/manual

[Service]
Type=oneshot
UMask=0077
ExecStart=/usr/bin/python3 -EsB {JOURNAL}/bin/safe_update.py --automatic
"""
    timer = f"""[Unit]
Description=Check interrupted {PROJECT_ID} update

[Timer]
OnActiveSec=30s
OnUnitInactiveSec=30s
AccuracySec=5s

[Install]
WantedBy=timers.target
"""
    for suffix, content in ((".service", service), (".timer", timer)):
        path = rollback.SYSTEM / (WATCH + suffix)
        check(not path.is_symlink() and (not path.exists() or
              path.read_text().startswith(content.splitlines()[0] + "\n" + content.splitlines()[1] + "\n")),
              f"Уже существует чужой файл {path}")
        archive.atomic(path, content.encode())
        path.chmod(0o644)  # Public systemd definitions contain no credentials.
    run("systemctl", "daemon-reload")
    (JOURNAL / "manual").unlink(missing_ok=True)
    data = dict(archive=str(target), digest=digest(target), before=before,
                lock=os.readlink(f"/proc/self/fd/{public_fd}"),
                original=sorted(p.name for p in ETC.iterdir()),
                result=os.environ.get("AWG_UPDATE_RESULT"))
    with target.open("rb") as f:
        os.fsync(f.fileno())
    sync_dir(target.parent)
    run("systemctl", "enable", "--now", WATCH + ".timer")
    archive.atomic(JOURNAL / "pending.json", json.dumps(data).encode())
    sync_dir(JOURNAL)


def finish():
    (JOURNAL / "pending.json").unlink()
    (JOURNAL / "manual").unlink(missing_ok=True)
    sync_dir(JOURNAL)
    try:
        run("systemctl", "disable", "--now", WATCH + ".timer")
    except (OSError, subprocess.CalledProcessError):
        print(f"Отключите {WATCH}.timer вручную. Завершённая операция не повторится.", file=sys.stderr)


def unexpected():
    known = json.loads((JOURNAL / "pending.json").read_text())["original"]
    extra = sorted(p.name for p in ETC.iterdir() if p.name not in known
                   and (p.suffix in (".conf", ".env", ".v3", ".meta") or p.name == "server_host"))
    check(not extra, f"Новые файлы оставлены для ручной проверки в {ETC}: {extra}")


def expire(stage, services, entries, live):
    """Use the same revocation rules as restore, including exported links and QR."""
    ledger = stage / archive.STATE / "expiry.tsv"
    if not ledger.exists() or not any(int(row.split("\t")[2]) <= time.time()
                                      for row in ledger.read_text().splitlines() if row):
        return
    config = stage / "amneziawg"
    original = {iface: digest(config / (iface + ".conf")) for iface in services}
    archive.clients(stage, services)
    for path, item, src in entries:
        if path == DEST / "expiry.tsv":
            archive.atomic(src, ledger.read_bytes())
    if live:
        for iface, (unit, _, _, _) in services.items():
            name = iface + ".conf"
            if digest(config / name) != original[iface]:
                archive.replace(config / name, ETC / name)
                if active(unit):
                    run("systemctl", "restart", unit)
        archive.replace(stage / archive.CLIENTS, DEST / "clients")
        archive.replace(ledger, DEST / ledger.name)


@contextmanager
def workspace():
    # Private, fixed location allows cleanup after SIGKILL, even for encrypted archives.
    JOURNAL.mkdir(mode=0o700, parents=True, exist_ok=True)
    check(not JOURNAL.is_symlink() and JOURNAL.stat().st_uid == os.getuid()
          and not JOURNAL.stat().st_mode & 0o077, f"Проверьте права {JOURNAL}")
    scratch = JOURNAL / "unpacked"
    if scratch.exists():
        shutil.rmtree(scratch)
    scratch.mkdir(mode=0o700)
    try:
        yield scratch / "stage"
    finally:
        shutil.rmtree(scratch)


def resume(automatic):
    pending = JOURNAL / "pending.json"
    if not pending.exists():
        print("Нет прерванного обновления")
        return
    if automatic and (JOURNAL / "manual").exists():
        return
    data = json.loads(pending.read_text())
    check(os.path.samefile(public_fd, data["lock"]), "Изменилась блокировка операции")
    target = Path(data["archive"])
    if data.get("result"):
        os.environ["AWG_UPDATE_RESULT"] = data["result"]
    try:
        # A killed process may have left decrypted temporary data.
        scratch = JOURNAL / "unpacked"
        if scratch.exists():
            shutil.rmtree(scratch)
        check(digest(target) == data["digest"], "Архив изменён")
        if target.suffix == ".enc" and not os.environ.get("BACKUP_PASS"):
            check(not automatic and sys.stdin.isatty(), "Для восстановления нужен пароль архива")
            import getpass
            os.environ["BACKUP_PASS"] = getpass.getpass("Пароль архива: ")
        with workspace() as stage:
            try:
                archive.unpack(target, stage, DEST / ".backup-signing-key")
            except SystemExit as exc:
                raise ValueError("Не удалось открыть архив. Проверьте пароль") from exc
            os.environ.pop("BACKUP_PASS", None)
            config = stage / "amneziawg"
            services = archive.validate(config, archive.env(config / "services.env"))
            entries = rollback.load(stage, DEST)
            os.environ["AWG_LOCK"] = str(target.parent / "operations.lock")
            os.environ["AWG_RECOVERY_OWNER"] = PROJECT_ID
            recover(stage, target, entries, data["before"], services, RuntimeError("Прерванное обновление"))
    except UpdateFailure:
        raise
    except Exception as exc:
        report("recovery_failed", target)
        raise UpdateFailure(f"Проверьте архив {target}. {exc}", 3) from exc


def recover(stage, target, entries, before, services, cause):
    print(f"Ошибка обновления или проверки — {cause}", file=sys.stderr, flush=True)
    report("recovering", target)
    print(f"Возвращаю предыдущую версию из {target}", flush=True)
    try:
        expire(stage, services, entries, live=False)
        rollback.restore(stage, ETC, DEST, entries, before, active, run)
    except Exception as exc:
        report("recovery_failed", target)
        raise UpdateFailure(f"Откат не завершён. Проверьте службы и архив {target}. Ошибка — {exc}", 3) from exc
    print("Файлы возвращены. Повторно проверяю службы и туннели.", flush=True)
    try:
        # Older installed doctors may return 0 on errors or lack --strict.
        run("bash", BIN / "awg-doctor.sh", "--deep", "--strict", env=dict(os.environ, AWG_DOCTOR_AWG_ONLY="1"))
        verify_profiles(stage)
        expire(stage, services, entries, live=True)
        check_live(services)
        verify_profiles(stage)
        unexpected()
        for path, item, src in entries:
            check(rollback.matches(path, item, src), f"Не восстановлен файл {path}")
        if before[3] is not None:
            check(active("awg-bot") == before[3], "Проверьте состояние Telegram-бота")
    except Exception as exc:
        report("recovery_failed", target)
        raise UpdateFailure(f"Файлы возвращены, но повторная проверка не прошла. "
                            f"Проверьте сервер вручную. Архив {target}. Ошибка — {exc}", 3) from exc
    finish()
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
    with workspace() as stage:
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
        arm(target, before)
        try:
            checkpoint()
            expire(stage, services, entries, live=True)
            report("updating", target)
            print(f"2/3 Обновляю {branch} до {revision[:12]} без диалога", flush=True)
            run("bash", repo / "install.sh", "--update", env=dict(os.environ, AWG_VERIFY_UPDATE="1"))
            checkpoint()
            report("checking", target)
            print("3/3 Проверяю установленную версию, настройки и туннели", flush=True)
            check((DEST / (PREFIX + "branch")).read_text().strip() == branch and
                  (DEST / (PREFIX + "rev")).read_text().strip() == short
                  and revision == git("rev-parse", "HEAD"), "Не совпадает установленная версия")
            verify_saved(stage, bot_active)
            run("bash", DEST / "awg-doctor.sh", "--deep", "--strict", env=dict(os.environ, AWG_DOCTOR_AWG_ONLY="1"))
            verify_saved(stage, bot_active)
            expire(stage, services, entries, live=True)
            verify_saved(stage, bot_active)
            check_live(services)
            unexpected()
            # Repair derived files only after comparing the original bytes.
            # The rollback snapshot retains the previous layout and contents.
            archive.exports(DEST / "clients", DEST, "--migrate-tree")
            checkpoint()
        except (Exception, KeyboardInterrupt) as exc:
            recover(stage, target, entries, before, services, exc)
    finish()
    report("ok", target)
    print(f"Обновление и проверка прошли успешно. Резервная копия — {target}")


@contextmanager
def exclusive(public):
    global public_fd
    with public.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        public_fd = lock.fileno()
        original = {k: os.environ.get(k) for k in ("AWG_LOCK", "AWG_RECOVERY_OWNER")}
        try:
            yield
        except UpdateFailure as exc:
            if exc.code == 3:
                archive.atomic(JOURNAL / "manual", b"1")
            raise
        finally:
            public_fd = None
            for key, value in original.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value


def main(repo):
    check(os.geteuid() == 0, "Запустите от root")
    # Public lock excludes client edits, expiry and other updates throughout
    # the transaction. Nested backup, bot refresh and doctor share a private one.
    public = Path(os.environ.get("AWG_LOCK", LOCK))
    pending = JOURNAL / "pending.json"
    if str(repo) in ("--recover", "--automatic") and pending.exists():
        try:
            public = Path(json.loads(pending.read_text())["lock"])
        except FileNotFoundError:
            return  # The active update just completed.
    with exclusive(public):
        if str(repo) in ("--recover", "--automatic"):
            return resume(str(repo) == "--automatic")
        check(not (JOURNAL / "pending.json").exists(),
              f"Сначала завершите откат: python3 -EsB {JOURNAL}/bin/safe_update.py --recover")
        base = Path(os.environ.get("AWG_BACKUP_DIR", "/root"))
        for tree in (ETC, DEST):
            check(not base.resolve().is_relative_to(tree.resolve()), "Выберите каталог копий вне файлов AWG")
        folder = Path(tempfile.mkdtemp(prefix="az-awg2-before-update-", dir=base.resolve()))
        print(f"Каталог резервной копии — {folder}", flush=True)
        os.environ["AWG_RECOVERY_OWNER"] = PROJECT_ID
        os.environ["AWG_LOCK"] = str(folder / "operations.lock")
        try:
            update(repo, folder)
        finally:
            (folder / "operations.lock").unlink(missing_ok=True)


if __name__ == "__main__":
    for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(sig, request_stop)
    try:
        main(Path(sys.argv[1]))
    except UpdateFailure as exc:
        if exc.code == 3:
            print(f"После проверки повторите: python3 -EsB {JOURNAL}/bin/safe_update.py --recover", file=sys.stderr)
        print(exc, file=sys.stderr)
        sys.exit(0 if exc.code == 2 and sys.argv[1] == "--automatic" else exc.code)
    except BlockingIOError:
        if sys.argv[1] == "--automatic":
            sys.exit(0)
        sys.exit("Другая операция AWG уже выполняется. Повторите позже")
    except (RuntimeError, OSError, ValueError, tarfile.TarError, subprocess.CalledProcessError) as exc:
        sys.exit(f"safe-update: {exc}")
