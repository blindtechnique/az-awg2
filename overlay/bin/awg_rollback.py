# SPDX-License-Identifier: GPL-3.0-or-later
"""Local rollback for an update and its journal. Never apply paths from an imported backup."""
import filecmp
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile

import awg_archive as archive

BIN = Path(__file__).resolve().parent
LOCAL = Path("/usr/local/bin")
SYSTEM = Path("/etc/systemd/system")
AZ = archive.STATE == "awgstate"
TIMERS = ("awg-stats.timer", "awg-expire.timer")


def targets(dest):
    # Include destinations that do not exist yet, so a failed first upgrade
    # also removes newly deployed files. Leave unrelated /opt contents alone.
    names = {"bot/awg_bot.py", "bot.env", "install-state.env", "expiry.tsv"}
    names.update((".layer-branch", ".layer-rev") if AZ else (".branch", ".rev", ".url", "install.sh"))
    for directory in (BIN, BIN.parent / "obfuscation"):
        names.update(p.name for p in directory.iterdir() if p.suffix in (".py", ".sh"))
    commands = {"awg-client", "awg-backup", "awg-doctor", "awg-obfuscation", "amneziawg-go"}
    commands.update({"az-awg2-update"} if AZ else {"awg3-update", "awg3", "awg-port", "awg-upstream-check"})
    units = {"awg-bot.service", "awg3@.service", "awg-stats.service", "awg-expire.service", *TIMERS}
    paths = {dest / name for name in names} | {LOCAL / name for name in commands}
    if AZ:
        units.update(("awg-reintegrate.service", "awg-quick@.service.d/override.conf",
                      "antizapret.service.d/awg-reintegrate.conf"))
        paths.add(archive.AZ / "custom-up.sh")
    # The early DKMS build override and its executable are one rollback unit.
    paths.update({LOCAL.parent / "lib/awg-dkms/build.py", SYSTEM.parent.parent / "dkms/amneziawg.conf"})
    return sorted(paths | {SYSTEM / name for name in units})


def capture(state, dest):
    root = state / "rollback"
    root.mkdir(mode=0o700)
    entries = []
    for i, path in enumerate(targets(dest)):
        item = {"path": str(path)}
        if path.is_symlink():
            item["link"] = os.readlink(path)
        elif path.exists():
            if not path.is_file():
                raise ValueError(f"Ожидался файл {path}")
            st = path.stat()
            item.update(mode=stat.S_IMODE(st.st_mode), uid=st.st_uid, gid=st.st_gid)
            shutil.copyfile(path, root / str(i))
        entries.append(item)
    (root / "files.json").write_text(json.dumps(entries))


def load(stage, dest):
    root = stage / archive.STATE / "rollback"
    entries = json.loads((root / "files.json").read_text())
    paths = targets(dest)
    if [str(p) for p in paths] != [e["path"] for e in entries]:
        raise ValueError("Не совпадает список файлов для отката")
    return [(p, e, root / str(i)) for i, (p, e) in enumerate(zip(paths, entries))]


def matches(path, item, src):
    if "link" in item:
        return path.is_symlink() and os.readlink(path) == item["link"]
    if "mode" not in item:
        return not path.exists() and not path.is_symlink()
    if path.is_symlink() or not path.is_file():
        return False
    st = path.stat()
    return (stat.S_IMODE(st.st_mode) == item["mode"] and st.st_uid == item["uid"]
            and st.st_gid == item["gid"] and filecmp.cmp(path, src, shallow=False))


def put(path, item, src):
    if matches(path, item, src):
        return
    if "mode" not in item and "link" not in item:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
        new = Path(tmp) / "new"
        if "link" in item:
            new.symlink_to(item["link"])
        else:
            shutil.copyfile(src, new)
            if os.geteuid() == 0:
                os.chown(new, item["uid"], item["gid"])
            new.chmod(item["mode"])
        os.replace(new, path)


def enabled(unit):
    return subprocess.run(["systemctl", "is-enabled", "--quiet", unit],
                          stderr=subprocess.DEVNULL).returncode == 0


def status(services, active, bot_active):
    switches = (*TIMERS, "awg-reintegrate.service") if AZ else TIMERS
    return ({name: enabled(name) for name in switches},
            {name: active(name) for name in TIMERS},
            {unit: active(unit) for unit, _, _, _ in services.values()}, bot_active)


def restore(stage, etc, dest, entries, before, active, run):
    """Attempt independent repairs even if one service cannot be restarted."""
    switches, timers, tunnels, bot = before
    errors = []

    def attempt(fn, *args):
        try:
            fn(*args)
        except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
            errors.append(str(exc))

    def ctl(action, unit):
        attempt(run, "systemctl", action, unit)

    if bot is not None and active("awg-bot"):
        ctl("stop", "awg-bot")
    for unit in timers:
        if active(unit):
            ctl("stop", unit)
    # Remove newly enabled links while the new unit files still exist.
    for unit, wanted in switches.items():
        if not wanted and enabled(unit):
            ctl("disable", unit)

    for path, item, src in entries:
        attempt(put, path, item, src)
    config = stage / "amneziawg"
    for src in config.iterdir():
        attempt(archive.replace, src, etc / src.name)
    # Keep client directories private even with the invoking shell's default umask.
    mask = os.umask(0o077)
    try:
        attempt(archive.replace, stage / archive.CLIENTS, dest / "clients")
    finally:
        os.umask(mask)
    # SQLite backup is a consistent standalone database, without sidecars.
    state = stage / archive.STATE
    for suffix in ("-wal", "-shm", "-journal", ""):
        src = state / ("stats.db" + suffix)
        attempt(archive.replace, src if src.exists() else None, dest / src.name)

    attempt(run, "systemctl", "daemon-reload")
    for unit, wanted in switches.items():
        if wanted and not enabled(unit):
            ctl("enable", unit)
    for unit, running in tunnels.items():
        if running:
            ctl("restart", unit)
        elif active(unit):
            ctl("stop", unit)
    for unit, running in timers.items():
        if running:
            ctl("start", unit)
    if bot:
        ctl("start", "awg-bot")
    for unit, running in {**timers, **tunnels}.items():
        if active(unit) != running:
            errors.append(f"Не восстановлено состояние {unit}")
    if bot is not None and active("awg-bot") != bot:
        errors.append("Не восстановлено состояние awg-bot")
    for unit, wanted in switches.items():
        if enabled(unit) != wanted:
            errors.append(f"Не восстановлен автозапуск {unit}")
    if errors:
        raise RuntimeError("\n".join(errors))
