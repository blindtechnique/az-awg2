"""Offline forwarding matrix. The veth represents traffic after AWG decryption."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import ipaddress
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "vless"))
import network as net
from profiles import addr

run = net.run


def pair(ns, dev, gw, peer):
    cmd = ["ip", "netns", "exec", ns]
    run("ip", "netns", "add", ns)
    run("ip", "link", "add", dev, "type", "veth", "peer", "name", "eth0", "netns", ns)
    run("ip", "addr", "add", gw + "/24", "dev", dev)
    run("ip", "link", "set", dev, "up")
    run(*cmd, "ip", "link", "set", "lo", "up")
    run(*cmd, "ip", "addr", "add", peer + "/24", "dev", "eth0")
    run(*cmd, "ip", "link", "set", "eth0", "up")
    run(*cmd, "ip", "route", "add", "default", "via", gw)
    return cmd


@contextmanager
def listener(ns, port):
    # Avoid reverse DNS on bind in an intentionally disconnected namespace.
    server = """
import http.server as h, socketserver, sys
class Handler(h.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(204)
        self.end_headers()
    def log_message(self, *args):
        pass
with socketserver.ThreadingTCPServer(('0.0.0.0', int(sys.argv[1])), Handler) as srv:
    srv.serve_forever()
"""
    with subprocess.Popen(ns + ["python3", "-c", server, port]) as proc:
        try:
            for _ in range(50):
                if ":" + port + " " in run(*ns, "ss", "-lnt"):
                    assert proc.poll() is None
                    break
                time.sleep(.05)
            else:
                raise RuntimeError("Listener failed")
            yield
        finally:
            proc.terminate()


def connect(ip):
    with socket.socket() as sock:
        sock.settimeout(.8)
        return sock.connect_ex((ip, 14443)) == 0


def stock(source, az, vpn, op):
    for proto in ("tcp", "udp"):
        run("iptables", "-t", "nat", op, "PREROUTING", "-s", az, "-p", proto,
            "--dport", "53", "-j", "DNAT", "--to-destination", "127.1.1.1")
        if vpn:
            run("iptables", "-t", "nat", op, "PREROUTING", "-s", vpn, "-p", proto,
                "--dport", "53", "-j", "DNAT", "--to-destination", "127.2.2.2")
        run("iptables", op, "INPUT", "-s", source, "-p", proto, "!", "--dport", "53", "-j", "DROP")
    run("iptables", "-t", "nat", op, "POSTROUTING", "-o", "outside", "-s", source, "-j", "MASQUERADE")


def exercise(source, az, vpn, fake, backend):
    pool = ipaddress.ip_network(az)
    mapped = str(ipaddress.ip_network(fake)[7])
    client = pair("postawg", "az-awg-test", str(pool[1]), str(pool[2]))
    nat = ["iptables", "-t", "nat"]
    jump = ["PREROUTING", "-s", source, "-d", fake, "-j", "ANTIZAPRET-MAPPING"]
    if backend == "iptables-chain":
        run(*nat, "-N", "ANTIZAPRET-MAPPING")
        run(*nat, "-A", *jump)
        run(*nat, "-A", "ANTIZAPRET-MAPPING", "-d", mapped, "-j", "DNAT",
            "--to-destination", "93.184.216.34")
    else:
        run("nft", "-f", "-", data=f"""
table ip antizapret {{
 map mapping {{ type ipv4_addr : ipv4_addr; elements = {{ {mapped} : 93.184.216.34 }}; }}
 chain mapping_hook {{
  type nat hook prerouting priority -50; policy accept;
  ip saddr {source} ip daddr {fake} dnat to ip daddr map @mapping
 }}
}}
""")
    stock(source, az, vpn, "-A")
    net.SERVICES.write_text("AZ_SUBNET='192.168.252.0/22'\n" if vpn else "")
    net.IPS = Path("/tmp/ips")
    net.IPS.write_text(", " + fake)
    c = {"port": 8443}
    report = {}
    net.discover(c, fresh=True, report=report)
    assert report["backend"] == backend and report["warp"]["policies"] == []
    assert report["pools"]["az"] == az and report["source_pool"] == source
    if vpn:
        assert report["pools"]["vpn"] == vpn
        assert c["transit"].startswith("172.31.")
        assert c["az"] == "192.168.251.0/24"  # .252 through .255 reserved by inactive AWG
        before = dict(c)
        net.discover(c)
        assert c == before
        # A changed AWG reservation must stop discovery, never renumber
        # the installed VLESS pair or rewrite the AWG configuration.
        saved = net.SERVICES.read_text()
        collision = saved + "AZ31_SUBNET=192.168.251\n"
        net.SERVICES.write_text(collision)
        try:
            net.discover(c)
        except ValueError as exc:
            assert "VLESS az" in str(exc)
        else:
            raise AssertionError("Accepted overlapping AWG reservation")
        assert c == before and net.SERVICES.read_text() == collision
        net.SERVICES.write_text(saved)
    ns = ["ip", "netns", "exec", net.NS]

    def fetch(vless):
        cmd = ns if vless else client
        bind = ["--interface", addr(c, "az")] if vless else []
        run(*cmd, "curl", "-fsS", "--max-time", "4", *bind, f"http://{mapped}:8080/")

    fetch(False)
    net.up(c)
    with listener(ns, "14443"):
        assert not connect(addr(c, "vpn"))
        assert connect(addr(c, "transit"))
        with ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(fetch, [False, True] * 12))
    net.down()
    fetch(False)
    print(backend, source, fake, "forwarding before/during/after, concurrent flows and isolated ingress OK")
    run("ip", "netns", "del", "postawg")
    if backend == "iptables-chain":
        run(*nat, "-D", *jump)
        run(*nat, "-F", "ANTIZAPRET-MAPPING")
        run(*nat, "-X", "ANTIZAPRET-MAPPING")
    else:
        run("nft", "delete", "table", "ip", "antizapret")
    stock(source, az, vpn, "-D")


if __name__ == "__main__":
    if (not __debug__ or not Path("/.dockerenv").exists() or os.getenv("AZ_DISPOSABLE_LAB") != "1"
            or [x["ifname"] for x in json.loads(run("ip", "-j", "link"))] != ["lo"]):
        sys.exit("Requires an empty disposable Docker network and enabled assertions")
    run("ip", "link", "set", "lo", "up")
    wan = pair("wan", "outside", "93.184.216.1", "93.184.216.34")
    with listener(wan, "8080"):
        net.SERVICES = Path("/tmp/services.env")
        for case in [("10.28.0.0/15", "10.29.0.0/16", None, "10.30.0.0/15"),
                     ("172.28.0.0/15", "172.29.0.0/16", None, "172.30.0.0/15"),
                     ("172.28.0.0/15", "172.29.0.0/16", None, "198.18.0.0/15"),
                     ("192.168.224.0/19", "192.168.240.0/20", "192.168.228.0/22", "10.97.64.0/18")]:
            for backend in ("nft-map", "iptables-chain"):
                exercise(*case, backend)
