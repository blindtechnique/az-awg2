"""Per-layer client endpoints. An empty override follows the live AntiZapret host."""
import ipaddress
from pathlib import Path
import re
import subprocess
import sys
import tempfile

import bot_upgrade

BIN = Path(__file__).resolve().parent
SETUP = Path("/root/antizapret/setup")


def validate(value):
    value = value.strip()
    if value.lower() == "auto":
        return ""
    if re.fullmatch(r"[0-9.]+", value):
        try:
            return str(ipaddress.IPv4Address(value))
        except ValueError:
            raise ValueError("Некорректный IPv4") from None
    name = value[:-1] if value.endswith(".") else value
    if len(name) > 253 or not all(re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?", label)
                                  for label in name.split(".")):
        raise ValueError("Введите домен или IPv4 без схемы, порта, пути и пробелов")
    return value


def ask(version, current, shared):
    print(f"\nAWG {version}. Адрес подключения для новых конфигов (оба режима).")
    print("  Enter   оставить текущий выбор — " + (current or "из AntiZapret"))
    print("  1       всегда брать адрес из AntiZapret")
    print("  2       указать свой домен или IPv4")
    if shared:
        print("  3       использовать тот же адрес, что у 2.0 — " + shared)
    while True:
        value = input("Выбор или домен [Enter] ").strip()
        if not value:
            return current
        if value == "1":
            return ""
        if value == "2":
            value = input("Новый домен или IPv4 без порта ").strip()
        elif shared and value == "3":
            return shared
        try:
            return validate(value)
        except ValueError as exc:
            print(exc)


def choose(args, state, slot31, dest, interactive):
    """Return changed services.env fields and explicitly requested file updates."""
    layers = []
    if state.get("LAYER2", "1") == "1":
        layers.append(("2.0", "2", ""))
    if slot31:
        layers.append(("3.1", slot31, slot31))
    if not layers:
        print("Нет активных профилей 2.0 или 3.1 для выбора адреса.")
    enabled = {version for version, _, _ in layers}
    for version, flag in (("2.0", "endpoint2"), ("3.1", "endpoint31")):
        if version not in enabled and getattr(args, flag, None) is not None:
            raise ValueError(f"Профиль {version} не установлен")
    if SETUP.is_file():
        # Display only a literal hint. Issuance reads the live setup through client-awg.sh.
        hints = re.findall(r"(?m)^WIREGUARD_HOST=(.*)$", SETUP.read_text(errors="replace"))
        hint = hints[-1].strip().strip("\x27\x22") if hints else ""
        if hint and re.fullmatch(r"[a-zA-Z0-9._:-]+", hint):
            print("Адрес AntiZapret (WIREGUARD_HOST) — " + hint)
    fields, rewrites = {}, []
    shared = ""
    for version, slot, suffix in layers:
        key = "AWG_ENDPOINT" + slot
        current = state.get(key, "")
        supplied = getattr(args, "endpoint2" if version == "2.0" else "endpoint31", None)
        if supplied is not None:
            value = validate(supplied)
        elif interactive:
            value = ask(version, current, shared)
        else:
            value = current
        if version == "2.0":
            shared = value
        if value != current:
            fields[key] = value
        print(f"AWG {version} — " + (value or "адрес из AntiZapret при каждой выдаче"))
        clients = []
        for service in ("antizapret" + suffix, "vpn" + suffix):
            clients.extend(client_files(dest, service))
        if not clients:
            continue
        if interactive:
            print(f"На VPS есть конфиги AWG {version} ({len(clients)}). Enter сохранит старые адреса и при повторной отправке через Telegram.")
            print("При замене обновятся .conf, ссылки и QR. На устройствах понадобится сменить адрес или импортировать конфиг.")
            if bot_upgrade.yes("Заменить адрес и в этих файлах на VPS?"):
                rewrites.append((clients, value))
        elif args.plan:
            print(f"Существующие конфиги ({len(clients)}) сохранятся без отдельного подтверждения.")
    return fields, rewrites


def client_files(dest, service):
    folder = dest / "clients" / service
    if folder.is_symlink():
        raise ValueError(f"Проверьте ссылку {folder}")
    return sorted(folder.glob(service + "-*-am.conf"))


def change_endpoint(data, host=None, port=None):
    """Preserve untouched fields, comments and line endings."""
    section = b""
    count = 0
    lines = data.splitlines(keepends=True)
    for i, line in enumerate(lines):
        if line.lstrip().startswith(b"["):
            section = line.strip().lower()
        if section != b"[peer]" or not re.match(rb"(?i)^\s*Endpoint\s*=", line):
            continue
        match = re.fullmatch(rb"(?i)(\s*Endpoint\s*=\s*)(\[[^\]]+\]|[^:\s]+):(\d+)([ \t]*(?:#[^\r\n]*)?(?:\r?\n)?)", line)
        if not match:
            raise ValueError("Неверный Endpoint в клиентском конфиге")
        address = host.encode("ascii") if host else match[2]
        number = str(port).encode("ascii") if port else match[3]
        lines[i] = match[1] + address + b":" + number + match[4]
        count += 1
    if count != 1:
        raise ValueError("Ожидался один Endpoint в секции Peer")
    return b"".join(lines)


def apply(rewrites, dest, stack, replace):
    for clients, host in rewrites:
        if not host:
            result = subprocess.run(["bash", BIN / "client-awg.sh", "endpoint-default"],
                                    text=True, stdout=subprocess.PIPE, check=True)
            host = validate(result.stdout.strip())
            if not host:
                raise ValueError("Не удалось определить адрес AntiZapret")
        changed = rewrite_clients(clients, dest, stack, replace, lambda data: change_endpoint(data, host=host))
        print(f"Подготовлено конфигов на VPS для {host} — {changed}. На устройствах адрес сам не изменится.")


def rewrite_clients(clients, dest, stack, replace, transform):
    python = dest / "venv/bin/python"
    changed = 0
    for conf in clients:
        if conf.is_symlink():
            raise ValueError(f"Проверьте ссылку {conf}")
        original = conf.read_bytes()
        try:
            updated = transform(original)
        except ValueError as exc:
            raise ValueError(f"{conf}: {exc}") from exc
        if updated == original:
            continue
        name = conf.name[:-len("-am.conf")]
        with tempfile.TemporaryDirectory() as tmp:
            staged = Path(tmp) / conf.name
            staged.write_bytes(updated)
            command = [BIN / "awg-export.py", staged, "--name", name, "--outdir", tmp, "--all"]
            for interpreter in ([python, sys.executable] if python.is_file() else [sys.executable]):
                proc = subprocess.run([interpreter, *command], stdout=subprocess.DEVNULL)
                if proc.returncode != 3:
                    proc.check_returncode()
                    break
            for ext in (".vpn", ".png", "-vpn.png"):
                source = Path(tmp) / (name + ext)
                target = conf.with_name(name + ext)
                if source.is_file():
                    replace(stack, target, source.read_bytes())
                elif ext == ".vpn" or target.exists():
                    raise ValueError(f"Не удалось обновить {target}. Проверьте экспорт и поддержку QR.")
            replace(stack, conf, updated)
        changed += 1
    return changed
