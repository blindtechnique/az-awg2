"""Interactive setup outside the management lock. All writes go through the CLI."""
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
import zipfile

import options
import profiles as p

ROOT = Path(__file__).resolve().parent
URL = "https://github.com/XTLS/Xray-core/releases/download/v26.11.9/Xray-linux-64.zip"
ARCHIVE = "b651f7e1d9966ee2c1b1ee1bf8b52c72771824d3065dce96bbc8bcc19ed95f82"
BINARY = "e87bce586acdb9136aa5b1f1d9c8db9f1ea1d145b6d86368c7f6f662f9f6a66d"


def download(folder):
    p.require(platform.system() == "Linux" and platform.machine() == "x86_64",
              "Автозагрузка доступна на Linux amd64. Используйте --xray и --sha256")
    archive = folder / "xray.zip"
    subprocess.run(["curl", "-q", "-fsSL", "--proto", "=https", "--max-time", "180",
                    "--max-filesize", "134217728", "-o", str(archive), URL], check=True)
    p.require(hashlib.sha256(archive.read_bytes()).hexdigest() == ARCHIVE, "Не совпал SHA-256 архива Xray")
    with zipfile.ZipFile(archive) as z:
        binary = z.read("xray")
    p.require(hashlib.sha256(binary).hexdigest() == BINARY, "Не совпал SHA-256 Xray")
    path = folder / "xray"
    path.write_bytes(binary)
    return path


def ask(label, default=""):
    return input(label + (f" [{default}]" if default else "") + " ").strip() or default


def yes(label):
    return ask(label + " [да/Нет]").lower() in ("д", "да", "y", "yes")


def install():
    host = p.hostname(ask("Публичный домен или IPv4 сервера")).lower()
    port, sni, extra = "443", options.DEFAULT_SNI, []
    xhttp = 0
    if yes("Расширенные настройки?"):
        extra.extend(["--update-hours", ask("Интервал обновления подписки в часах", "6")])
        az_flag = ask("Значок AntiZapret в Happ, например CZ или 🇨🇿, Enter без флага")
        extra.extend(["--happ-az-flag", az_flag, "--happ-vpn-flag",
                      ask("Значок VPN (full) в Happ, минус без флага", az_flag)])
        extra.extend(["--title", ask("Название подписки до 25 символов, Enter для домена")])
        port = ask("TCP-порт REALITY", port)
        xhttp = int(ask("Дополнительный TCP-порт XHTTP Reality (экспериментально, 0 выключает)", "0"))
        if xhttp:
            extra.extend(["--xhttp-port", str(xhttp)])
        sni = ask("SNI", sni)
        for key, label in (("fingerprint", "uTLS обычных профилей"), ("happ_fingerprint", "uTLS Happ"),
                           ("sniffing", "Анализ трафика")):
            choices = p.SNIFFING if key == "sniffing" else p.FINGERPRINTS
            extra.extend(["--" + key.replace("_", "-"), ask(label + " (" + ", ".join(choices) + ")", p.DEFAULTS[key])])
        extra.extend(["--key-days", ask("Смена пары REALITY в днях. Каждый раз потребуется обновить все профили. 0 выключает", "0")])
        extra.extend(["--sid-days", ask("Смена Short ID в днях, 0 выключает. Пополнение запаса перезапускает VLESS", "0")])
    cmd = [sys.executable, str(ROOT / "manage.py"), "install", "--download",
           "--host", host, "--port", port, "--sni", sni, *extra]
    subprocess.run([*cmd, "--plan"], check=True)
    try:
        ipaddress.ip_address(host)
        domain = ""
    except ValueError:
        domain = host
    https = None
    if yes("Настроить HTTPS-подписку с автопродлением на сервере без nginx?"):
        name = ask("Домен подписки", domain).lower()
        tls = ask("TCP-порт подписки", "8443")
        p.require(not {int(port), xhttp}.intersection({80, int(tls)}), "Для ACME, подписки и входов REALITY нужны разные TCP-порты")
        https = ["bash", str(ROOT / "https.sh"), "--host", name, "--port", tls]
        subprocess.run([*https, "--plan"], check=True, stdout=subprocess.DEVNULL)
        p.require(not Path("/etc/nginx").exists(), "Для существующего nginx используйте --vless-https --plan")
        for n in ("80", tls):
            p.require(not subprocess.check_output(["ss", "-Hlnt", "sport = :" + n]).strip(), "Занят TCP " + n)
        print(f"Подписка https://{name}:{tls}/az/ требует публичной DNS-записи и TCP 80.")
        print("Будут установлены nginx и Certbot. Подтверждение означает согласие с условиями Let's Encrypt.")
    print("Будет загружен Xray 26.11.9 для Linux amd64 с проверкой SHA-256. AWG не перенастраивается.")
    if not yes("Начать установку?"):
        return
    subprocess.run(cmd, check=True)
    if https:
        print("VLESS установлен. Если выпуск сертификата прервётся, повторите только", *https)
        print("Для отдельной настройки бота, статистики и Доктора используйте bash install.sh --vless-tools.")
        subprocess.run(https, check=True)
    if os.environ.get("AZ_VLESS_TOOLS_INSTALLED") != "1":
        print("VLESS установлен. Теперь можно добавить общую статистику, Доктор и Telegram-бота.")
        print("Этот шаг можно повторить отдельно через bash install.sh --vless-tools.")
        subprocess.run([sys.executable, str(ROOT / "management.py")], check=True)
    subprocess.run(["az-vless", "doctor"], check=True)
    print("Готово. Создайте клиента в боте или командой az-vless add ИМЯ.")


def configure():
    cmd = ["az-vless", "settings"]
    subprocess.run(cmd, check=True)
    choices = [("Интервал обновления подписки в часах", "update-hours"),
               ("Значок AntiZapret в Happ, код страны, флаг или минус", "happ-az-flag"),
               ("Значок VPN (full) в Happ, код страны, флаг или минус", "happ-vpn-flag"),
               ("Название подписки, Enter для домена", "title"), ("Адрес выдачи", "host"), ("TCP-порт", "port"), ("SNI", "sni"),
               ("uTLS обычных профилей " + "/".join(p.FINGERPRINTS), "fingerprint"),
               ("uTLS Happ " + "/".join(p.FINGERPRINTS), "happ-fingerprint"),
               ("Sniffing auto/on/route/off", "sniffing"), ("Новый Short ID", "rotate-sid"),
               ("Смена Short ID в днях, 0 выключает", "sid-days"),
               ("Отключить прежние значения ports/sni/ids", "retire"),
               ("Создать новую пару ключей REALITY", "rotate-keys"),
               ("Смена ключей REALITY в днях, 0 выключает", "key-days"),
               ("Проверить HTTPS подписки", "certificate"),
               ("TCP-порт XHTTP Reality (экспериментально, 0 выключает)", "xhttp-port")]
    for i, (label, _) in enumerate(choices, 1):
        print(i, label)
    number = int(ask("Выберите пункт, 0 для выхода", "0"))
    if not number:
        return
    p.require(1 <= number <= len(choices), "Нет такого пункта")
    label, flag = choices[number - 1]
    cmd.append("--" + flag)
    if flag == "certificate":
        cmd.append("status")
    elif flag not in ("rotate-sid", "rotate-keys"):
        cmd.append(ask(label))
    if flag in ("fingerprint", "happ-fingerprint", "sniffing") and yes("Применить и к существующим клиентам?"):
        cmd.append("--existing")
    report = json.loads(subprocess.check_output([*cmd, "--plan"]))
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if "confirm" in report and cmd[-1] != "status" and yes("Применить?"):
        subprocess.run([*cmd, "--yes"], check=True)


if __name__ == "__main__":
    try:
        p.require(os.geteuid() == 0, "Нужен root")
        (configure if sys.argv[1:] == ["settings"] else install)()
    except (KeyboardInterrupt, EOFError):
        sys.exit("Ввод прерван")
    except (ValueError, OSError, subprocess.CalledProcessError) as exc:
        sys.exit(str(exc))
