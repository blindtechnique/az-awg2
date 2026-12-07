"""Run in a disposable offline Linux container with nginx, openssl, curl and ss."""
import http.server
import json
import shutil
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "vless"))
import manage as m
import options
import subscription_port as https
from urllib.parse import urlsplit


def lifecycle(tmp, install, args, ctl, run, fails, sessions, tcp):
    """Called under the isolated network lab's systemctl shim."""
    host = "lab.test"
    base = f"https://{host}:19443/az"
    cert = Path("/etc/letsencrypt/live") / host
    cert.mkdir(parents=True)
    shutil.copyfile(tmp/"cert", cert/"fullchain.pem")
    shutil.copyfile(tmp/"key", cert/"privkey.pem")
    os.environ["CURL_CA_BUNDLE"] = str(tmp/"cert")
    os.environ["SSL_CERT_FILE"] = str(tmp/"cert")
    options.MANAGED.parent.mkdir(parents=True)
    options.MANAGED.write_text(base + "\n")
    https.SITE.parent.mkdir(parents=True, exist_ok=True)
    https.SITE.write_bytes(https.render(host, [19443]))
    conf = tmp/"test-nginx.conf"
    conf.write_text(f"pid {tmp}/nginx.pid; events {{}} http {{ include {https.SITE}; }}")
    wrapper = tmp/"nginx"
    wrapper.write_text(f'#!/bin/sh\nif [ -f {tmp}/fail-nginx ]; then rm {tmp}/fail-nginx; exit 1; fi\n'
                       f'exec {shutil.which("nginx")} -c {conf} "$@"\n')
    wrapper.chmod(0o755)
    run("nginx")
    feed = subprocess.Popen(["systemd-socket-activate", "-a", "--inetd", "-l", "127.0.0.1:18089",
                             "python3", "-I", str(m.CURRENT/"feed.py")], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def download(url):
        return json.loads(run("curl", "-q", "-fsS", "--noproxy", "*", "--max-time", "5",
                              "--resolve", f"{host}:{urlsplit(url).port}:127.0.0.1", url))

    try:
        run(*install, "--host", "vpn.example", "--sni", host, "--port", "0", "--base", base,
            "--xhttp-tls-port", "19443", *args)
        assert json.loads(run(ctl, "doctor"))["primary"] == "tls"
        run(ctl, "add", "secure")
        def links(*flags):
            return json.loads(run(ctl, "subscriptions", "secure", *flags))
        old = links()["happ"]
        page = links("--page", "az")["page"]
        html = run("curl", "-q", "-fsS", "--noproxy", "*", "--max-time", "5",
                   "--resolve", f"{host}:19443:127.0.0.1", page)
        assert old in html and "qrLibrary" in html and "/*@PAGE@*/" not in html
        assert links("--happ", "both")["happ"] not in html
        mobile, = download(old)
        assert mobile == json.loads(run(ctl, "export", "secure", "--android", "happ"))
        assert "realitySettings" not in json.dumps(mobile)
        invocation = Path("/tmp/vl-units/invocation")
        before = invocation.read_text()
        ticket = json.loads(run(ctl, "settings", "--subscription-port", "19444", "--prepare", "42"))
        assert not ticket["restart"] and links()["happ"] == old
        run(ctl, "settings", "--confirm", ticket["nonce"], "--admin", "42")
        new = links()["happ"]
        assert old != new and download(old) == download(new) == [mobile]
        html = run("curl", "-q", "-fsS", "--noproxy", "*", "--max-time", "5",
                   "--resolve", f"{host}:19443:127.0.0.1", page)
        assert new in html and old not in html
        assert before == invocation.read_text()
        run(ctl, "settings", "--port", str(tcp), "--xhttp-port", "25443", "--yes")
        assert len({links(flag)["happ"] for flag in ("--tcp", "--xhttp", "--xhttp-tls")}) == 3
        assert links()["happ"] == new
        original = https.SITE.read_bytes()
        (tmp/"fail-nginx").touch()
        fails(ctl, "settings", "--xhttp-tls-port", "19445", "--yes")
        assert https.SITE.read_bytes() == original and download(old) == [mobile]
        assert json.loads(run(ctl, "doctor"))["tls_port"] == 19443
        run(ctl, "settings", "--xhttp-tls-port", "19445", "--yes")
        assert download(old)[0]["outbounds"][0]["settings"]["vnext"][0]["port"] == 19445
        for exchange in sessions:
            exchange()
        run(ctl, "settings", "--xhttp-tls-port", "0", "--xhttp-port", "0", "--yes")
        fails(ctl, "subscriptions", "secure", "--xhttp-tls")
        assert b"grpc_pass" not in https.SITE.read_bytes()
        run(ctl, "delete", "secure")
        run(ctl, "settings", "--base", "https://sub.example/az", "--yes")
        print("Fresh TLS only, three transports, HTTPS migration via admin confirmation, return to TCP OK", flush=True)
    finally:
        feed.terminate()
        feed.wait(timeout=5)
        run("nginx", "-s", "quit")


def exercise(root):
    host = "sub.example"
    cert, key = root/"cert.pem", root/"key.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                    "-subj", "/CN=" + host, "-addext", "subjectAltName=DNS:" + host,
                    "-keyout", key, "-out", cert], check=True, stderr=subprocess.DEVNULL)
    template = root/"template"
    template.write_text(https.TEMPLATE.read_text()
                        .replace("/etc/letsencrypt/live/HOST_NAME/fullchain.pem", str(cert))
                        .replace("/etc/letsencrypt/live/HOST_NAME/privkey.pem", str(key)))
    site = root/"site.conf"
    site.write_text(template.read_text().replace("HOST_NAME", host).replace("HTTPS_PORT", "8443"))
    marker = root/"base"
    c = dict(base=f"https://{host}:8443/az", port=443)
    marker.write_text(c["base"] + "\n")
    conf = root/"nginx.conf"
    conf.write_text(f"worker_processes 1; pid {root}/pid; error_log {root}/log; events {{}} "
                    f"http {{ access_log off; include {site}; }}")

    def nginx(*args):
        subprocess.run(["nginx", "-p", root, "-c", conf, *args], check=True)

    def reload_site():
        nginx("-t")
        nginx("-s", "reload")

    def commit():
        c["base"] = marker.read_text().strip()

    public = root/"feed"
    public.mkdir()
    (public/("1"*64)).write_bytes(b"same profile")

    def handler(*args):
        return http.server.SimpleHTTPRequestHandler(*args, directory=public)

    with (http.server.HTTPServer(("127.0.0.1", 18089), handler) as feed,
          patch.dict(os.environ, CURL_CA_BUNDLE=str(cert)),
          patch.object(options, "MANAGED", marker), patch.object(https, "SITE", site),
          patch.object(https, "TEMPLATE", template), patch.object(https, "reload_site", reload_site)):
        threading.Thread(target=feed.serve_forever, daemon=True).start()
        nginx()
        try:
            https.probe(host, 8443)
            for selected in (9443, 8443):
                https.publish(c, selected, m.write, commit)
                assert c["base"] == f"https://{host}:{selected}/az"
                for port in (8443, 9443):
                    body = subprocess.check_output(["curl", "-q", "-fsS", "--max-time", "3", "--noproxy", "*",
                                                    "--resolve", f"{host}:{port}:127.0.0.1",
                                                    f"https://{host}:{port}/az/" + "1"*64])
                    assert body == b"same profile"
            print("HTTPS 8443 -> 9443 -> 8443, both URLs served the same profile")
        finally:
            nginx("-s", "quit")
            feed.shutdown()


if __name__ == "__main__":
    if os.environ.get("AZ_DISPOSABLE_LAB") != "1" or not Path("/.dockerenv").exists():
        raise SystemExit("Use the disposable network lab")
    with tempfile.TemporaryDirectory() as tmp:
        exercise(Path(tmp))
