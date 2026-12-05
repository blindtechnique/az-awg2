"""Offline forwarding matrix. The veth represents traffic after AWG decryption."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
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


def stock(prefix, op):
    for proto in ("tcp", "udp"):
        run("iptables", "-t", "nat", op, "PREROUTING", "-s", prefix + ".29.0.0/16", "-p", proto,
            "--dport", "53", "-j", "DNAT", "--to-destination", "127.1.1.1")
        run("iptables", op, "INPUT", "-s", prefix + ".28.0.0/15", "-p", proto, "!", "--dport", "53", "-j", "DROP")
    run("iptables", "-t", "nat", op, "POSTROUTING", "-o", "outside", "-s", prefix + ".28.0.0/15", "-j", "MASQUERADE")


def exercise(prefix, fake, backend):
    client = pair("postawg", "az-awg-test", prefix + ".29.9.1", prefix + ".29.9.2")
    nat = ["iptables", "-t", "nat"]
    jump = ["PREROUTING", "-s", prefix + ".28.0.0/15", "-d", fake + ".0.0/15", "-j", "ANTIZAPRET-MAPPING"]
    if backend == "iptables-chain":
        run(*nat, "-N", "ANTIZAPRET-MAPPING")
        run(*nat, "-A", *jump)
        run(*nat, "-A", "ANTIZAPRET-MAPPING", "-d", fake + ".0.7", "-j", "DNAT",
            "--to-destination", "93.184.216.34")
    else:
        run("nft", "-f", "-", data=f"""
table ip antizapret {{
 map mapping {{ type ipv4_addr : ipv4_addr; elements = {{ {fake}.0.7 : 93.184.216.34 }}; }}
 chain mapping_hook {{
  type nat hook prerouting priority -50; policy accept;
  ip saddr {prefix}.28.0.0/15 ip daddr {fake}.0.0/15 dnat to ip daddr map @mapping
 }}
}}
""")
    stock(prefix, "-A")
    net.IPS = Path("/tmp/ips")
    net.IPS.write_text(", " + fake + ".0.0/15")
    c = {"port": 8443}
    report = {}
    net.discover(c, fresh=True, report=report)
    assert report["backend"] == backend and report["warp"]["policies"] == []
    ns = ["ip", "netns", "exec", net.NS]

    def fetch(vless):
        cmd = ns if vless else client
        bind = ["--interface", addr(c, "az")] if vless else []
        run(*cmd, "curl", "-fsS", "--max-time", "4", *bind, "http://" + fake + ".0.7:8080/")

    fetch(False)
    net.up(c)
    with listener(ns, "14443"):
        assert not connect(addr(c, "vpn"))
        assert connect(addr(c, "transit"))
        with ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(fetch, [False, True] * 12))
    net.down()
    fetch(False)
    print(backend, prefix, fake, "forwarding before/during/after, concurrent flows and isolated ingress OK")
    run("ip", "netns", "del", "postawg")
    if backend == "iptables-chain":
        run(*nat, "-D", *jump)
        run(*nat, "-F", "ANTIZAPRET-MAPPING")
        run(*nat, "-X", "ANTIZAPRET-MAPPING")
    else:
        run("nft", "delete", "table", "ip", "antizapret")
    stock(prefix, "-D")


if __name__ == "__main__":
    if (not __debug__ or not Path("/.dockerenv").exists() or os.getenv("AZ_DISPOSABLE_LAB") != "1"
            or [x["ifname"] for x in json.loads(run("ip", "-j", "link"))] != ["lo"]):
        sys.exit("Requires an empty disposable Docker network and enabled assertions")
    run("ip", "link", "set", "lo", "up")
    wan = pair("wan", "outside", "93.184.216.1", "93.184.216.34")
    with listener(wan, "8080"):
        for case in [("10", "10.30"), ("172", "172.30"), ("172", "198.18")]:
            for backend in ("nft-map", "iptables-chain"):
                exercise(*case, backend)
