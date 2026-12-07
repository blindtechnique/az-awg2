"""Add a listener to the installer-owned HTTPS site before advertising it."""
import re
import socket
import ssl
import time
from pathlib import Path
from urllib.parse import urlsplit

import network
import options
import profiles as p

SITE = Path("/etc/nginx/conf.d/az-tls.conf")
TEMPLATE = Path(__file__).with_name("subscription-tls.conf.in")


def render(host, ports, tls=0, backend=""):
    template = TEMPLATE.read_text().replace("HOST_NAME", host)
    line = "    listen HTTPS_PORT ssl default_server;"
    protocol = "ssl http2" if tls else "ssl"
    listeners = [f"    listen {n} {protocol} default_server;" for n in ports]
    if tls:
        if tls not in ports:
            listeners.append(f"    listen {tls} {protocol} default_server; # XHTTP only")
            template = template.replace("        limit_except GET", f"        if ($server_port = {tls}) {{ return 404; }}\n        limit_except GET")
        location = f"""    location ^~ /az-stream/ {{
        if ($server_port != {tls}) {{ return 404; }}
        client_max_body_size 0;
        client_body_timeout 5m;
        grpc_read_timeout 5m;
        grpc_send_timeout 5m;
        grpc_set_header Host $host;
        grpc_pass grpc://{backend};
    }}
"""
        template = template.replace("    location / {", location + "    location / {")
    return template.replace(line, "\n".join(listeners)).encode()


def current(c):
    base = c["base"]
    url = urlsplit(base)
    host = url.hostname or ""
    marker = options.MANAGED
    p.require(re.fullmatch(r"[a-z0-9.-]+", host) and base == f"https://{host}:{url.port}/az"
              and marker.is_file() and not marker.is_symlink() and marker.read_text().strip() == base,
              "Автосмена порта доступна для штатной HTTPS-подписки")
    p.require(SITE.is_file() and not SITE.is_symlink(), "Не найден штатный сайт nginx")
    original = SITE.read_bytes()
    ports = [int(n) for n in re.findall(rb"(?m)^    listen ([0-9]+) ssl(?: http2)? default_server;$", original)]
    match = re.search(rb"if \(\$server_port != ([0-9]+)\)", original)
    tls = int(match[1]) if match else 0
    p.require(url.port in ports and original == config(c, ports, tls),
              "Конфигурация nginx изменена вручную. Автоматическая смена отключена")
    return host, original, ports, tls


def config(c, ports, tls):
    backend = p.addr(c, "transit") + ":14445" if tls else ""
    return render(urlsplit(c["base"]).hostname, ports, tls, backend)


def transport(c, releasing=()):
    _, original, ports, previous = current(c)
    tls = c.get("tls_port", 0)
    if tls and tls != previous and tls not in ports and tls not in releasing:
        p.require(not network.run("ss", "-H", "-ltn", "sport", "=", f":{tls}").strip(), f"TCP {tls} занят")
    return original, config(c, ports, tls)


def plan(c, port):
    host, original, ports, tls = current(c)
    p.require(tls == c.get("tls_port", 0), "Проверьте вход XHTTP TLS")
    p.require(1 <= port <= 65535 and port not in (80, 18089) and port not in p.public_ports(c),
              "Нужен отдельный свободный HTTPS-порт")
    if port not in ports and port != tls:
        p.require(not network.run("ss", "-H", "-ltn", "sport", "=", f":{port}").strip(), f"TCP {port} занят")
    if port not in ports:
        ports.append(port)
    return f"https://{host}:{port}/az", original, config(c, ports, tls), ports


def probe(host, port):
    # A synthetic, invalid token checks TLS, nginx and the local feed without disclosing credentials.
    for _ in range(8):
        try:
            status = network.run("curl", "-q", "-sS", "--noproxy", "*", "--max-time", "2",
                                 "--resolve", f"{host}:{port}:127.0.0.1", "-o", "/dev/null",
                                 "-w", "%{http_code}", f"https://{host}:{port}/az/" + "0"*64)
            if status.strip() == "404":
                return
        except (OSError, ValueError, RuntimeError):
            pass
        time.sleep(.25)
    raise ValueError(f"Не подтверждена работа HTTPS на TCP {port}")


def reload_site():
    network.run("nginx", "-t")
    network.run("systemctl", "reload", "nginx")


def check_tls(c):
    host, port = urlsplit(c["base"]).hostname, c["tls_port"]
    context = ssl.create_default_context()
    context.set_alpn_protocols(["h2"])
    # nginx reload is asynchronous. Wait for a worker with HTTP/2 enabled.
    for _ in range(12):
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=2) as conn:
                with context.wrap_socket(conn, server_hostname=host) as tls:
                    if tls.selected_alpn_protocol() == "h2":
                        return
        except OSError:
            pass
        time.sleep(.25)
    raise ValueError(f"Проверьте сертификат и HTTP/2 на TCP {port}")


def publish(c, port, write, commit):
    base, original, updated, ports = plan(c, port)
    marker = options.MANAGED
    previous = marker.read_bytes()
    try:
        if updated != original:
            write(SITE, updated, 0o644)
            reload_site()
        for n in ports:
            probe(urlsplit(base).hostname, n)
        write(marker, (base + "\n").encode())
        commit()
    except BaseException:
        write(marker, previous)
        if updated != original:
            write(SITE, original, 0o644)
            reload_site()
        raise
