"""Update the installed bot in place. Never start a disabled/stopped bot."""
from pathlib import Path
import re

REPO = Path(__file__).resolve().parents[2]
OFFICIAL = "https://raw.githubusercontent.com/blindtechnique/az-awg2/"


def yes(question, default=False):
    while True:
        answer = input(question + (" [Д/н] " if default else " [д/Н] ")).strip().lower()
        if not answer:
            return default
        if answer in ("y", "yes", "д", "да"):
            return True
        if answer in ("n", "no", "н", "нет"):
            return False


def ids(raw, existing=False):
    parts = [item.strip() for item in raw.split(",")]
    if not all(re.fullmatch(r"-?[1-9][0-9]{0,18}" if existing else r"[1-9][0-9]{0,18}", item) for item in parts):
        raise ValueError("Нужны числовые Telegram ID через запятую")
    return list(dict.fromkeys(parts))


def ask_ids(prompt):
    while True:
        try:
            return ids(input(prompt))
        except ValueError as exc:
            print(exc)


def choose_admins(current):
    existing = ids(current, existing=True)
    print("Установленный Telegram-бот сохранится. Текущие администраторы — " + ", ".join(existing))
    keep = yes("Оставить всех этих администраторов?", True)
    chosen = existing.copy() if keep else ask_ids("Новый полный список ID (через запятую) ")
    if yes("Добавить ещё администратора?"):
        chosen.extend(ask_ids("Telegram ID (можно несколько через запятую) "))
    chosen = list(dict.fromkeys(chosen))
    if chosen == existing:
        return current
    print("Итоговый список администраторов — " + ", ".join(chosen))
    if not set(existing).issubset(chosen) and not yes("Убрать отсутствующих в списке администраторов?"):
        print("Сохранён прежний список.")
        return current
    return ",".join(chosen)


def field(text, key):
    values = re.findall(r"(?m)^[ \t]*" + key + r"[ \t]*=[ \t]*(.*)$", text)
    if len(values) > 1:
        raise ValueError("Повторяется параметр " + key)
    return values[0].strip().strip("'\"") if values else ""


def assign(text, key, value):
    line = key + "=" + value
    pattern = r"(?m)^[ \t]*" + key + r"[ \t]*=.*$"
    if re.search(pattern, text):
        return re.sub(pattern, lambda _: line, text)
    return text.rstrip("\n") + "\n" + line + "\n"


def prepare(dest, units, interactive, branch):
    """Return proposed edits. Runtime configuration wins over stale installer answers."""
    unit = units / "awg-bot.service"
    if not unit.is_file():
        return []
    script = dest / "bot/awg_bot.py"
    if not script.is_file():
        raise ValueError("Есть служба awg-bot, но отсутствует " + str(script))
    edits = [(script, (REPO / "bot/awg_bot.py").read_bytes(), 0o755)]
    env = dest / "bot.env"
    state = dest / "install-state.env"
    service = unit.read_text()
    config = env.read_text() if env.exists() else ""
    inline = field(service, "Environment=AWG_BOT_TOKEN")
    if inline:
        if "EnvironmentFile=" in service or env.exists():
            raise ValueError("Смешанная настройка бота. Проверьте EnvironmentFile и bot.env")
        # Preserve all other unit settings, including custom paths.
        config = assign("", "AWG_BOT_TOKEN", inline)
        config = assign(config, "AWG_BOT_ADMINS", field(service, "Environment=AWG_BOT_ADMINS"))
        service = re.sub(r"(?m)^Environment=AWG_BOT_TOKEN=.*$", lambda _: "EnvironmentFile=" + str(env), service)
        service = re.sub(r"(?m)^Environment=AWG_BOT_ADMINS=.*\n?", "", service)
        edits.append((unit, service.encode(), unit.stat().st_mode & 0o777))
    elif not re.search(r"(?m)^EnvironmentFile=-?" + re.escape(str(env)) + r"$", service):
        raise ValueError("Нестандартный EnvironmentFile бота. Проверьте " + str(unit))
    current = field(config, "AWG_BOT_ADMINS")
    if not current or not field(config, "AWG_BOT_TOKEN"):
        raise ValueError("Не найдены действующие настройки Telegram-бота")
    admins = choose_admins(current) if interactive else current
    if admins != current:
        config = assign(config, "AWG_BOT_ADMINS", admins)
    url = field(config, "AWG_INSTALL_SH_URL")
    if not url or url.startswith(OFFICIAL):
        config = assign(config, "AWG_INSTALL_SH_URL", OFFICIAL + branch + "/install.sh")
    if not env.exists() or env.read_text() != config or env.stat().st_mode & 0o077:
        edits.insert(1, (env, config.encode(), 0o600))
    if state.is_file():
        original = state.read_text()
        updated = re.sub(r"(?m)^AWG_BOT_TOKEN=.*\n?", "", original)
        if field(updated, "AWG_BOT_ADMINS"):
            updated = assign(updated, "AWG_BOT_ADMINS", "'" + admins + "'")
        if updated != original:
            edits.append((state, updated.encode(), 0o600))
    return edits


def apply(edits, stack, replace, run):
    if not edits:
        return
    active = run("systemctl", "is-active", "--quiet", "awg-bot", check=False).returncode == 0
    reload_unit = any(path.name == "awg-bot.service" for path, _, _ in edits)

    def restart():
        if reload_unit:
            run("systemctl", "daemon-reload")
        if active:
            run("systemctl", "restart", "awg-bot")
            run("systemctl", "is-active", "--quiet", "awg-bot")

    stack.callback(restart)
    for path, content, mode in edits:
        replace(stack, path, content, mode)
    restart()
