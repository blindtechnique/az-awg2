"""Exercise installed CLI and real namespace/Xray in vless_lab's disposable container.
Only the service manager is simulated. No host mounts are writable.
"""
import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import shutil
import socket
import time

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
        hosts.write("\n93.184.216.34 lab.test\n")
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

    def login(profile, allowed, target=None, expected_source=None):
        cfg = json.loads(json.dumps(profile))
        settings = json.loads(run(ctl, "settings"))
        import ipaddress
        backend = str(ipaddress.ip_network(settings["transit"])[2])
        cfg["outbounds"][0]["settings"]["vnext"][0].update(address=backend, port=14443)
        mode = "az" if "routing" in cfg else "vpn"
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
                                           f"http://{target}:8080/"], capture_output=True)
                if proc.poll() is not None or (response.returncode == 0) != allowed:
                    for log_path in (tmp / "client-test.log", Path("/tmp/vl-xray-log")):
                        print(log_path.read_text()[-2400:], flush=True)
                    raise AssertionError(response.stderr)
                if allowed:
                    assert response.stdout.decode().strip() == expected_source
            finally:
                proc.terminate()

    import vless_warp
    with vless_warp.legacy_mapping(run):
        plan = json.loads(run(*install, *opts, "--plan"))
        assert plan["backend"] == "iptables-chain" and not Path(ctl).exists()
        run(*install, *opts, *args)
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
    links = json.loads(run(ctl, "subscriptions", "alice"))
    keys = {k: v.rsplit("/", 1)[1] for k, v in links.items()}
    assert set(keys) == {"happ", "v2rayng", "v2rayng-tun"}
    head, body = get(keys["happ"]).split(b"\r\n\r\n", 1)
    assert b"200 OK" in head and b"no-store" in head and b"expire=" in head
    assert b"dns-from-json-enable: true" in head
    assert get(keys["happ"], "HEAD").endswith(b"\r\n\r\n")
    assert b"404" in get("happ-" + token)
    assert b"Profile-Title: AntiZapret\r\n" in head
    restricted, = json.loads(body)
    assert first["vpn"]["outbounds"][0]["settings"]["vnext"][0]["users"][0]["id"].encode() not in body
    both = json.loads(run(ctl, "subscriptions", "alice", "--happ", "both"))
    full_key = both["happ"].rsplit("/", 1)[1]
    assert full_key != keys["happ"]
    combined = get(full_key)
    assert b"Profile-Title: AntiZapret + VPN" in combined
    az, vpn = json.loads(combined.split(b"\r\n\r\n", 1)[1])
    assert restricted == az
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
                    run(ctl, "add", "Bob")
                    exchange()
                    other = json.loads(run(ctl, "export", "Bob"))
                    login(other["az"], True)
                    login(other["vpn"], True)
                    run(ctl, "rotate", "Bob")
                    exchange()
                    run(ctl, "sync")
                    run(ctl, "delete", "Bob")
                    exchange()
                    login(other["vpn"], False)
                    login(other["az"], False)
                    assert first == json.loads(run(ctl, "export", "alice"))
                    run(ctl, "add", "temporary")
                    state = Path("/etc/antizapret-vless/state.json")
                    expired = json.loads(state.read_bytes())
                    expired["users"]["temporary"]["expires"] = 1
                    state.write_text(json.dumps(expired))
                    run(ctl, "sync")
                    assert "temporary" not in json.loads(run(ctl, "list"))
                    run(ctl, "doctor")
                    exchange()
            finally:
                proc.terminate()

    # The unprivileged Xray process cannot dial its own root-only management API.
    fails("ip", "netns", "exec", "az-vless", "setpriv", "--reuid=nobody", "--regid=nogroup",
          "--clear-groups", "python3", "-c", "import socket; socket.create_connection(('127.0.0.1',10085),1)")
    continuity(vpn)
    print("Hot add, rotate, sync and delete preserved a single VLESS TCP stream and both routes", flush=True)

    backup = tmp / "backup.json"
    run(ctl, "backup", backup)
    assert backup.stat().st_mode & 0o777 == 0o600
    run(ctl, "rotate", "alice")
    assert b"404" in get()
    assert all(b"404" in get(key) for key in keys.values())
    assert b"404" in get(full_key)
    current = json.loads(run(ctl, "subscriptions", "alice"))["happ"].rsplit("/", 1)[1]
    assert b"200 OK" in get(current)
    assert first["subscription"] != json.loads(run(ctl, "export", "alice"))["subscription"]
    run(ctl, "delete", "alice")
    assert b"404" in get(current)
    assert json.loads(run(ctl, "list")) == {}
    run(ctl, "restore", backup, "--plan")
    assert json.loads(run(ctl, "list")) == {}
    run(ctl, "restore", backup)
    assert first == json.loads(run(ctl, "export", "alice"))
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

    vless_warp.exercise(run, fails, ctl, login, first, sessions)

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
    run(ctl, "restore", backup)
    src.write_text(src.read_text() + ", 93.184.216.35/32")
    run(ctl, "sync")
    assert "93.184.216.35/32" in run(ctl, "export", "alice")
    run(ctl, "settings", "--port", "28443")
    assert ":28443?" in run(ctl, "export", "alice")
    upgrade = tmp / "upgrade"
    shutil.copytree(root / "vless", upgrade)
    module = upgrade / "network.py"
    original = module.read_text()
    marker = 'comment "updated-guard"'
    module.write_text(original.replace('iifname "{DEV}" drop', 'iifname "{DEV}" drop ' + marker))
    run("python3", str(upgrade / "manage.py"), "update", *args)
    assert marker in run("nft", "list", "table", "inet", "azvl")
    module.write_text(original.replace('iifname "{DEV}" drop', 'invalid-test-rule'))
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
        run("bash", str(legacy / "install.sh"), "--vless", "--restore", old_backup, *args)
        previous = json.loads(run(ctl, "export", "alice"))
        run("bash", str(root / "install.sh"), "--vless-update", *args)
        run(ctl, "doctor")
        current = json.loads(run(ctl, "export", "alice"))
        # Only the client DNS deadline changes during this migration.
        server = current["az"]["dns"]["servers"][0]
        assert server["timeoutMs"] == 10000
        current["az"]["dns"]["servers"] = [server["address"]]
        assert previous == current
        login(previous["vpn"], True)
        run(ctl, "remove")
        print("Pre-transit alpha upgraded without changing credentials", flush=True)
    run(*install, "--restore", backup, *args)
    run(ctl, "doctor")
    state = Path("/etc/antizapret-vless/state.json")
    original = state.read_bytes()
    state.write_text("{")
    fails(ctl, "sync")
    assert not Path("/tmp/vl-units/pid").exists()
    expired = json.loads(original)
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
