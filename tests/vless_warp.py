"""Called only by the offline lifecycle lab. Two exits serve the same IPv4.
Real netfilter marking, policy routing and SNAT. A veth models the WARP link.
"""
from contextlib import contextmanager
import json
import os
import subprocess
import time
from pathlib import Path


# Reverse the usual AZ/VPN order and use smaller pools in the second run.
CUSTOM = os.getenv("AZ_TEST_CUSTOM_POOLS") == "1"
SOURCE = "10.74.0.0/17" if CUSTOM else "10.28.0.0/15"
AZ = "10.74.0.0/18" if CUSTOM else "10.29.0.0/16"
BUSY = "10.74.63.1" if CUSTOM else "10.29.240.1"
EXPECTED = "10.74.62.0/24" if CUSTOM else "10.29.239.0/24"


def nft(text):
    subprocess.run(["nft", "-f", "-"], input=text, text=True, check=True)


@contextmanager
def legacy_mapping(run, on_mixed=None):
    saved = run("nft", "list", "table", "ip", "antizapret")
    match = ["PREROUTING", "-s", SOURCE, "-d", "198.18.0.0/15", "-j"]
    tables = (("nat", "ANTIZAPRET-MAPPING"), ("mangle", "ANTIZAPRET-WARP"))
    for table, chain in tables:
        run("iptables", "-t", table, "-N", chain)
        run("iptables", "-t", table, "-A", *match, chain)
    if on_mixed:
        on_mixed()
    run("nft", "delete", "table", "ip", "antizapret")
    try:
        yield
    finally:
        for table, chain in tables:
            run("iptables", "-t", table, "-D", *match, chain)
            run("iptables", "-t", table, "-F", chain)
            run("iptables", "-t", table, "-X", chain)
        nft(saved)


def exercise(run, fails, ctl, login, profiles, sessions):
    real = "93.184.216.34"
    dev = "warp-antizapret"
    other = ["ip", "netns", "exec", "warp-test"]
    nat = ["iptables", "-t", "nat"]
    mangle = ["iptables", "-t", "mangle"]
    saved = run("nft", "list", "table", "ip", "antizapret")

    run("ip", "netns", "add", "warp-test")
    run("ip", "link", "add", dev, "type", "veth", "peer", "name", "eth0", "netns", "warp-test")
    run("ip", "addr", "add", "172.16.0.2/30", "dev", dev)
    run("ip", "link", "set", dev, "up")
    run(*other, "ip", "link", "set", "lo", "up")
    run(*other, "ip", "addr", "add", "172.16.0.1/30", "dev", "eth0")
    run(*other, "ip", "link", "set", "eth0", "up")
    run(*other, "ip", "addr", "add", real + "/32", "dev", "lo")
    route = ["default", "via", "172.16.0.1", "dev", dev, "table", "13335"]
    policy = ["from", AZ, "fwmark", "2", "lookup", "13335", "priority", "10000"]
    snat = ["POSTROUTING", "-s", AZ, "-o", dev, "-m", "mark", "--mark", "0x2",
            "-j", "SNAT", "--to-source", "172.16.0.2"]
    run("ip", "route", "add", *route)
    run("ip", "rule", "add", *policy)
    run(*nat, "-A", *snat)
    server = """
import socketserver
class Echo(socketserver.BaseRequestHandler):
    def handle(self):
        if self.request.recv(4096):
            self.request.sendall(b'HTTP/1.0 200 OK\\r\\n\\r\\n' + self.client_address[0].encode())
socketserver.ThreadingTCPServer(('93.184.216.34',8080),Echo).serve_forever()
"""

    def check(backend, hook):
        before = Path("/tmp/vl-units/invocation").read_text()
        run(ctl, "sync")
        result = json.loads(run(ctl, "doctor", "--domain", "warp.test", "--probe-port", "8080",
                                "--require-warp-route", "az"))
        assert result["backend"] == backend and hook in result["warp"]["hooks"], result
        p, = result["warp"]["policies"]
        assert p["mode"] == "az" and p["default_devices"] == p["snat_devices"] == [dev], p
        assert int(p["mark"], 0) == 2 and p["route_and_nat"], p
        fails(ctl, "doctor", "--require-warp-route", "vpn")
        login(profiles["az"], True, "warp.test", "172.16.0.2")
        mobile = json.loads(run(ctl, "export", "alice", "--android", "happ"))
        login(mobile, True, "warp.test", "172.16.0.2")
        login(profiles["az"], True)
        login(profiles["vpn"], True)
        for exchange in sessions:
            exchange()
        assert Path("/tmp/vl-units/invocation").read_text() == before
        # A missing WARP default is visible without installing a substitute.
        run("ip", "route", "del", *route)
        missing = json.loads(run(ctl, "doctor"))["warp"]["policies"][0]
        assert not missing["default_devices"] and not missing["route_and_nat"]
        fails(ctl, "doctor", "--require-warp-route", "az")
        run("ip", "route", "add", *route)
        print(backend, "marked AZ via WARP SNAT, ordinary AZ and VPN via WAN, AWG intact", flush=True)

    with subprocess.Popen(other + ["python3", "-c", server]) as echo:
        try:
            for _ in range(60):
                if ":8080 " in run(*other, "ss", "-lnt"):
                    break
                time.sleep(.05)
            else:
                raise AssertionError("WARP echo not listening")
            with legacy_mapping(run, lambda: fails(ctl, "doctor")):
                run(ctl, "sync")  # empty dynamic chains are legitimate
                assert json.loads(run(ctl, "doctor"))["backend"] == "iptables-chain"
                fails(ctl, "doctor", "--domain", "warp.test", "--probe-port", "8080")
                mark = ["ANTIZAPRET-WARP", "-d", "198.18.0.10", "-j", "MARK", "--set-mark", "0x2"]
                run(*mangle, "-A", *mark)
                for last in ("7", "10"):
                    run(*nat, "-A", "ANTIZAPRET-MAPPING", "-d", "198.18.0." + last, "-j", "DNAT",
                        "--to-destination", real)
                check("iptables-chain", "ANTIZAPRET-WARP")
                run(*mangle, "-D", *mark)
                login(profiles["az"], True, "warp.test")
            nft("""
add element ip antizapret mapping { 198.18.0.10 : 93.184.216.34 }
add set ip antizapret warp { type ipv4_addr; }
add element ip antizapret warp { 198.18.0.10 }
add chain ip antizapret warp_hook { type filter hook prerouting priority -150; }
add rule ip antizapret warp_hook ip saddr AZ_POOL ip daddr 198.18.0.0/15 ip daddr @warp meta mark set 0x2
""".replace("AZ_POOL", AZ))
            check("nft-map", "warp_hook")
            run("nft", "delete", "table", "ip", "antizapret")
            nft(saved)
        finally:
            echo.terminate()
    run(*nat, "-D", *snat)
    run("ip", "rule", "del", *policy)
    run("ip", "netns", "del", "warp-test")
