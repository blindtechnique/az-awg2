"""One request per systemd socket activation, or an explicit local phone preview."""
import base64
import copy
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import secrets
import socket
import sys
import time


ETC = Path("/etc/antizapret-vless")


def experiments(az, vpn):
    # Keep both originals intact, including their credentials and route order.
    tcp = copy.deepcopy(az)
    tcp["remarks"] = "AntiZapret TCP (test)"
    tcp["routing"]["rules"].insert(0, dict(type="field", network="udp", port=443, outboundTag="deny"))
    mobile = copy.deepcopy(vpn)
    mobile["remarks"] = "VPN Mobile (test)"
    stream = mobile["outbounds"][0]["streamSettings"]
    stream.setdefault("sockopt", {})["dialerProxy"] = "mobile-tls"
    mobile["outbounds"].append(dict(
        tag="mobile-tls", protocol="freedom",
        settings=dict(fragment=dict(packets="tlshello", length="400-600", interval="10-20"))))
    return [tcp, mobile]


def reality(profile):
    return profile["outbounds"][0]["streamSettings"]["realitySettings"]


def transport(profile, pair):
    if pair:
        fingerprint, split = pair
        reality(profile)["fingerprint"] = fingerprint
        if split:
            stream = profile["outbounds"][0]["streamSettings"]
            stream.setdefault("sockopt", {})["dialerProxy"] = "client-hello"
            profile["outbounds"].append(dict(tag="client-hello", protocol="freedom",
                settings=dict(fragment=dict(packets="tlshello", length="400-600", interval="10-20"))))
    return profile


def tls_trials(az, vpn, mode="on"):
    """Compare bundled TLS implementations without changing the two originals."""
    result = []
    choices = ("firefox",) if mode == "firefox" else ("chrome", "firefox", "safari")
    for fingerprint in choices:
        if fingerprint == reality(az)["fingerprint"]:
            continue
        for original, title in ((az, "AntiZapret"), (vpn, "VPN")):
            profile = copy.deepcopy(original)
            profile["remarks"] = f"{title} {fingerprint.title()} (test)"
            reality(profile)["fingerprint"] = fingerprint
            result.append(profile)
    return result


def selector(path):
    return hashlib.sha256(path.encode()).hexdigest()


def select_experiments(data, folder):
    # Empty markers contain no subscription URLs. Rotation changes the path.
    enabled = {p.name for p in folder.glob("*") if p.is_file()}
    for path, item in data.items():
        if item.get("target") == "happ" and "vpn" in item and not item.get("xhttp_port"):
            key = selector(path)
            item["experiments"] = key in enabled
            item["tls_trial"] = "firefox" if key + ".firefox" in enabled else key + ".tls" in enabled


def toggle(name, action, *, tls=False):
    import subprocess
    from urllib.parse import urlsplit

    links = json.loads(subprocess.check_output(["az-vless", "subscriptions", name, "--happ", "both"]))
    if not links.get("happ"):
        raise SystemExit("No active Happ subscription")
    path = "/" + urlsplit(links["happ"]).path.rsplit("/", 1)[-1]
    folder = ETC / "happ-experiments"
    key = selector(path)
    if action not in ("on", "off") and not (tls and action == "firefox"):
        raise SystemExit("Unknown Happ selection")
    suffixes = (".tls", ".firefox") if tls else ("",)
    selected = ".firefox" if action == "firefox" else suffixes[0]
    if action != "off":
        folder.mkdir(mode=0o700, exist_ok=True)
        (folder / (key + selected)).touch(mode=0o600)
    for suffix in suffixes:
        if action == "off" or suffix != selected:
            (folder / (key + suffix)).unlink(missing_ok=True)
    print("Happ TLS" if tls else "Happ experiments", action)


def with_id(template, uid, item):
    profile = copy.deepcopy(template)
    profile["outbounds"][0]["settings"]["vnext"][0]["users"][0]["id"] = uid
    if "fingerprint" in item:
        reality(profile)["fingerprint"] = item["fingerprint"]
    analysis = item.get("fake_sniff" if "fakedns" in profile else "sniff")
    if analysis is not None:
        for inbound in profile["inbounds"]:
            inbound["sniffing"] = analysis
    return profile


def as_xhttp(profile, port, pair, tls_host=None):
    import profiles
    reality(profile)["fingerprint"] = pair[0] if pair else "firefox"
    return profiles.xhttp_profile(profile, port, tls_host)


def render(data, item):
    if item.get("scope") == "vpn":
        return render_full(data, item)
    result = render_base(data, item)
    if item.get("xhttp_port"):
        for profile in result if isinstance(result, list) else [result]:
            as_xhttp(profile, item["xhttp_port"], item.get("transport"), item.get("tls_host"))
    if item.get("scope") == "both":
        return [result, render_full(data, item)]
    return result


def render_full(data, item):
    full = item["full"]
    pair = full.get("transport")
    profile = transport(with_id(data["ng_vpn"], full["uid"], full), pair)
    return as_xhttp(profile, item["xhttp_port"], pair, item.get("tls_host"))


def render_base(data, item):
    target = item.get("target")
    if not target:
        return with_id(data["template"], item["uid"], item)
    if target == "vpn":
        return item["uri"]
    templates = data["mobile"]
    if target == "singbox":
        import singbox
        pool = templates["v2rayng"]["fakedns"][0]["ipPool"]
        return singbox.config(with_id(data["template"], item["uid"], item), pool, *item.get("transport", []))
    az = with_id(templates[target], item["uid"], item)
    if target == "happ":
        # No full credential in this entry. Even experimental switches must
        # never turn an already shared AZ link into a two-profile subscription.
        if "vpn" not in item:
            reality(az)["fingerprint"] = item["happ_fingerprint"]
            return [transport(az, item.get("transport"))]
        vpn = with_id(templates["vpn"], item["vpn"], item)
        result = [az, vpn]
        if "happ_fingerprint" in item:
            for profile in result:
                reality(profile)["fingerprint"] = item["happ_fingerprint"]
        if item.get("experiments"):
            result.extend(experiments(az, vpn))
        if item.get("tls_trial"):
            result.extend(tls_trials(az, vpn, item["tls_trial"]))
        for profile in result[:2]:
            transport(profile, item.get("transport"))
        return result
    return transport(az, item.get("transport"))


class Response(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_HEAD(self):
        self.do_GET()

    def send_profile(self, profile, target, expires, titles=None, usage=None, scope=None):
        plain = target == "vpn"
        body = base64.b64encode(profile.encode()) if plain else json.dumps(profile).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8" if plain else "application/json")
        self.send_header("Cache-Control", "private, no-store")
        self.send_header("Content-Length", str(len(body)))
        if target or titles:
            both = target == "happ" and len(profile) > 1
            names = titles or {"az": "AntiZapret", "both": "AntiZapret + VPN", "vpn": "VPN"}
            title = names[scope or ("vpn" if plain else "both" if both else "az")]
            if not title.isascii() or title.lower().startswith("base64:"):
                title = "base64:" + base64.b64encode(title.encode()).decode("ascii")
            self.send_header("Profile-Title", title)
            self.send_header("Profile-Update-Interval", str((titles or {}).get("update_hours", 6)))
        fields = []
        if usage:
            fields.extend([f"upload={usage['up']}", f"download={usage['down']}", f"total={usage['limit']}"])
        if expires and (target or usage):
            fields.append(f"expire={expires}")
        if fields:
            self.send_header("Subscription-Userinfo", "; ".join(fields))
        if target == "happ":
            self.send_header("Content-Disposition", 'attachment; filename="antizapret.json"')
            self.send_header("dns-from-json-enable", "true")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)


class Feed(Response):
    def send_page(self, page):
        # No external scripts, fonts, analytics, remote QR service or referrers.
        root = Path(__file__).resolve().parent
        nonce = secrets.token_hex(16)
        payload = json.dumps(page, ensure_ascii=True).replace("<", "\\u003c")
        body = (root.joinpath("connect.html").read_text(encoding="utf-8")
                .replace("@NONCE@", nonce)
                .replace("/*@QR@*/", root.joinpath("lean-qr.js").read_text(encoding="utf-8"))
                .replace("/*@PAGE@*/null", payload)).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "private, no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Robots-Tag", "noindex, nofollow, noarchive")
        self.send_header("Content-Security-Policy", "default-src 'none'; img-src data:; base-uri 'none'; frame-ancestors 'none'; "
                         f"form-action 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_GET(self):
        page = self.server.get("pages", {}).get(self.path)
        if page and (not page["expires"] or page["expires"] > time.time()):
            return self.send_page(page)
        item = self.server.get(self.path) if self.path.startswith("/") else None
        if (not item or item.get("target") not in (None, "happ", "v2rayng", "v2rayng-tun", "singbox", "vpn")
                or (item["expires"] and item["expires"] <= time.time())):
            self.send_error(404)
            return
        titles = self.server.get("tls_titles" if item.get("tls_host") else "xhttp_titles" if item.get("xhttp_port") else "titles")
        self.send_profile(render(self.server, item), item.get("target"), item["expires"], titles,
                          item.get("usage"), item.get("scope"))


def preview(path):
    """Temporary Termux import. Only one selected file, no directory serving."""
    profiles = json.loads(path.read_bytes())
    if not isinstance(profiles, list) or len(profiles) != 2:
        raise SystemExit("Expected the two-profile Happ JSON array")
    token = "/" + secrets.token_hex(32)

    class Preview(Response):
        timeout = 5

        def do_GET(self):
            if not secrets.compare_digest(self.path.encode(), token.encode()):
                self.send_error(404)
                return
            self.send_profile(profiles, "happ", 0)

    with HTTPServer(("127.0.0.1", 0), Preview) as server:
        server.timeout = 1
        print("Private local import URL (10 minutes, Ctrl+C to stop):", flush=True)
        print(f"http://127.0.0.1:{server.server_port}{token}", flush=True)
        until = time.monotonic() + 600
        while time.monotonic() < until:
            server.handle_request()


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] in ("--happ-experiments", "--happ-tls"):
        toggle(sys.argv[2], sys.argv[3], tls=sys.argv[1] == "--happ-tls")
        sys.exit(0)
    if len(sys.argv) == 3 and sys.argv[1] == "--preview":
        try:
            preview(Path(sys.argv[2]))
        except KeyboardInterrupt:
            pass
        sys.exit(0)
    import pwd

    if len(sys.argv) != 1:
        raise SystemExit("Usage: feed.py --happ-experiments NAME on|off or --happ-tls NAME on|firefox|off")
    # Isolated mode (-I) omits the root-owned release directory.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    data = json.loads((ETC / "feed.json").read_bytes())
    select_experiments(data, ETC / "happ-experiments")
    nobody = pwd.getpwnam("nobody")
    os.setgroups([])
    os.setgid(nobody.pw_gid)
    os.setuid(nobody.pw_uid)
    with socket.socket(fileno=sys.stdin.fileno()) as conn:
        conn.settimeout(5)
        Feed(conn, ("127.0.0.1", 0), data)
