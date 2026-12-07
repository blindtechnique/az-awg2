"""Exercise installed CLI and real namespace/Xray in vless_lab's disposable container.
Only the service manager is simulated. No host mounts are writable.
"""
import base64
import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import shutil
import socket
import sqlite3
import time
from urllib.parse import parse_qs, unquote, urlsplit

SYSTEMCTL = r"""#!/bin/bash
set -eu
cd /tmp
ctl=/usr/local/bin/az-vless
dir=/tmp/vl-units
mkdir -p "$dir"
stop() {
    if [[ $1 == az-vless.service && -f $dir/pid ]]; then
        kill "$(cat "$dir/pid")" 2>/dev/null || true
        rm -f "$dir/pid"
        sleep .15
    fi
    if [[ $1 == az-vless-net.service ]]; then "$ctl" net-down; fi
    rm -f "$dir/$1"
}
start() {
    if [[ $1 == az-vless-xhttp.socket && -f $dir/fail-xhttp ]]; then return 1; fi
    if [[ $1 == az-vless-net.service && ! -f $dir/$1 ]]; then "$ctl" net-up; fi
    if [[ $1 == az-vless.service && ! -f $dir/$1 ]]; then
        start az-vless-net.service
        cp /etc/antizapret-vless/server.json /tmp/fixture-server.json
        chmod 644 /tmp/fixture-server.json
        ip netns exec az-vless setpriv --reuid=nobody --regid=nogroup --clear-groups \
            /opt/antizapret-vless/current/xray run -c /tmp/fixture-server.json </dev/null >/tmp/vl-xray-log 2>&1 &
        echo $! >"$dir/pid"
        tr -d '-' </proc/sys/kernel/random/uuid >"$dir/invocation"
    fi
    touch "$dir/$1"
}
op=$1
shift
case "$op" in
    show) cat "$dir/invocation";;
    is-active) test -f "$dir/$2";;
    daemon-reload) ;;
    reload) [[ $1 == nginx ]] && nginx -s reload ;;
    enable|disable)
        if [[ $1 == --now ]]; then
            shift
            for unit in "$@"; do
                if [[ $op == enable ]]; then start "$unit"; else stop "$unit"; fi
            done
        fi;;
    restart) stop "$1"; start "$1";;
    start|stop) for unit in "$@"; do "$op" "$unit"; done;;
    *) exit 42;;
esac
"""


def exercise(tmp, ips, sessions, app_dns):
    import network as n
    if not Path("/.dockerenv").exists() or os.getenv("AZ_DISPOSABLE_LAB") != "1":
        raise RuntimeError("Only in vless_lab")
    assert not Path("/etc/antizapret-vless").exists()
    root = Path(__file__).resolve().parents[1]
    src = Path("/etc/wireguard/ips")
    src.parent.mkdir(exist_ok=True)
    src.write_text(ips.read_text())
    with open("/etc/hosts", "a") as hosts:
        hosts.write("\n93.184.216.34 lab.test wrong-cert.test blocked.test\n93.184.216.1 vpn.example\n")
    shim = tmp / "systemctl"
    shim.write_text(SYSTEMCTL)
    shim.chmod(0o755)
    os.environ["PATH"] = str(tmp) + ":" + os.environ["PATH"]
    binary = Path("/usr/local/bin/xray")
    args = ["--xray", str(binary), "--sha256", hashlib.sha256(binary.read_bytes()).hexdigest()]
    install = ["bash", str(root / "install.sh"), "--vless"]
    opts = ["--host", "vpn.example", "--sni", "lab.test", "--base", "https://sub.example/az"]
    ctl = "/usr/local/bin/az-vless"

    def run(*cmd):
        return subprocess.check_output(cmd, text=True)

    def fails(*cmd):
        result = subprocess.run(cmd, capture_output=True)
        assert result.returncode != 0, cmd[:2]

    def login(profile, allowed, target=None, expected_source=None, public_port=None, *, download=False):
        cfg = json.loads(json.dumps(profile))
        settings = json.loads(run(ctl, "settings"))
        import ipaddress
        backend = str(ipaddress.ip_network(settings["transit"])[2])
        endpoint = cfg["outbounds"][0]["settings"]["vnext"][0]
        if public_port:
            assert endpoint["address"] == "vpn.example"
            endpoint["port"] = public_port
        else:
            xhttp = cfg["outbounds"][0]["streamSettings"]["network"] == "xhttp"
            endpoint.update(address=backend, port=14444 if xhttp else 14443)
        # v2rayNG needs a routing object even for full VPN. Only AZ has a
        # direct outbound and a rule selecting it. Check both independently.
        split = any(o.get("tag") == "direct" for o in cfg["outbounds"])
        rules = cfg.get("routing", {}).get("rules", [])
        assert split == any(rule.get("outboundTag") == "direct" for rule in rules)
        mode = "az" if split else "vpn"
        target = target or ("blocked.test" if mode == "az" else "93.184.216.34")
        expected_source = expected_source or str(ipaddress.ip_network(settings[mode])[2])
        cfg["inbounds"][0]["port"] = 10811
        path = tmp / "temporary-client.json"
        path.write_text(json.dumps(cfg))
        with (open(tmp / "client-test.log", "w") as log,
              subprocess.Popen(["xray", "run", "-c", path], stdout=log, stderr=log) as proc):
            try:
                # Wait only for the local listener. Never retry a failed request
                # or warm up the server with a different profile.
                for _ in range(60):
                    if proc.poll() is not None:
                        break
                    try:
                        with socket.create_connection(("127.0.0.1", 10811), timeout=.2):
                            break
                    except OSError:
                        time.sleep(.05)
                else:
                    raise AssertionError("Local SOCKS listener never started")
                if "fakedns" in cfg:
                    address, = app_dns(target, port=10811)
                    assert address in ipaddress.ip_network(cfg["fakedns"][0]["ipPool"])
                    target = str(address)
                response = subprocess.run(["curl", "-fsS", "--max-time", "15" if allowed else "3",
                                           "--noproxy", "", "--socks5-hostname", "127.0.0.1:10811",
                                           f"http://{target}:8080/" + ("quota" if download else "")], capture_output=True)
                if proc.poll() is not None or (response.returncode == 0) != allowed:
                    for log_path in (tmp / "client-test.log", Path("/tmp/vl-xray-log")):
                        print(log_path.read_text()[-2400:], flush=True)
                    raise AssertionError(response.stderr)
                if allowed:
                    assert response.stdout.decode().strip() == expected_source
                    if download:
                        assert len(response.stdout) == 600 * 1024
            finally:
                proc.terminate()

    import vless_warp
    with vless_warp.legacy_mapping(run):
        fails(*install, *opts, "--sni", "wrong-cert.test", *args)
        assert not Path(ctl).exists()
        plan = json.loads(run(*install, *opts, "--plan"))
        assert plan["target_check"]["alpn"] == "h2"
        assert plan["backend"] == "iptables-chain" and not Path(ctl).exists()
        fresh_xhttp = ["--port", "0", "--xhttp-port", "25443"] if os.getenv("AZ_TEST_CUSTOM_POOLS") else []
        if not fresh_xhttp and os.getenv("AZ_TEST_MANAGED_TLS"):
            import vless_https_port
            vless_https_port.lifecycle(tmp, install, args, ctl, run, fails, sessions, plan["port"])
        else:
            run(*install, *opts, *fresh_xhttp, *args)
        if fresh_xhttp:
            assert json.loads(run(ctl, "doctor"))["xhttp_port"] == 25443
            run(ctl, "settings", "--port", str(plan["port"]), "--xhttp-port", "0", "--yes")
            print("Fresh XHTTP-only installation OK", flush=True)
        assert json.loads(run(ctl, "doctor"))["backend"] == "iptables-chain"
        # The earlier Reality listener still owns TCP 443. A failed move
        # must leave this installation serving on the original port.
        fails(ctl, "settings", "--port", "443")
        assert json.loads(run(ctl, "doctor"))["port"] == plan["port"]
    run(ctl, "sync")
    assert json.loads(run(ctl, "doctor"))["backend"] == "nft-map"
    print("Installed with empty iptables chains, rejected busy TCP 443, migrated to nft map", flush=True)
    run("systemd-analyze", "verify", *map(str, Path("/etc/systemd/system").glob("az-vless-*")))
    run(ctl, "add", "alice", "--days", "1")
    run(ctl, "doctor", "--domain", "blocked.test", "--probe-port", "8080")
    invocation = Path("/tmp/vl-units/invocation")
    invocation.write_text("f" * 32)
    fails(ctl, "doctor")
    run(ctl, "sync")
    assert invocation.read_text() != "f" * 32
    reserve = Path("/etc/antizapret-vless/reserved.json")
    wanted = reserve.read_bytes()
    reserve.unlink()
    run(ctl, "sync")
    assert reserve.read_bytes() == wanted
    first = json.loads(run(ctl, "export", "alice"))
    before_export = invocation.read_text()
    run(ctl, "settings", "--sni", "blocked.test", "--plan")
    fails(ctl, "settings", "--sni", "wrong-cert.test", "--yes")
    assert json.loads(run(ctl, "settings"))["sni"] == "lab.test"
    assert invocation.read_text() == before_export
    print("Valid SNI accepted in preview, mismatched certificate rejected without restart", flush=True)
    for target in ("v2rayng", "happ", "v2rayng-tun"):
        mobile = json.loads(run(ctl, "export", "alice", "--android", target))
        assert mobile["outbounds"][0] == first["az"]["outbounds"][0]
    assert invocation.read_text() == before_export
    assert first == json.loads(run(ctl, "export", "alice"))
    token = first["subscription"].rsplit("/", 1)[1]
    def get(key=token, method="GET"):
        a, b = socket.socketpair()
        with a, b:
            b.sendall((method + " /" + key + " HTTP/1.0\r\n\r\n").encode())
            subprocess.run(["python3", "-I", "/opt/antizapret-vless/current/feed.py"],
                           stdin=a, stdout=a, check=True, timeout=5)
            return b.recv(65536)
    assert json.loads(get().split(b"\r\n\r\n", 1)[1]) == first["az"]
    # Enable the optional listener on a populated installation. Existing links
    # and JSON must survive both transitions byte for byte.
    original = get().split(b"\r\n\r\n", 1)[1]
    switch = [ctl, "settings", "--xhttp-port"]
    fails(*switch, str(plan["port"]), "--plan")
    fails(*switch, "443", "--plan")
    fails(ctl, "subscriptions", "alice", "--xhttp")
    assert json.loads(run(*switch, "24443", "--plan"))["restart"]
    failure = invocation.parent / "fail-xhttp"
    failure.touch()
    fails(*switch, "24443", "--yes")
    failure.unlink()
    assert json.loads(run(ctl, "doctor"))["xhttp_port"] == 0
    assert not list(Path("/etc/systemd/system").glob("az-vless-xhttp.*"))
    login(first["vpn"], True)
    print("Failed XHTTP socket activation rolled back to working TCP Reality", flush=True)
    run(*switch, "24443", "--yes")
    assert json.loads(run(ctl, "doctor"))["xhttp_port"] == 24443
    run("systemd-analyze", "verify", *map(str, Path("/etc/systemd/system").glob("az-vless-*")))
    assert get().split(b"\r\n\r\n", 1)[1] == original
    before_export = invocation.read_text()
    run(ctl, "add", "dual", "--days", "1", "--quota", "0.001")
    plain = json.loads(run(ctl, "export", "dual"))
    dual = json.loads(run(ctl, "export", "dual", "--xhttp"))
    urls = json.loads(run(ctl, "subscriptions", "dual", "--xhttp"))
    assert set(urls) == {"happ", "v2rayng", "v2rayng-tun"}
    def key_for(url):
        return urlsplit(url).path.rsplit("/", 1)[1]
    key = key_for(urls["happ"])
    pair = key_for(json.loads(run(ctl, "subscriptions", "dual", "--xhttp", "--happ", "both"))["happ"])
    mobile, = json.loads(get(key).split(b"\r\n\r\n", 1)[1])
    assert mobile == json.loads(run(ctl, "export", "dual", "--android", "happ", "--xhttp"))
    assert len(json.loads(get(pair).split(b"\r\n\r\n", 1)[1])) == 2
    ng_links = [key_for(json.loads(run(ctl, "subscriptions", "dual", "--xhttp", "--v2rayng", scope))["v2rayng"])
                for scope in ("both", "vpn")]
    ng_pair, ng_vpn = [json.loads(get(k).split(b"\r\n\r\n", 1)[1]) for k in ng_links]
    assert ng_pair[1] == ng_vpn == dual["vpn"]
    page = key_for(json.loads(run(ctl, "subscriptions", "dual", "--page", "both"))["page"])
    assert b'"usage"' in get(page)
    assert ng_pair[0] == json.loads(get(key_for(urls["v2rayng"])).split(b"\r\n\r\n", 1)[1])
    login(mobile, True)
    login(plain["az"], True, download=True)
    run(ctl, "sync")
    login(dual["vpn"], True, download=True)
    run(ctl, "sync")
    assert b"404" in get(key) and b"404" in get(pair)
    assert all(b"404" in get(k) for k in ng_links)
    assert b"404" in get(page)
    login(plain["az"], False)
    login(dual["vpn"], False)
    run(ctl, "reset-quota", "dual")
    assert b"200 OK" in get(page)
    login(dual["vpn"], True)
    state_file = Path("/etc/antizapret-vless/state.json")
    expired = json.loads(state_file.read_text())
    expired["users"]["dual"]["expires"] = 1
    state_file.write_text(json.dumps(expired))
    run(ctl, "sync")
    assert b"404" in get(key)
    login(dual["vpn"], False)
    login(plain["az"], False)
    run(ctl, "renew", "dual", "7")
    assert b"200 OK" in get(key)
    login(dual["vpn"], True)
    login(plain["az"], True)
    run(ctl, "delete", "dual")
    login(plain["vpn"], False)
    login(dual["az"], False)
    assert b"404" in get(key) and invocation.read_text() == before_export
    login(first["az"], True)
    for exchange in sessions:
        exchange()
    tcp_urls = json.loads(run(ctl, "subscriptions", "alice"))
    x_urls = json.loads(run(ctl, "subscriptions", "alice", "--xhttp"))
    run(ctl, "settings", "--primary", "xhttp", "--yes")
    assert invocation.read_text() == before_export
    assert json.loads(run(ctl, "subscriptions", "alice")) == x_urls
    assert json.loads(run(ctl, "subscriptions", "alice", "--tcp")) == tcp_urls
    only = [*switch, str(plan["port"]), "--port", "0"]
    assert json.loads(run(*only, "--plan"))["confirm"]
    fails(*only)
    run(*only, "--yes")
    assert json.loads(run(ctl, "doctor"))["port"] == 0
    assert not list(Path("/etc/systemd/system").glob("az-vless-entry.*"))
    assert b"404" in get() and b"404" in get(key_for(tcp_urls["happ"]))
    fails(ctl, "subscriptions", "alice", "--vpn-only")
    fails(ctl, "export", "alice", "--tcp")
    x_profile, = json.loads(get(key_for(x_urls["happ"])).split(b"\r\n\r\n", 1)[1])
    assert x_profile["outbounds"][0]["settings"]["vnext"][0]["port"] == plan["port"]
    login(x_profile, True)
    run(ctl, "add", "xonly")
    login(json.loads(run(ctl, "export", "xonly"))["vpn"], True)
    run(ctl, "delete", "xonly")
    run(ctl, "settings", "--port", str(plan["port"]), "--xhttp-port", "24443", "--yes")
    assert json.loads(run(ctl, "subscriptions", "alice", "--tcp")) == tcp_urls
    login(first["az"], True)
    print("Primary, XHTTP-only migration, hot accounts and restoration OK", flush=True)
    run(*switch, "0", "--yes")
    assert not list(Path("/etc/systemd/system").glob("az-vless-xhttp.*"))
    assert get().split(b"\r\n\r\n", 1)[1] == original
    run(ctl, "doctor")
    before_export = invocation.read_text()
    print("XHTTP opt-in, shared TCP/XHTTP quota, renewal, removal and return to TCP only OK", flush=True)
    links = json.loads(run(ctl, "subscriptions", "alice"))
    def paths(links, title):
        links = links.copy()
        sb = urlsplit(links["singbox"])
        assert (sb.scheme, sb.netloc, unquote(sb.fragment)) == ("sing-box", "import-remote-profile", title)
        links["singbox"], = parse_qs(sb.query)["url"]
        assert links["singbox"].startswith("https://")
        for target in ("v2rayng", "v2rayng-tun"):
            assert unquote(urlsplit(links[target]).fragment) == title
        return {k: urlsplit(v).path.rsplit("/", 1)[1] for k, v in links.items()}
    keys = paths(links, "sub.example")
    assert set(keys) == {"happ", "v2rayng", "v2rayng-tun", "singbox"}
    assert len(set(keys.values()) | {token}) == 5
    def vpn_url():
        return json.loads(run(ctl, "subscriptions", "alice", "--vpn-only"))["vpn"]
    def vpn_key():
        return urlsplit(vpn_url()).path.rsplit("/", 1)[1]
    def vpn_uri(key):
        headers, body = get(key).split(b"\r\n\r\n", 1)
        assert b"200 OK" in headers and b"text/plain" in headers and b"no-store" in headers
        assert b"expire=" in headers and b"dns-from-json-enable" not in headers
        return base64.b64decode(body, validate=True).decode()
    only = vpn_key()
    assert only not in set(keys.values()) | {token}
    assert unquote(urlsplit(vpn_url()).fragment) == "sub.example · VPN"
    assert vpn_uri(only) == first["link"].split("#")[0] + "#VPN%20%28full%29"
    assert get(only, "HEAD").endswith(b"\r\n\r\n")
    sb_headers, sb_body = get(keys["singbox"]).split(b"\r\n\r\n", 1)
    assert b"application/json" in sb_headers and b"no-store" in sb_headers and b"expire=" in sb_headers
    assert json.loads(sb_body)["outbounds"][0]["tag"] == "AntiZapret"
    assert get(keys["singbox"], "HEAD").endswith(b"\r\n\r\n")
    head, body = get(keys["happ"]).split(b"\r\n\r\n", 1)
    assert b"200 OK" in head and b"no-store" in head and b"expire=" in head
    assert b"dns-from-json-enable: true" in head
    assert get(keys["happ"], "HEAD").endswith(b"\r\n\r\n")
    assert b"404" in get("happ-" + token)
    assert b"Profile-Title: sub.example\r\n" in head
    restricted, = json.loads(body)
    assert first["vpn"]["outbounds"][0]["settings"]["vnext"][0]["users"][0]["id"].encode() not in body
    both = json.loads(run(ctl, "subscriptions", "alice", "--happ", "both"))
    full_key = both["happ"].rsplit("/", 1)[1]
    assert full_key != keys["happ"]
    combined = get(full_key)
    assert b"Profile-Title: sub.example + VPN" in combined
    az, vpn = json.loads(combined.split(b"\r\n\r\n", 1)[1])
    assert restricted == az
    assert [az["remarks"], vpn["remarks"]] == ["AntiZapret", "VPN (full)"]
    run(ctl, "settings", "--happ-az-flag", "EE", "--happ-vpn-flag", "RU")
    flagged = json.loads(get(full_key).split(b"\r\n\r\n", 1)[1])
    assert unquote(urlsplit(vpn_uri(only)).fragment) == "🇷🇺 VPN (full)"
    assert parse_qs(urlsplit(vpn_uri(only)).query)["fp"] == ["firefox"]
    assert flagged == [dict(az, remarks="🇪🇪 AntiZapret"), dict(vpn, remarks="🇷🇺 VPN (full)")]
    assert json.loads(get(keys["happ"]).split(b"\r\n\r\n", 1)[1]) == flagged[:1]
    assert json.loads(run(ctl, "export", "alice", "--android", "happ"))["remarks"] == "🇪🇪 AntiZapret"
    run(ctl, "settings", "--happ-flag=-")
    assert get(full_key).split(b"\r\n\r\n", 1)[1] == combined.split(b"\r\n\r\n", 1)[1]
    assert invocation.read_text() == before_export
    title = "Мой VPN #1 + % & /"
    run(ctl, "settings", "--title", title, "--update-hours", "1")
    assert paths(json.loads(run(ctl, "subscriptions", "alice")), title) == keys
    assert vpn_key() == only and b"Profile-Update-Interval: 1\r\n" in get(only, "HEAD")
    sb_headers, updated = get(keys["singbox"]).split(b"\r\n\r\n", 1)
    assert updated == sb_body and b"Profile-Update-Interval: 1" in sb_headers
    assert b"Profile-Title: base64:" + base64.b64encode(title.encode()) in sb_headers
    for target in ("v2rayng", "v2rayng-tun"):
        headers, payload = get(keys[target]).split(b"\r\n\r\n", 1)
        assert b"Profile-Title: base64:" + base64.b64encode(title.encode()) in headers
        assert json.loads(payload)["remarks"] == "AntiZapret"
    renamed, same = get(keys["happ"]).split(b"\r\n\r\n", 1)
    assert b"Profile-Update-Interval: 1" in renamed
    assert b"Profile-Title: base64:" + base64.b64encode(title.encode()) in renamed and same == body
    assert b"Profile-Title: base64:" + base64.b64encode((title + " + VPN").encode()) in get(full_key, "HEAD")
    run(ctl, "settings", "--title", "", "--update-hours", "6")
    assert b"Profile-Title: sub.example" in get(keys["happ"])
    assert invocation.read_text() == before_export
    for mode, profile in (("az", az), ("vpn", vpn)):
        expected = copy.deepcopy(first[mode]["outbounds"][0])
        reality = expected["streamSettings"]["realitySettings"]
        assert reality["fingerprint"] == "chrome"
        reality["fingerprint"] = "firefox"
        assert profile["outbounds"][0] == expected
    for target in ("v2rayng", "v2rayng-tun"):
        assert json.loads(get(keys[target]).split(b"\r\n\r\n", 1)[1]) == json.loads(
            run(ctl, "export", "alice", "--android", target))
    login(az, True)
    login(vpn, True)
    for target, key in (("happ", full_key), ("v2rayng", keys["v2rayng"])):
        run(ctl, "transport", "alice", target + ":safari:on")
        profiles = json.loads(get(key).split(b"\r\n\r\n", 1)[1])
        for profile in profiles if isinstance(profiles, list) else [profiles]:
            stream = profile["outbounds"][0]["streamSettings"]
            assert stream["realitySettings"]["fingerprint"] == "safari"
            assert stream["sockopt"]["dialerProxy"] == "client-hello"
            login(profile, True)
        run(ctl, "transport", "alice", target + ":default")
    assert get(full_key).split(b"\r\n\r\n", 1)[1] == combined.split(b"\r\n\r\n", 1)[1]
    # One SOCKS CONNECT and repeated HTTP requests on that exact socket.
    # No HTTP client retries or reopening a connection after EOF.
    def continuity(profile):
        import http.client
        import ipaddress
        cfg = copy.deepcopy(profile)
        settings = json.loads(run(ctl, "settings"))
        backend = str(ipaddress.ip_network(settings["transit"])[2])
        cfg["outbounds"][0]["settings"]["vnext"][0].update(address=backend, port=14443)
        cfg["inbounds"][0]["port"] = 10812
        path = tmp / "persistent-client.json"
        path.write_text(json.dumps(cfg))
        with subprocess.Popen(["xray", "run", "-c", path], stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL) as proc:
            try:
                for _ in range(60):
                    try:
                        sock = socket.create_connection(("127.0.0.1", 10812), timeout=5)
                        break
                    except OSError:
                        time.sleep(.05)
                else:
                    raise AssertionError("Persistent client failed to start")
                with sock:
                    sock.sendall(bytes([5, 1, 0]))
                    assert sock.recv(2, socket.MSG_WAITALL) == bytes([5, 0])
                    sock.sendall(bytes([5, 1, 0, 1, 93, 184, 216, 34]) + (8080).to_bytes(2, "big"))
                    assert sock.recv(10, socket.MSG_WAITALL)[:4] == bytes([5, 0, 0, 1])

                    def exchange():
                        sock.sendall(b"GET /hold HTTP/1.1\r\nHost: lab.test\r\n\r\n")
                        reply = http.client.HTTPResponse(sock)
                        reply.begin()
                        assert reply.status == 200 and reply.read().decode() == str(ipaddress.ip_network(settings["vpn"])[2])
                        assert invocation.read_text() == before_export
                        for ping in sessions:
                            ping()

                    exchange()
                    from vless_bot_lab import confirm
                    # Install the real optional history writer only for this scenario.
                    writer = Path("/opt/antizapret-awg/awg_stats.py")
                    writer.parent.mkdir(exist_ok=True)
                    assert not writer.exists()
                    shutil.copyfile(root / "overlay/bin/awg_stats.py", writer)

                    def history():
                        run(ctl, "stats", "--record")
                        with sqlite3.connect(writer.parent / "stats.db") as db:
                            return dict(db.execute(
                                "SELECT mode, sum(up+down) FROM vless_daily JOIN vless_clients USING(identity) "
                                "WHERE name='Bob' GROUP BY mode"))

                    run(ctl, "add", "Bob", "--days", "1")

                    def bob():
                        return json.loads(run(ctl, "list", "--all"))["Bob"]

                    expiry = bob()["expires"]
                    confirm("renew", "Bob", "2")
                    assert bob()["expires"] == expiry + 2 * 86400
                    confirm("settls", "Bob:happ:safari:on")
                    assert bob()["transport"]["happ"] == ["safari", True]
                    exchange()
                    other = json.loads(run(ctl, "export", "Bob"))
                    login(other["az"], True)
                    login(other["vpn"], True)
                    old_url = urlsplit(other["subscription"]).path.split("/")[-1]
                    links = [old_url]
                    for args in ((), ("--happ", "both"), ("--vpn-only",)):
                        for url in json.loads(run(ctl, "subscriptions", "Bob", *args)).values():
                            if url.startswith("sing-box://"):
                                url, = parse_qs(urlsplit(url).query)["url"]
                            links.append(urlsplit(url).path.split("/")[-1])
                    saved = {key: get(key).split(b"\r\n\r\n", 1)[1] for key in set(links)}
                    assert len(saved) == 7
                    confirm("quota", "Bob", "0,001")
                    assert b"total=1073742" in get(old_url, "HEAD")
                    login(other["az"], True, download=True)
                    run(ctl, "sync")
                    partial = bob()
                    assert 600 * 1024 <= partial["down"] < partial["limit"] and not partial["exhausted"]
                    exchange()
                    login(other["vpn"], True, download=True)
                    run(ctl, "sync")
                    info = bob()
                    assert info["exhausted"] and info["down"] >= 1200 * 1024 and info["up"] > 0
                    recorded = history()
                    assert all(recorded[mode] >= 600 * 1024 for mode in ("az", "vpn"))
                    assert all(b"404" in get(key).splitlines()[0] for key in saved)
                    login(other["vpn"], False)
                    login(other["az"], False)
                    exchange()
                    confirm("renew", "Bob", "7")
                    assert bob()["expires"] == expiry + 9 * 86400 and bob()["exhausted"]
                    assert b"404" in get(old_url)
                    confirm("reset-quota", "Bob")
                    assert bob()["up"] == bob()["down"] == 0
                    assert history() == recorded
                    assert bob()["transport"]["happ"] == ["safari", True]
                    print("Quota reset retained both lifetime totals and personal TLS settings", flush=True)
                    for key, body in saved.items():
                        header, restored = get(key).split(b"\r\n\r\n", 1)
                        assert b"200 OK" in header and restored == body
                    login(other["az"], True)
                    login(other["vpn"], True)
                    confirm("quota", "Bob", "0")
                    assert not bob()["limit"]
                    print("Bot renewal, combined AZ/VPN quota, suspension and all seven original links OK", flush=True)
                    exchange()
                    run(ctl, "rotate", "Bob")
                    exchange()
                    run(ctl, "sync")
                    run(ctl, "delete", "Bob")
                    exchange()
                    login(other["vpn"], False)
                    login(other["az"], False)
                    assert first == json.loads(run(ctl, "export", "alice"))
                    run(ctl, "add", "temporary")
                    temp = json.loads(run(ctl, "export", "temporary"))
                    temp_key = urlsplit(temp["subscription"]).path.rsplit("/", 1)[1]
                    assert b"200 OK" in get(temp_key, "HEAD")
                    state = Path("/etc/antizapret-vless/state.json")
                    expired = json.loads(state.read_bytes())
                    expired["users"]["temporary"]["expires"] = 1
                    state.write_text(json.dumps(expired))
                    run(ctl, "sync")
                    assert "temporary" not in json.loads(run(ctl, "list"))
                    assert json.loads(run(ctl, "list", "--all"))["temporary"]["expired"]
                    assert b"404" in get(temp_key, "HEAD")
                    login(temp["az"], False)
                    login(temp["vpn"], False)
                    exchange()
                    confirm("renew", "temporary", "7")
                    until = json.loads(run(ctl, "list"))["temporary"]
                    assert 7 * 86400 - 60 < until - time.time() <= 7 * 86400
                    assert json.loads(run(ctl, "export", "temporary")) == temp
                    assert b"200 OK" in get(temp_key, "HEAD")
                    login(temp["az"], True)
                    login(temp["vpn"], True)
                    print("Expired client renewed through the bot with original credentials and URL", flush=True)
                    run(ctl, "delete", "temporary")
                    writer.unlink()
                    run(ctl, "doctor")
                    exchange()
            finally:
                proc.terminate()

    # The unprivileged Xray process cannot dial its own root-only management API.
    fails("ip", "netns", "exec", "az-vless", "setpriv", "--reuid=nobody", "--regid=nogroup",
          "--clear-groups", "python3", "-c", "import socket; socket.create_connection(('127.0.0.1',10085),1)")
    continuity(vpn)
    log = Path("/tmp/vl-xray-log").read_text()
    assert "email: alice@" not in log and "email: Bob@" not in log
    assert "accepted tcp:" not in log and "accepted udp:" not in log
    print("No access records in Xray output, traffic history and quotas verified", flush=True)
    print("Hot add, rotate, sync and delete preserved a single VLESS TCP stream and both routes", flush=True)

    backup = tmp / "backup.json"
    run(ctl, "backup", backup)
    assert backup.stat().st_mode & 0o777 == 0o600
    run(ctl, "rotate", "alice")
    assert b"404" in get()
    preview = subprocess.run([ctl, "restore", backup, "--plan"], capture_output=True, text=True, check=True)
    risk = json.loads(preview.stderr)
    assert risk["grant_or_restore"] == ["alice"] and "--accept-clients" in risk["warning"]
    assert token not in preview.stderr
    fails(ctl, "restore", backup)
    assert b"404" in get() and invocation.read_text() == before_export
    assert all(b"404" in get(key) for key in keys.values())
    assert b"404" in get(full_key)
    assert b"404" in get(only)
    current = json.loads(run(ctl, "subscriptions", "alice"))["happ"].rsplit("/", 1)[1]
    assert b"200 OK" in get(current)
    assert first["subscription"] != json.loads(run(ctl, "export", "alice"))["subscription"]
    run(ctl, "delete", "alice")
    assert b"404" in get(current)
    assert json.loads(run(ctl, "list")) == {}
    run(ctl, "restore", backup, "--plan")
    assert json.loads(run(ctl, "list")) == {}
    fails(ctl, "restore", backup)
    assert json.loads(run(ctl, "list")) == {}
    run(ctl, "restore", backup, "--accept-clients")
    run(ctl, "restore", backup)  # identical access needs no confirmation
    assert first == json.loads(run(ctl, "export", "alice"))
    assert b"200 OK" in get(token, "HEAD")
    print("Full restore also restores the former subscription token", flush=True)
    broken = json.loads(backup.read_text())
    broken["public"] = "B"*43
    bad = tmp / "bad.json"
    bad.write_text(json.dumps(broken))
    fails(ctl, "restore", bad)
    assert first == json.loads(run(ctl, "export", "alice"))
    ns = ["ip", "netns", "exec", "az-vless"]
    run(*ns, "ip", "route", "del", "default")
    fails(ctl, "doctor")
    run(ctl, "sync")
    run(ctl, "doctor")
    assert run(*ns, "ip", "route", "show", "default").strip()
    print("Rejected mismatched Reality keys and repaired missing route", flush=True)

    # Recreate the upstream mapping table as during a rules reload. VLESS must
    # fail closed during the gap and recover without editing the upstream table.
    mapping = run("nft", "list", "table", "ip", "antizapret")
    run("nft", "delete", "table", "ip", "antizapret")
    fails(ctl, "sync")
    assert not Path("/tmp/vl-units/pid").exists()
    subprocess.run(["nft", "-f", "-"], input=mapping, text=True, check=True)
    run(ctl, "sync")
    run(ctl, "doctor", "--domain", "blocked.test", "--probe-port", "8080")
    fails(ctl, "doctor", "--domain", "direct.test", "--probe-port", "8080")
    assert run("nft", "list", "table", "ip", "antizapret") == mapping
    login(first["az"], True)
    login(first["vpn"], True)
    print("Recovered after upstream mapping reload", flush=True)

    # Interrupt the real writer after only one of the two credentials is removed.
    run(ctl, "add", "control")
    control = json.loads(run(ctl, "export", "control"))["vpn"]
    login(first["vpn"], True)
    previous = invocation.read_text()
    crash = """
import os, sys, signal
sys.path.insert(0, '/opt/antizapret-vless/current')
import manage as m
def partial(server):
    m.api("rmu", "-tag=clients", "--", "alice@az")
    os.kill(os.getpid(), signal.SIGKILL)
m.reconcile = partial
m.main(m.parser().parse_args(['delete', 'alice']))
"""
    assert subprocess.run(["python3", "-c", crash]).returncode == -9
    assert Path("/etc/antizapret-vless/pending.json").exists()
    assert Path("/tmp/vl-units/pid").exists()
    fails(ctl, "doctor")
    run(ctl, "sync")
    assert invocation.read_text() == previous
    run(ctl, "doctor")
    assert set(json.loads(run(ctl, "list"))) == {"control"}
    login(control, True)
    login(first["vpn"], False)
    print("SIGKILL recovery rejected the revoked UUID and accepted the control UUID", flush=True)
    run(ctl, "restore", backup, "--accept-clients")
    src.write_text(src.read_text() + ", 93.184.216.35/32")
    run(ctl, "sync")
    assert "93.184.216.35/32" in run(ctl, "export", "alice")
    original = json.loads(run(ctl, "export", "alice"))
    before = invocation.read_text()
    preview = json.loads(run(ctl, "settings", "--port", "28443", "--plan"))
    assert preview["restart"] and preview["confirm"] and plan["port"] in preview["old_ports"]
    fails(ctl, "settings", "--port", "28443")
    assert invocation.read_text() == before
    run(ctl, "settings", "--fingerprint", "firefox", "--happ-fingerprint", "chrome", "--sniffing", "off")
    assert original == json.loads(run(ctl, "export", "alice"))
    run(ctl, "add", "custom")
    custom = json.loads(run(ctl, "export", "custom"))
    assert "fp=chrome" in custom["link"]
    assert custom["az"]["outbounds"][0]["streamSettings"]["realitySettings"]["fingerprint"] == "firefox"
    for mode in ("az", "vpn"):
        assert custom[mode]["inbounds"][0]["sniffing"] == {"enabled": False}
    for setting in ("off", "route", "on", "auto"):
        run(ctl, "settings", "--sniffing", setting, "--existing", "--yes")
        mobile = json.loads(run(ctl, "export", "custom", "--android", "happ"))
        login(mobile, True, "blocked.test")
    run(ctl, "delete", "custom")
    assert invocation.read_text() == before
    run(ctl, "settings", "--sid-days", "30", "--yes")
    before = invocation.read_text()
    run(ctl, "settings", "--rotate-sid", "--yes")
    rotated = json.loads(run(ctl, "export", "alice"))
    assert original["subscription"] == rotated["subscription"] and original["link"] != rotated["link"]
    state_file = Path("/etc/antizapret-vless/state.json")
    state_data = json.loads(state_file.read_text())
    state_data["sid_due"] = 1
    state_file.write_text(json.dumps(state_data))
    run(ctl, "sync")
    latest = json.loads(run(ctl, "export", "alice"))
    assert latest["link"] != rotated["link"] and invocation.read_text() == before
    for profile in (original, rotated, latest):
        login(profile["vpn"], True)
    run(ctl, "settings", "--sid-days", "0")
    run(ctl, "settings", "--retire", "ids", "--yes")
    login(original["vpn"], False)
    login(latest["vpn"], True)
    print("Profile defaults, Android sniffing, manual and scheduled Short ID rotation and retirement OK", flush=True)
    run(ctl, "settings", "--port", "28443", "--yes")
    entry = Path("/etc/systemd/system/az-vless-entry.socket").read_text()
    assert "ListenStream=0.0.0.0:28443" in entry and f"ListenStream=0.0.0.0:{plan['port']}" in entry
    assert ":28443?" in run(ctl, "export", "alice")
    # Exercise the real socket proxy with both ListenStream descriptors.
    import ipaddress
    backend = str(ipaddress.ip_network(plan["transit"])[2])
    with subprocess.Popen(["systemd-socket-activate", "-l", f"93.184.216.1:{plan['port']}",
                           "-l", "93.184.216.1:28443", "/usr/lib/systemd/systemd-socket-proxyd",
                           backend + ":14443"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as proxy:
        try:
            time.sleep(.3)
            login(latest["vpn"], True, public_port=plan["port"])
            login(latest["vpn"], True, public_port=28443)
            # The advertised entry, subscription host and observed WAN source
            # can all differ. Model an existing provider SNAT in the lab only.
            outgoing = "93.184.216.2"
            nat = ["iptables", "-t", "nat"]
            rule = ["POSTROUTING", "-s", vless_warp.SOURCE, "-o", "outside",
                    "-j", "SNAT", "--to-source", outgoing]
            run("ip", "addr", "add", outgoing + "/32", "dev", "outside")
            try:
                run(*nat, "-I", *rule)
                try:
                    current = json.loads(run(ctl, "export", "alice"))
                    assert current["subscription"].startswith("https://sub.example/az/")

                    def public_login(profile, target=None, source=outgoing):
                        endpoint = profile["outbounds"][0]["settings"]["vnext"][0]
                        assert endpoint["address"] == "vpn.example" and endpoint["port"] == 28443
                        login(profile, True, target, source, public_port=endpoint["port"])

                    for mode in ("az", "vpn"):
                        public_login(current[mode])
                    for exchange in sessions:
                        exchange()
                    vless_warp.exercise(run, fails, ctl, public_login, current, sessions)
                    assert current == json.loads(run(ctl, "export", "alice"))
                    for mode in ("az", "vpn"):
                        public_login(current[mode])
                finally:
                    run(*nat, "-D", *rule)
            finally:
                run("ip", "addr", "del", outgoing + "/32", "dev", "outside")
            print("Separate entry, subscription host and SNAT exit for AZ and VPN, AWG intact", flush=True)
        finally:
            proxy.terminate()
    print("Both retained and new TCP ports accepted the existing VPN profile", flush=True)
    run(ctl, "settings", "--retire", "ports", "--yes")
    assert Path("/etc/systemd/system/az-vless-entry.socket").read_text().count("ListenStream=") == 1
    # Simulate an installation where the original URL HMAC used the REALITY key.
    state_data = json.loads(state_file.read_text())
    state_data.pop("subscription_key")
    state_file.write_text(json.dumps(state_data))
    run(ctl, "sync")
    def urls():
        return [json.loads(run(ctl, "subscriptions", "alice", "--happ", scope)) for scope in ("az", "both")]
    old_links = urls()
    old_vpn_key = vpn_key()
    old_profile = json.loads(run(ctl, "export", "alice"))
    before = state_file.read_bytes()
    assert json.loads(run(ctl, "settings", "--rotate-keys", "--plan"))["restart"]
    fails(ctl, "settings", "--rotate-keys")
    fails(ctl, "settings", "--key-days", "7")
    assert state_file.read_bytes() == before
    run(ctl, "settings", "--rotate-keys", "--yes")
    assert urls() == old_links
    assert state_data["private"] not in state_file.read_text()
    login(old_profile["vpn"], False)
    manual = json.loads(run(ctl, "export", "alice"))
    login(manual["vpn"], True)
    assert manual["subscription"] == old_profile["subscription"]
    run(ctl, "settings", "--key-days", "7", "--yes")
    state_data = json.loads(state_file.read_text())
    state_data["key_due"] = 1
    state_file.write_text(json.dumps(state_data))
    run(ctl, "sync")
    run(ctl, "settings", "--key-days", "0")
    assert urls() == old_links
    login(manual["vpn"], False)
    combined_key = old_links[1]["happ"].rsplit("/", 1)[1]
    renewed = json.loads(get(combined_key).split(b"\r\n\r\n", 1)[1])
    assert vpn_key() == old_vpn_key
    assert vpn_uri(old_vpn_key).split("#")[0] == json.loads(run(ctl, "export", "alice"))["link"].split("#")[0]
    login(renewed[1], True)
    run(ctl, "rotate", "alice")
    assert b"404" in get(combined_key) and urls() != old_links
    assert b"404" in get(old_vpn_key) and vpn_key() != old_vpn_key
    print("Manual and automatic REALITY rotation retained legacy URLs; token revocation still works", flush=True)
    upgrade = tmp / "upgrade"
    shutil.copytree(root / "vless", upgrade)
    module = upgrade / "network.py"
    source_code = module.read_text()
    marker = 'comment "updated-guard"'
    module.write_text(source_code.replace('iifname "{DEV}" drop', 'iifname "{DEV}" drop ' + marker))
    run("python3", str(upgrade / "manage.py"), "update", *args)
    assert marker in run("nft", "list", "table", "inet", "azvl")
    module.write_text(source_code.replace('iifname "{DEV}" drop', 'invalid-test-rule'))
    fails("python3", str(upgrade / "manage.py"), "update", *args)
    assert marker in run("nft", "list", "table", "inet", "azvl")
    run(ctl, "doctor")
    run("bash", str(root / "install.sh"), "--vless-update", *args)
    assert marker not in run("nft", "list", "table", "inet", "azvl")
    print("Live firewall update and rollback verified", flush=True)
    run(ctl, "doctor")
    run("nft", "delete", "table", "inet", "azvl")
    run(ctl, "sync")
    run(ctl, "doctor")
    run(ctl, "remove")
    assert not Path(ctl).exists() and not any(n.present())
    if os.getenv("AZ_LEGACY_DIR"):
        legacy = Path(os.environ["AZ_LEGACY_DIR"])
        old = json.loads(backup.read_text())
        old.pop("transit", None)
        old_backup = tmp / "legacy.json"
        old_backup.write_text(json.dumps(old))
        legacy_restore = ["bash", str(legacy / "install.sh"), "--vless", "--restore", old_backup, *args]
        if vless_warp.CUSTOM:
            # Removal retains state. Use the same restore path as the migration
            # below so e032ef6 reaches its check for the two supported /15 pools.
            result = subprocess.run([*legacy_restore, "--plan"], capture_output=True, text=True)
            assert result.returncode and "Нужен штатный nft mapping_hook" in result.stderr, result.stderr
            assert not Path(ctl).exists() and not any(n.present())
            for exchange in sessions:
                exchange()
            print("Legacy installer rejected unsupported custom pool without disturbing AWG", flush=True)
        else:
            run(*legacy_restore)
            previous = json.loads(run(ctl, "export", "alice"))
            run("bash", str(root / "install.sh"), "--vless-update", *args)
            run(ctl, "doctor")
            current = json.loads(run(ctl, "export", "alice"))
            # The standalone URI now follows the Happ fingerprint. Stored
            # JSON profiles, credentials and endpoints remain compatible.
            assert "fp=chrome" in previous["link"] and "fp=firefox" in current["link"]
            current["link"] = current["link"].replace("fp=firefox", "fp=chrome")
            server = current["az"]["dns"]["servers"][0]
            assert server["timeoutMs"] == 10000
            current["az"]["dns"]["servers"] = [server["address"]]
            # The legacy full profile predates the v2rayNG import fields.
            # Require their exact values before comparing all remaining data.
            assert current["vpn"].pop("remarks") == "VPN (full)"
            assert current["vpn"].pop("routing") == {"rules": []}
            assert previous == current
            login(previous["vpn"], True)
            run(ctl, "remove")
            print("Pre-transit alpha upgraded without changing credentials", flush=True)
    run(*install, "--restore", backup, "--accept-clients", *args)
    run(ctl, "doctor")
    # The live route list gained a /32 after the backup. Compare against
    # the export with that route, then connect with the older saved profiles.
    assert original == json.loads(run(ctl, "export", "alice"))
    for mode in ("az", "vpn"):
        login(first[mode], True)
    state = Path("/etc/antizapret-vless/state.json")
    saved_state = state.read_bytes()
    state.write_text("{")
    fails(ctl, "sync")
    assert not Path("/tmp/vl-units/pid").exists()
    expired = json.loads(saved_state)
    expired["users"]["alice"]["expires"] = 1
    state.write_text(json.dumps(expired))
    run(ctl, "sync")
    assert json.loads(run(ctl, "list")) == {}
    run(ctl, "restore", backup, "--active-only")
    assert json.loads(run(ctl, "list")) == {}
    print("Unreadable state closes access; expired user stays revoked on restricted restore", flush=True)
    run(ctl, "remove")
    assert not any(n.present())
    print("Installed CLI, backup, rotation, update, recovery and removal OK (simulated systemctl)")
