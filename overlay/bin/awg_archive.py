"""Backup and restore under the same exclusive lock as awg-client.

Only import trusted local backups. They can contain privileged service hooks.
Telegram imports additionally require a signature from this installation.
"""
import argparse
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time

from awg_state import atomic, protect, remove_exports, remove_peer, set_expiry

PROJECT = "AntiZapret-AWG"
STATE = "awgstate"
CLIENTS = "awgstate/clients"
AZ = Path("/root/antizapret")
KNOT = Path("/etc/knot-resolver")
PKI = Path("/etc/openvpn/easyrsa3")
MAGIC = b"AWG-ENC-1\n"
LIMIT = 2 * 1024**3
ROOTS = {"amneziawg", STATE, "openvpn", "config", "knot", "client", "custom"}


def require(ok, message):
    if not ok:
        raise ValueError(message)


def log(message):
    print(message, file=sys.stderr)


def run(*args, **kwargs):
    return subprocess.run(args, check=True, **kwargs)


def env(path):
    """Parse assignments only. Never source an archive to inspect it."""
    result = {}
    if not path.exists():
        return result
    for line in path.read_text().splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        key, sep, raw = line.strip().partition("=")
        require(sep and re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", key)
                and key not in ("PATH", "IFS", "ENV", "BASH_ENV", "SHELLOPTS", "CDPATH",
                                "PS4", "PROMPT_COMMAND", "HOME", "TMPDIR", "GLOBIGNORE")
                and not key.startswith(("LD_", "PYTHON", "BASH_", "GIT_", "PERL")),
                f"Недопустимое поле в {path.name}")
        # Historical writers use plain scalars, shell single quotes or double quotes.
        require(re.fullmatch(r"""(?:'[^']*'|"[^"$`\\]*"|\\.|[a-zA-Z0-9_.,@:/+=%-])*(?:\s+#.*)?""", raw),
                f"Небезопасная запись {key} в {path.name}")
        parts = shlex.split(raw, comments=True)
        require(len(parts) <= 1, f"Ошибка поля {key}")
        result[key] = parts[0] if parts else ""
    return result


def update(path, fields):
    old = path.read_text().splitlines() if path.exists() else []
    lines = [x for x in old if x.partition("=")[0] not in fields]
    lines += [f"{k}={shlex.quote(v)}" for k, v in fields.items()]
    atomic(path, ("\n".join(lines) + "\n").encode())


def layers(folder, plan):
    result = {}
    if plan.get("LAYER2", "1" if plan else "0") == "1":
        result["2"] = "2"
    if plan.get("LAYER3") == "1":
        flags = env(folder / "obfuscation3.env")
        result["3"] = "31" if flags.get("AWG_RandomTrailers") == "on" else "3"
    if plan.get("LAYER31") == "1":
        result["31"] = "31"
    return result


def cipher(src, dst, decrypt):
    run("openssl", "enc", "-d" if decrypt else "-e", "-aes-256-cbc", "-pbkdf2",
        "-iter", "200000", "-salt", "-in", src, "-out", dst, "-pass", "env:BACKUP_PASS",
        stderr=subprocess.DEVNULL)
    require(dst.stat().st_size > 0, "Пустой результат OpenSSL")


def mac(salt):
    password = os.environ.get("BACKUP_PASS", "").encode()
    require(password and b"\n" not in password, "Нужен непустой пароль без переноса строки")
    key = hashlib.pbkdf2_hmac("sha256", password, MAGIC + salt, 300000)
    return hmac.new(key, MAGIC + salt, hashlib.sha256)


def stream(src, dst, digest, size):
    while size:
        block = src.read(min(size, 1024 * 1024))
        require(block, "Обрыв архива")
        dst.write(block)
        digest.update(block)
        size -= len(block)


def publish(stage, output, encrypt):
    """Publish only a complete file, on the destination filesystem."""
    target = Path(str(output) + ".enc") if encrypt else output
    require(encrypt or target.suffix != ".enc", "Для .enc укажите --encrypt")
    if encrypt:
        require(not output.exists(), "По этому пути уже есть открытый архив. Выберите другое имя.")
    with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
        packed = Path(tmp) / "packed"
        run("tar", "-czf", packed, "-C", stage, ".")
        run("tar", "-tzf", packed, stdout=subprocess.DEVNULL)
        ready = packed
        if encrypt:
            salt = os.urandom(32)
            digest = mac(salt)
            body = Path(tmp) / "body"
            cipher(packed, body, False)
            ready = Path(tmp) / "sealed"
            with body.open("rb") as src, ready.open("wb") as dst:
                dst.write(MAGIC + salt)
                stream(src, dst, digest, body.stat().st_size)
                dst.write(digest.digest())
        ready.chmod(0o600)
        with ready.open("rb") as f:
            os.fsync(f.fileno())
        os.replace(ready, target)
    return target


def decrypt(file, tmp):
    with file.open("rb") as src:
        prefix = src.read(len(MAGIC))
        if prefix == MAGIC:
            digest = mac(src.read(32))
            body = tmp / "ciphertext"
            size = file.stat().st_size - src.tell() - 32
            require(size > 0, "Архив обрезан")
            with body.open("wb") as dst:
                stream(src, dst, digest, size)
            require(hmac.compare_digest(digest.digest(), src.read()), "Ошибка подписи или пароля")
        else:
            require(prefix.startswith(b"Salted__"), "Неизвестный формат .enc")
            log("Старый OpenSSL-архив без подписи. Используйте только свою доверенную копию.")
            body = file
    plain = tmp / "plain"
    cipher(body, plain, True)
    return plain


def index(folder):
    result = {}
    for path in sorted(folder.rglob("*")):
        rel = path.relative_to(folder).as_posix()
        if rel in ("INDEX.json", "SIGNATURE"):
            continue
        if path.is_dir():
            result[rel] = "directory"
            continue
        digest = hashlib.sha256()
        with path.open("rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                digest.update(chunk)
        result[rel] = [digest.hexdigest(), bool(path.stat().st_mode & 0o111)]
    return json.dumps(dict(version=1, project=PROJECT, files=result), sort_keys=True).encode()


def signature(key, data):
    secret = key.read_bytes()
    require(len(secret) == 32, "Повреждён ключ подписи резервных копий")
    return hmac.digest(secret, data, "sha256").hex()


def seal(folder, key):
    if not key.exists():
        atomic(key, os.urandom(32))
    data = index(folder)
    (folder / "INDEX.json").write_bytes(data)
    (folder / "SIGNATURE").write_text(signature(key, data))


def unpack(file, folder, trusted_key=None):
    folder.mkdir(mode=0o700)
    seen = set()
    total = 0
    with tempfile.TemporaryDirectory() as work:
        if file.suffix == ".enc":
            try:
                file = decrypt(file, Path(work))
            except (OSError, ValueError, subprocess.CalledProcessError) as exc:
                log(f"Пароль или зашифрованный архив не прошёл проверку ({type(exc).__name__})")
                raise SystemExit(2) from exc
        with tarfile.open(file, "r|gz") as tar:
            for entry in tar:
                rel = Path(entry.name)
                if rel == Path(".") and entry.isdir():
                    continue
                total += entry.size
                require(not rel.is_absolute() and ".." not in rel.parts and rel not in seen
                        and (entry.isdir() or entry.isreg()) and 0 <= entry.size <= LIMIT
                        and total <= LIMIT and len(seen) < 100000 and len(rel.parts) <= 32
                        and not re.search(r"[\x00-\x1f\x7f]", entry.name)
                        and (rel.parts[0] in ROOTS or str(rel) in ("MANIFEST", "INDEX.json", "SIGNATURE")),
                        "Недопустимый путь, тип или размер в архиве")
                seen.add(rel)
                path = folder / rel
                if entry.isdir():
                    path.mkdir(parents=True, exist_ok=True)
                else:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    with tar.extractfile(entry) as src, path.open("xb") as dst:
                        shutil.copyfileobj(src, dst)
                    if entry.mode & 0o111:
                        path.chmod(0o700)
    manifest = (folder / "MANIFEST").read_text()
    require(manifest.startswith(PROJECT + " backup "), "Архив другого проекта")
    if trusted_key or (folder / "INDEX.json").exists() or "format=1" in manifest:
        data = index(folder)
        require((folder / "INDEX.json").read_bytes() == data, "Нарушена целостность архива")
        if trusted_key:
            require(trusted_key.is_file() and (folder / "SIGNATURE").is_file() and
                    hmac.compare_digest(signature(trusted_key, data), (folder / "SIGNATURE").read_text()),
                    "Бот принимает только подписанные копии этого сервера. Старые копии импортируйте через SSH.")
    else:
        log("Импорт старого архива без контрольных сумм. Проверьте источник и список клиентов.")


def copy(src, dst):
    require(not src.is_symlink(), f"Ссылка вместо файла {src}")
    if src.is_dir():
        dst.mkdir(parents=True, exist_ok=True)
        for item in src.iterdir():
            copy(item, dst / item.name)
    else:
        require(src.is_file(), f"Нет обычного файла {src}")
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dst)
        dst.chmod(0o700 if src.stat().st_mode & 0o111 else 0o600)


def include_legacy_bot(state, unit):
    """Make old inline systemd credentials restorable with --restore-bot."""
    if not unit.is_file():
        return
    from bot_upgrade import field as setting
    text = unit.read_text()
    token = setting(text, "Environment=AWG_BOT_TOKEN")
    if token:
        path = state / "bot.env"
        require(not path.exists() and "EnvironmentFile=" not in text, "Смешанные настройки бота")
        update(path, {"AWG_BOT_TOKEN": token,
                      "AWG_BOT_ADMINS": setting(text, "Environment=AWG_BOT_ADMINS")})


def snapshot(folder, etc, dest):
    config = folder / "amneziawg"
    state = folder / STATE
    for path in (config, state, folder / CLIENTS):
        path.mkdir(parents=True, exist_ok=True)
    for item in etc.iterdir():
        if item.suffix in (".conf", ".env", ".v3", ".meta") or item.name == "server_host":
            copy(item, config / item.name)
    if (dest / "clients").exists():
        copy(dest / "clients", folder / CLIENTS)
    for name in ("expiry.tsv", "install-state.env", "bot.env"):
        if (dest / name).exists():
            copy(dest / name, state / name)
    if (dest / "stats.db").exists():
        with sqlite3.connect(dest / "stats.db") as src, sqlite3.connect(state / "stats.db") as dst:
            src.backup(dst)
    snapshot_extra(folder)
    (folder / "MANIFEST").write_text(PROJECT + " backup format=1 " + str(int(time.time())) + "\n")


def current_pki():
    # Legacy main could stop between renaming easyrsa3 and installing its replacement.
    old = PKI.with_name(PKI.name + ".old")
    if not PKI.exists() and old.is_dir():
        require(not PKI.is_symlink() and not old.is_symlink(), "Проверьте ссылки в каталоге OpenVPN")
        log(f"Обнаружено прерванное восстановление OpenVPN. Исходные ключи в {old}")
        return old
    return PKI


def snapshot_extra(folder):
    source = current_pki()
    if source.exists():
        copy(source, folder / "openvpn/easyrsa3")
    for base, pattern, name in ((AZ, "custom*.sh", "custom"), (AZ / "config", "*.txt", "config"),
                                (KNOT, "*.lua", "knot"), (KNOT, "kresd.conf", "knot")):
        for path in base.glob(pattern):
            copy(path, folder / name / path.name)
    if (AZ / "client").exists():
        copy(AZ / "client", folder / "client")


def interfaces(plan, slot):
    suffix = "" if slot == "2" else slot
    for service, prefix in (("antizapret", "AZ"), ("vpn", "VPN")):
        key = prefix + suffix + "_"
        yield service + suffix, plan[key + "IFACE"], key + "PORT", key + "SUBNET"


def field(text, key):
    match = re.search(r"(?mi)^[ \t]*" + key + r"[ \t]*=[ \t]*([^#\s]+)", text)
    require(match, f"Нет {key} в конфигурации")
    return match[1]


def validate(config, plan):
    active = layers(config, plan)
    require(all(plan.get(k, "0") in ("0", "1") for k in ("LAYER2", "LAYER3", "LAYER31")), "Неверный флаг слоя")
    require(active, "Нет активных слоёв в services.env")
    ports, result = set(), {}
    for slot, version in active.items():
        profile = config / ("obfuscation" + ("" if slot == "2" else slot) + ".env")
        require(profile.is_file() and env(profile), f"Нет профиля {profile.name}")
        for svc, iface, port_key, subnet_key in interfaces(plan, slot):
            require(re.fullmatch(r"[a-zA-Z0-9_-][a-zA-Z0-9_.-]{0,14}", iface), "Ошибка имени интерфейса")
            text = (config / (iface + ".conf")).read_text()
            field(text, "PrivateKey")
            port = int(field(text, "ListenPort"))
            require(0 < port <= 65535 and port not in ports and str(port) == plan.get(port_key),
                    f"Проверьте порт {iface} в services.env и ListenPort")
            ports.add(port)
            require(plan.get(subnet_key), f"Нет {subnet_key}")
            require(field(text, "Address") == plan[subnet_key] + ".1/24",
                    f"Сеть {iface} не совпадает с services.env")
            detail = config / (iface + ".env")
            settings = env(detail)
            require(settings.get("PORT", str(port)) == str(port), f"Неверный порт в {detail.name}")
            userspace = slot != "2" and not (slot == "3" and plan.get("KMOD3") == "1")
            if userspace:
                require(detail.is_file(), f"Нет {detail.name}")
                # Legacy router/low profiles deliberately omit .v3 when no UAPI extras exist.
                flags = env(profile)
                extra = ("HPK_HEX", "HeaderProtectionKey", "ContentPaddingAddition", "RekeyAfterTime",
                         "RekeyTimeout", "RejectAfterTime", "KeepaliveTimeout", "MaxHandshakeAttempts",
                         "RandomTrailers", "DisableCookies")
                if any(flags.get("AWG_" + key) for key in extra):
                    path = config / (iface + ".v3")
                    require(path.is_file() and path.read_text().strip(), f"Нет параметров {iface}.v3")
            unit = ("awg3@" if userspace else "awg-quick@") + iface
            require(iface not in result, "Повтор интерфейса")
            result[iface] = (unit, port, svc, version)
    return result


def migrate(config, local, args):
    path = config / "services.env"
    if path.exists():
        require(not args.legacy_services, "--legacy-services нужен только архивам без services.env")
        return
    # Published AWG2 archives omitted the service plan. DNS and split policy cannot
    # be inferred from keys. Only reuse a matching, explicitly identified topology.
    plan = env(args.legacy_services) if args.legacy_services else dict(local)
    if args.replace_layers and not args.legacy_services and plan.get("LAYER2", "1") == "1":
        plan = {k: v for k, v in plan.items() if not k.startswith(
            ("LAYER3", "AZ3", "VPN3", "MTU3", "AWG_MIMIC3", "AWG_ENDPOINT3"))}
    require(plan.get("MODE") in ("parallel", "keep", "replace") and
            layers(config, plan) == {"2": "2"} and not (config / "obfuscation3.env").exists(),
            "Старая копия без services.env. Передайте исходный план через --legacy-services.")
    for svc, iface, port, subnet in interfaces(plan, "2"):
        prefix = port[:-4]
        require(re.fullmatch(r"[\w.-]+", iface) and plan.get(prefix + "DNS") and
                plan.get(prefix + "SPLIT") in ("0", "1"), "Нужны исходные DNS и режимы VPN")
        text = (config / (iface + ".conf")).read_text()
        require(field(text, "Address") == plan[subnet] + ".1/24",
                "Подсети не совпадают. Укажите исходный --legacy-services.")
        plan[port] = field(text, "ListenPort")
        log(f"Старый архив {svc}. Порт {plan[port]} из ListenPort, сеть {plan[subnet]}, "
            f"DNS {plan[prefix + 'DNS']}. Проверьте режим {plan['MODE']}.")
    update(path, plan)


def extras(folder):
    if (current_pki() / "pki/ca.crt").is_file():
        require((folder / "openvpn/easyrsa3/pki/ca.crt").is_file(),
                "В копии нет центра сертификации действующего OpenVPN")
    if (folder / "openvpn/easyrsa3").is_dir():
        yield folder / "openvpn/easyrsa3", PKI
    for name, dst, pattern in (("custom", AZ, r"custom[^/]*\.sh"), ("config", AZ / "config", r".+\.txt"),
                               ("knot", KNOT, r".+\.lua|kresd\.conf")):
        for path in (folder / name).glob("*"):
            require(path.is_file() and re.fullmatch(pattern, path.name), f"Ошибка архива {name}")
            yield path, dst / path.name
    if (folder / "client").exists():
        # AntiZapret also owns unrelated client files. Only replace archived entries.
        for item in (folder / "client").iterdir():
            yield item, AZ / "client" / item.name


def restart_extra(plan):
    run("systemctl", "restart", "openvpn-server@antizapret", "openvpn-server@vpn")
    run("bash", AZ / "doall.sh")
    require((KNOT / "kresd.conf").is_file(), "Не найден kresd.conf")
    run("bash", "/opt/antizapret-awg/awg-knot-view.sh",
        env=dict(os.environ, AWG_STRICT_DNS="1", AWG_DEFER_DNS="1"))
    units = [u for u in ("kresd@1", "kresd@2", "knot-resolver")
             if subprocess.run(["systemctl", "is-active", "--quiet", u]).returncode == 0]
    require(units, "Нет работающего Knot Resolver")
    for unit in units:
        run("systemctl", "restart", unit)
        run("systemctl", "is-active", "--quiet", unit)


def pubkey(text):
    return run("awg", "pubkey", input=field(text, "PrivateKey") + "\n",
               text=True, capture_output=True).stdout.strip()


def exports(root, dest, mode="--check-tree"):
    if not any(root.glob("*/*-am.conf")):
        return
    python = dest / "venv/bin/python"
    cmd = [python if python.is_file() else sys.executable, Path(__file__).with_name("awg-export.py"),
           mode, root]
    subprocess.run(cmd, check=True)


def clients(folder, services):
    """Validate saved keys and remove expired access before restarting any service."""
    config, exports = folder / "amneziawg", folder / CLIENTS
    ledger = folder / STATE / "expiry.tsv"
    deadlines = {}
    for line in ledger.read_text().splitlines() if ledger.exists() else []:
        if not line:
            continue
        parts = line.split("\t")
        require(len(parts) == 3 and parts[2].isdigit(), "Повреждён expiry.tsv")
        name, svc, end = parts
        require(name and "/" not in name and re.fullmatch(r"[\w.-]+", svc)
                and (name, svc) not in deadlines, "Ошибка имени или дубликат срока")
        deadlines[name, svc] = int(end)
    checked = set()
    names = {entry[2] for entry in services.values()}
    for path in exports.rglob("*-am.conf"):
        require(path.parent.parent == exports and path.parent.name in names,
                f"Неизвестный слой клиента {path.name}")
    for iface, (_, _, svc, _) in services.items():
        server = config / (iface + ".conf")
        text = server.read_text()
        public = pubkey(text)
        require(public, "Ошибка серверного ключа")
        peers = {field(block, "PublicKey"): block for block in re.split(
            r"(?mi)^\s*\[Peer\]", text)[1:]}
        matched = set()
        for path in (exports / svc).glob("*-am.conf"):
            require(path.name.startswith(svc + "-"), f"Неизвестный файл {path.name}")
            name = path.name[len(svc)+1:-len("-am.conf")]
            data = path.read_text()
            key = pubkey(data)
            require(key and key not in matched, f"Повтор или ошибка ключа {path.name}")
            matched.add(key)
            checked.add((name, svc))
            if deadlines.get((name, svc), float("inf")) <= time.time():
                remove_peer(server, key)
                set_expiry(ledger, name, svc, "")
                remove_exports(path.parent / (svc + "-" + name))
                log(f"Истёк срок {svc}/{name}, доступ исключён из восстановления")
                continue
            require(key in peers and field(data, "PublicKey") == public and
                    field(data, "PresharedKey") == field(peers[key], "PresharedKey") and
                    field(data, "Address") == field(peers[key], "AllowedIPs"),
                    f"Ключи {path.name} не соответствуют серверу. Проверьте исходную копию.")
        require(not (peers.keys() - matched), f"{iface}: в архиве не хватает клиентских ключей")
    require(deadlines.keys() <= checked, "Нет клиента для записи expiry.tsv")
    return ledger.exists() and bool(ledger.read_text().strip())


def changes(folder, etc, dest, args):
    config, state = folder / "amneziawg", folder / STATE
    plan = env(config / "services.env")
    live = dest / "bot.env"
    saved = state / "bot.env"
    if args.restore_bot:
        env(saved)
        require(saved.is_file(), "В архиве нет bot.env")
        yield saved, live
    bot = env(saved if args.restore_bot else live)
    settings = state / "install-state.env"
    if settings.exists() or (dest / settings.name).exists():
        if not settings.exists():
            copy(dest / settings.name, settings)
        env(settings)
        values = {k: bot[k] for k in ("AWG_BOT_TOKEN", "AWG_BOT_ADMINS") if k in bot}
        if values:
            log("AWG_BOT_TOKEN и администраторы согласованы с выбранным bot.env")
        if plan.get("ENDPOINT"):
            values["AWG_ENDPOINT"] = plan["ENDPOINT"]
        update(settings, values)
        yield settings, dest / settings.name
    for path in config.iterdir():
        require(path.is_file() and re.fullmatch(r"[\w.-]+\.(conf|env|meta|v3)|server_host", path.name),
                "Посторонний файл в amneziawg")
        if path.suffix in (".env", ".meta"):
            env(path)
        yield path, etc / path.name
    exports = folder / CLIENTS
    require(exports.is_dir(), "Нет каталога клиентов. Нужна полная копия.")
    protect(exports)
    yield exports, dest / "clients"
    ledger = state / "expiry.tsv"
    yield ledger if ledger.exists() else None, dest / ledger.name
    if (state / "stats.db").exists():
        for ext in ("-wal", "-shm", "-journal"):
            yield None, dest / ("stats.db" + ext)
        yield state / "stats.db", dest / "stats.db"
    yield from extras(folder)


def replace(src, dst):
    """Never merge client directories or truncate an existing file in place."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    require(not any(p.is_symlink() for p in (dst, *dst.parents)), f"Ссылка в назначении {dst}")
    with tempfile.TemporaryDirectory(dir=dst.parent) as tmp:
        ready = Path(tmp) / "new"
        if src is not None:
            copy(src, ready)
            if dst.parent == KNOT:
                # Knot may drop privileges before reading its configuration.
                if dst.exists():
                    stat = dst.stat()
                    os.chown(ready, stat.st_uid, stat.st_gid)
                    ready.chmod(stat.st_mode & 0o777)
                else:
                    ready.chmod(0o644)
        if dst.is_dir() or (src is None and dst.exists()):
            dst.rename(Path(tmp) / "old")
        if src is not None:
            os.replace(ready, dst)


def verify_live(etc, iface, port):
    def show(field_name):
        return run("awg", "show", iface, field_name, text=True, capture_output=True).stdout.strip()
    text = (etc / (iface + ".conf")).read_text()
    peers = {field(block, "PublicKey") for block in re.split(r"(?mi)^\s*\[Peer\]", text)[1:]}
    require(show("listen-port") == str(port), f"После перезапуска неверный порт {iface}")
    require(show("public-key") == pubkey(text), f"Не совпадает серверный ключ {iface}")
    require(set(show("peers").split()) == peers, f"Не совпадает список клиентов {iface}")


def saved_endpoints(folder, dest, plan, slots, args):
    """Only edit the private restore stage, before publishing any live changes."""
    rewrite = args.rewrite_endpoints
    require(not (rewrite and args.telegram), "Замену сохранённых адресов подтвердите через SSH")
    for slot in slots:
        for service, _, port_key, _ in interfaces(plan, slot):
            paths = sorted((folder / CLIENTS / service).glob("*-am.conf"))
            if not paths:
                continue
            host = plan.get("AWG_ENDPOINT" + slot) or ""
            if not host:
                try:
                    host = run("bash", Path(__file__).with_name("client-awg.sh"), "endpoint-default",
                               text=True, capture_output=True, timeout=15).stdout.strip()
                except (OSError, subprocess.SubprocessError):
                    host = ""
            if not host:
                log(f"{service}: общий адрес неизвестен. Проверьте сохранённые Endpoint.")
                require(not rewrite, "Сначала задайте адрес через --endpoints")
                continue
            port = plan[port_key]
            expected = f"{host}:{port}"
            different = []
            for path in paths:
                try:
                    old = field(path.read_text(), "Endpoint")
                except ValueError:
                    old = ""
                if old != expected:
                    different.append(path)
            if not different:
                continue
            log(f"{service}: у {len(different)} сохранённых конфигов адрес отличается от {expected}.")
            if not rewrite:
                log("Сохраняю старые адреса, включая повторную выдачу ботом. "
                    "Для замены добавьте --rewrite-endpoints.")
                continue
            import client_endpoints as endpoints
            checked = endpoints.validate(host)
            require(checked, "Задайте конкретный адрес")
            endpoints.rewrite_clients(different, dest, None, lambda _, path, data: atomic(path, data) if data is not None else path.unlink(missing_ok=True),
                                      lambda data: endpoints.change_endpoint(data, host=checked, port=port))
            log(f"Подготовлена замена на {expected} в конфигурациях, ссылках и QR. "
                "Раздайте файлы заново после восстановления.")


def apply(folder, etc, dest, args):
    require(not Path("/var/lib/az-awg2-update/pending.json").exists(),
            "Сначала завершите откат обновления AWG")
    config = folder / "amneziawg"
    local = env(etc / "services.env")
    migrate(config, local, args)
    if args.local_endpoints:
        path = config / "services.env"
        keys = ("AWG_ENDPOINT2", "AWG_ENDPOINT3", "AWG_ENDPOINT31")
        update(path, {k: local.get(k, "") for k in keys})
    plan = env(config / "services.env")
    previous = layers(etc, local)
    active = layers(config, plan)
    services = validate(config, plan)
    retired, obsolete = [], []
    for slot, version in previous.items():
        changed = active.get(slot) != version
        for _, iface, _, _ in interfaces(local, slot):
            require(re.fullmatch(r"[a-zA-Z0-9_-][a-zA-Z0-9_.-]{0,14}", iface), "Ошибка имени интерфейса")
            userspace = slot != "2" and not (slot == "3" and local.get("KMOD3") == "1")
            unit = ("awg3@" if userspace else "awg-quick@") + iface
            different = iface not in services or services[iface][0] != unit
            if changed or different:
                log(f"Архив заменяет действующий слой {version} ({iface})")
                require(args.replace_layers and not args.telegram,
                        "Остановлено до записи. Для намеренного отката через SSH проверьте "
                        "--replace-layers --plan. Старые подключения этого слоя прервутся.")
            if different:
                retired.append(unit)
                obsolete.extend(etc / (iface + ext) for ext in (".conf", ".env", ".v3"))
        if slot not in active:
            base = "obfuscation" + ("" if slot == "2" else slot)
            obsolete.extend(etc / (base + ext) for ext in (".env", ".meta"))
    for iface, (unit, _, _, _) in services.items():
        if not (config / (iface + ".v3")).exists() and (etc / (iface + ".v3")).exists():
            obsolete.append(etc / (iface + ".v3"))
    for path in obsolete:
        require(not (config / path.name).exists(), f"В архиве есть неактивный файл {path.name}")
    for unit, _, _, _ in services.values():
        run("systemctl", "cat", unit, stdout=subprocess.DEVNULL)
        if unit.startswith("awg3@"):
            require(shutil.which("amneziawg-go"), "Сначала установите движок и службы 3.1")
    if not (folder / "INDEX.json").exists():
        # Older installations may have never created the export directory.
        # clients() still requires every configured peer to have its private key.
        (folder / CLIENTS).mkdir(parents=True, exist_ok=True)
    timed = clients(folder, services)
    saved_endpoints(folder, dest, plan, active, args)
    exports(folder / CLIENTS, dest, "--repair-tree")
    if timed:
        for action in ("is-enabled", "is-active"):
            run("systemctl", action, "--quiet", "awg-expire.timer")
    items = list(changes(folder, etc, dest, args))
    items.extend((None, path) for path in dict.fromkeys(obsolete) if path.exists())
    old = dest / "clients"
    new = folder / CLIENTS
    def roster(base):
        result = {}
        for path in base.glob("*/*-am.conf"):
            try:
                text = path.read_text()
                value = (pubkey(text), field(text, "PublicKey"), field(text, "PresharedKey"))
            except (ValueError, subprocess.CalledProcessError):
                value = "<повреждён>"
            result[path.relative_to(base)] = value
        return result
    before, after = roster(old), roster(new)
    lost = [str(k) for k in before if before[k] != after.get(k)]
    gained = [str(k) for k in after if after[k] != before.get(k)]
    def expiry(path):
        return {tuple(row.split("\t")) for row in path.read_text().splitlines() if row} if path.exists() else set()
    old_terms = expiry(dest / "expiry.tsv")
    new_terms = expiry(folder / STATE / "expiry.tsv")
    changed_terms = sorted({row[0] for row in old_terms ^ new_terms})
    if changed_terms:
        log(f"Изменятся сроки доступа: {changed_terms}")
    if lost or gained or changed_terms:
        log(f"Уйдут или изменятся {lost}. Вернутся или изменятся {gained}. "
            "Проверьте, нет ли ранее отозванного доступа.")
        require(args.accept_clients or args.plan, "Подтвердите список через SSH флагом --accept-clients")
    for iface, (unit, port, svc, version) in services.items():
        log(f"{svc} · {iface} · UDP {port} · {unit} · профиль {version}")
    for key in ("ENDPOINT", "AWG_ENDPOINT2", "AWG_ENDPOINT3", "AWG_ENDPOINT31"):
        if plan.get(key):
            log(f"{key} = {plan[key]}")
    if args.plan:
        log("Проверка завершена. Изменений нет.")
        return
    etc.mkdir(parents=True, exist_ok=True)
    dest.mkdir(parents=True, exist_ok=True)
    # Only after validation and --plan. Save the real pre-restore PKI in the undo vault.
    previous_pki = current_pki()
    if previous_pki != PKI and (folder / "openvpn/easyrsa3").is_dir():
        previous_pki.rename(PKI)
    marker = etc / ".restore-in-progress"
    vault = Path(tempfile.mkdtemp(prefix=".before-restore-", dir=dest))
    undo = []
    for i, (_, dst) in enumerate(items):
        saved = None
        if dst.exists():
            saved = vault / str(i)
            copy(dst, saved)
        undo.append((saved, dst))
    atomic(vault / "paths.json", json.dumps([[p.name if p else None, str(d)] for p, d in undo]).encode())
    log(f"Предыдущее состояние и исключённые файлы сохранены в {vault}")
    atomic(marker, f"MARK_STARTED={int(time.time())}\nMARK_ARCHIVE={shlex.quote(str(args.file))}\n".encode())
    applied = 0
    touched = []
    def status(unit, query):
        return subprocess.run(["systemctl", query, "--quiet", unit]).returncode == 0
    def remember(unit):
        touched.append((unit, status(unit, "is-enabled"), status(unit, "is-active")))
    try:
        for unit in retired:
            remember(unit)
            run("systemctl", "disable", "--now", unit)
        for src, dst in items:
            applied += 1
            replace(src, dst)
        for unit, _, _, _ in services.values():
            remember(unit)
            run("systemctl", "enable", unit)
            run("systemctl", "restart", unit)
            run("systemctl", "is-active", "--quiet", unit)
        restart_extra(plan)
        for iface, (_, port, _, _) in services.items():
            verify_live(etc, iface, port)
    except BaseException:
        log("Ошибка восстановления. Возвращаю файлы. Проверьте службы и повторите восстановление.")
        for src, dst in reversed(undo[:applied]):
            try:
                replace(src, dst)
            except (ValueError, OSError) as exc:
                log(f"Не удалось вернуть {dst} из {vault}: {exc}")
        for unit, enabled, running in reversed(touched):
            subprocess.run(["systemctl", "enable" if enabled else "disable", unit])
            subprocess.run(["systemctl", "restart" if running else "stop", unit])
        if touched:
            try:
                restart_extra(local)
            except (ValueError, OSError, subprocess.CalledProcessError):
                log("Проверьте восстановление OpenVPN, DNS и маршрутов вручную.")
        raise
    marker.unlink()
    if args.restore_bot:
        log("bot.env восстановлен. Проверьте токен и администраторов, затем перезапустите awg-bot.")
    log("Восстановление завершено. Проверьте awg-doctor.")


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    parser.add_argument("etc", type=Path)
    parser.add_argument("dest", type=Path)
    sub = parser.add_subparsers(dest="action", required=True)
    backup = sub.add_parser("backup")
    backup.add_argument("file", type=Path, nargs="?")
    backup.add_argument("--for-update", action="store_true", help=argparse.SUPPRESS)
    backup.add_argument("--include-legacy-bot", action="store_true")
    backup.add_argument("--encrypt", action="store_true")
    backup.add_argument("--telegram", action="store_true")
    restore = sub.add_parser("restore")
    restore.add_argument("file", type=Path)
    restore.add_argument("--telegram", action="store_true")
    restore.add_argument("--restore-bot", action="store_true")
    endpoints = restore.add_mutually_exclusive_group()
    endpoints.add_argument("--archive-endpoints", action="store_true", help="Адреса слоёв из архива (по умолчанию)")
    endpoints.add_argument("--local-endpoints", action="store_true")
    restore.add_argument("--rewrite-endpoints", action="store_true",
                         help="обновить адреса сохранённых конфигов, ссылок и QR по восстановленному плану")
    restore.add_argument("--replace-layers", action="store_true")
    restore.add_argument("--accept-clients", action="store_true")
    restore.add_argument("--plan", action="store_true")
    restore.add_argument("--legacy-services", type=Path)
    args = parser.parse_args()
    if args.action == "restore" and args.telegram:
        require(not (args.restore_bot or args.accept_clients or args.replace_layers),
                "Изменение состава клиентов, слоёв и бота подтверждается через SSH")
    key = args.dest / ".backup-signing-key"
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp) / "stage"
        if args.action == "backup":
            output = args.file or Path(os.environ.get("AWG_BACKUP_DIR", "/root")) / (
                time.strftime("awg-backup-%Y%m%d-%H%M%S-") + os.urandom(4).hex() + ".tar.gz")
            require(not (args.etc / ".restore-in-progress").exists(),
                    "Сначала завершите прерванное восстановление")
            snapshot(folder, args.etc, args.dest)
            if args.for_update:
                require(not args.telegram, "Копия для отката доступна только локально")
                import awg_rollback
                awg_rollback.capture(folder / STATE, args.dest)
            if args.include_legacy_bot and not args.telegram:
                include_legacy_bot(folder / STATE, Path("/etc/systemd/system/awg-bot.service"))
            config = folder / "amneziawg"
            services = validate(config, env(config / "services.env"))
            for path in [*config.glob("*.env"), *config.glob("*.meta"), *(folder / STATE).glob("*.env")]:
                env(path)
            if args.telegram:
                # Never send the running bot token or installation secrets into chat.
                for name in ("bot.env", "install-state.env"):
                    (folder / STATE / name).unlink(missing_ok=True)
            # Validate a disposable copy. Expired entries are pruned only on restore.
            probe = Path(tmp) / "check"
            for name in ("amneziawg", STATE, CLIENTS):
                if not (probe / name).exists():
                    shutil.copytree(folder / name, probe / name, copy_function=os.link)
            clients(probe, services)
            exports(probe / CLIENTS, args.dest, "--check-profiles" if args.for_update else "--check-tree")
            seal(folder, key)
            print(publish(folder, output, args.encrypt or bool(os.environ.get("BACKUP_PASS"))))
        else:
            unpack(args.file, folder, key if args.telegram else None)
            os.environ.pop("BACKUP_PASS", None)
            apply(folder, args.etc, args.dest, args)


if __name__ == "__main__":
    try:
        main()
    except (KeyError, ValueError, OSError, sqlite3.Error, tarfile.TarError, subprocess.CalledProcessError) as exc:
        sys.exit(f"awg-backup: {exc}")
