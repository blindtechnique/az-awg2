"""Called only by the offline lifecycle lab. Two exits serve the same IPv4.
Real netfilter marking, policy routing and SNAT. A veth models the WARP link.
"""
from contextlib import ExitStack, contextmanager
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

# Both exits must serve the same REALITY target when VPN policy also
# selects the server's own connection to lab.test on TCP 443.
TLS_SITE = """
import ssl, socketserver
ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
ctx.load_cert_chain('cert','key')
ctx.set_alpn_protocols(['h2','http/1.1'])
class TLS(socketserver.BaseRequestHandler):
    def handle(self):
        try:
            with ctx.wrap_socket(self.request,server_side=True) as s:
                s.settimeout(3)
                s.recv(4096)
        except OSError:
            pass
socketserver.ThreadingTCPServer(('0.0.0.0',443),TLS).serve_forever()
"""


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
        login(profiles["az"], "warp.test", "172.16.0.2")
        mobile = json.loads(run(ctl, "export", "alice", "--android", "happ"))
        login(mobile, "warp.test", "172.16.0.2")
        login(profiles["az"])
        login(profiles["vpn"])
        for exchange in sessions:
            exchange()
        assert Path("/tmp/vl-units/invocation").read_text() == before
        # A missing WARP default is visible without installing a substitute.
        run("ip", "route", "del", *route)
        missing = json.loads(run(ctl, "doctor"))["warp"]["policies"][0]
        assert not missing["default_devices"] and not missing["route_and_nat"]
        fails(ctl, "doctor", "--require-warp-route", "az")
        # A failed diagnostic does not enforce routing. Observe a fresh request
        # on the ordinary uplink, then verify the original path after recovery.
        login(profiles["az"], "warp.test")
        login(profiles["vpn"])
        for exchange in sessions:
            exchange()
        run("ip", "route", "add", *route)
        login(profiles["az"], "warp.test", "172.16.0.2")
        assert Path("/tmp/vl-units/invocation").read_text() == before
        print(backend, "AZ WARP route removed: WAN fallback confirmed, restored: WARP", flush=True)
        print(backend, "marked AZ via WARP SNAT, ordinary AZ and VPN via WAN, AWG intact", flush=True)

    def check_vpn_policy():
        # Model a second independent policy on the same test uplink. Only
        # packets from the discovered VPN pool to the echo site get mark 4.
        vpn = json.loads(run(ctl, "doctor"))["pools"]["vpn"]
        default = ["default", "via", "172.16.0.1", "dev", dev, "table", "13336"]
        rule = ["from", vpn, "fwmark", "4", "lookup", "13336", "priority", "10001"]
        mark = ["PREROUTING", "-s", vpn, "-d", real, "-j", "MARK", "--set-mark", "4"]
        masq = ["POSTROUTING", "-s", vpn, "-o", dev, "-m", "mark", "--mark", "4",
                "-j", "MASQUERADE"]
        with ExitStack() as cleanup:
            for kind, args in (("route", default), ("rule", rule)):
                run("ip", kind, "add", *args)
                cleanup.callback(run, "ip", kind, "del", *args)
            for table, args in ((nat, masq), (mangle, mark)):
                run(*table, "-A", *args)
                cleanup.callback(run, *table, "-D", *args)
            report = json.loads(run(ctl, "doctor", "--require-warp-route", "vpn"))
            assert {(p["mode"], p["lookup_table"], p["route_and_nat"])
                    for p in report["warp"]["policies"]} == {
                        ("az", "13335", True), ("vpn", "13336", True)}
            # Route and NAT alone cannot prove that REALITY can reach its target.
            probe = ["ip", "netns", "exec", "az-vless", "python3", "-c",
                     "import socket; socket.create_connection(('93.184.216.34',443),2).close()"]
            fails(*probe)
            tls = cleanup.enter_context(subprocess.Popen(other + ["python3", "-c", TLS_SITE]))
            cleanup.callback(tls.terminate)
            for _ in range(60):
                if ":443 " in run(*other, "ss", "-lnt"):
                    break
                time.sleep(.05)
            run(*probe)
            login(profiles["vpn"], source="172.16.0.2")
            run("ip", "route", "del", *default)
            try:
                fails(ctl, "doctor", "--require-warp-route", "vpn")
                login(profiles["vpn"])
                login(profiles["az"], "warp.test", "172.16.0.2")
            finally:
                run("ip", "route", "add", *default)
            login(profiles["vpn"], source="172.16.0.2")
            print("VPN WARP route removed: WAN fallback confirmed, restored: WARP", flush=True)
            login(profiles["az"], "warp.test", "172.16.0.2")
            login(profiles["az"])
            for exchange in sessions:
                exchange()
        login(profiles["vpn"])
        print("VPN WARP table 13336, concurrent AZ policy and return to WAN OK", flush=True)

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
                login(profiles["az"], "warp.test")
            nft("""
add element ip antizapret mapping { 198.18.0.10 : 93.184.216.34 }
add set ip antizapret warp { type ipv4_addr; }
add element ip antizapret warp { 198.18.0.10 }
add chain ip antizapret warp_hook { type filter hook prerouting priority -150; }
add rule ip antizapret warp_hook ip saddr AZ_POOL ip daddr 198.18.0.0/15 ip daddr @warp meta mark set 0x2
""".replace("AZ_POOL", AZ))
            check("nft-map", "warp_hook")
            check_vpn_policy()
            run("nft", "delete", "table", "ip", "antizapret")
            nft(saved)
        finally:
            echo.terminate()
    run(*nat, "-D", *snat)
    run("ip", "rule", "del", *policy)
    run("ip", "netns", "del", "warp-test")
