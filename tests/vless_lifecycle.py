"""Exercise installed CLI and real namespace/Xray in vless_lab's disposable container.
Only the service manager is simulated. No host mounts are writable.
"""
import hashlib
import json
import os
from pathlib import Path
import subprocess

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
    fi
    touch "$dir/$1"
}
op=$1
shift
case "$op" in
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


def exercise(tmp, ips):
    import network as n
    if not Path("/.dockerenv").exists() or os.getenv("AZ_DISPOSABLE_LAB") != "1":
        raise RuntimeError("Only in vless_lab")
    assert not Path("/etc/antizapret-vless").exists()
    root = Path(__file__).resolve().parents[1]
    src = Path("/etc/wireguard/ips")
    src.parent.mkdir(exist_ok=True)
    src.write_text(ips.read_text())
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

    run(*install, *opts, "--plan")
    assert not Path(ctl).exists()
    run(*install, *opts, *args)
    run("systemd-analyze", "verify", *map(str, Path("/etc/systemd/system").glob("az-vless-*")))
    run(ctl, "add", "alice", "--days", "1")
    run(ctl, "doctor")
    first = json.loads(run(ctl, "export", "alice"))
    token = first["subscription"].rsplit("/", 1)[1]
    import socket
    def get():
        a, b = socket.socketpair()
        with a, b:
            b.sendall(("GET /" + token + " HTTP/1.0\r\n\r\n").encode())
            subprocess.run(["python3", "-I", "/opt/antizapret-vless/current/feed.py"],
                           stdin=a, stdout=a, check=True, timeout=5)
            return b.recv(65536)
    assert json.loads(get().split(b"\r\n\r\n", 1)[1]) == first["az"]
    backup = tmp / "backup.json"
    run(ctl, "backup", backup)
    assert backup.stat().st_mode & 0o777 == 0o600
    run(ctl, "rotate", "alice")
    assert b"404" in get()
    assert first["subscription"] != json.loads(run(ctl, "export", "alice"))["subscription"]
    run(ctl, "delete", "alice")
    assert json.loads(run(ctl, "list")) == {}
    run(ctl, "restore", backup)
    assert first == json.loads(run(ctl, "export", "alice"))
    src.write_text(src.read_text() + ", 93.184.216.35/32")
    run(ctl, "sync")
    assert "93.184.216.35/32" in run(ctl, "export", "alice")
    run(ctl, "settings", "--port", "28443")
    assert ":28443?" in run(ctl, "export", "alice")
    run("bash", str(root / "install.sh"), "--vless-update", *args)
    run(ctl, "doctor")
    run("nft", "delete", "table", "inet", "azvl")
    run(ctl, "sync")
    run(ctl, "doctor")
    run(ctl, "remove")
    assert not Path(ctl).exists() and not any(n.present())
    run(*install, "--restore", backup, *args)
    run(ctl, "doctor")
    run(ctl, "remove")
    assert not any(n.present())
    print("Installed CLI, backup, rotation, update, recovery and removal OK (simulated systemctl)")
