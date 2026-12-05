"""Destructive fixtures only inside a disposable, offline Docker network namespace."""
import argparse
import json
import os
import socket
from pathlib import Path
import subprocess as sp
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "vless"))
import manage as m
import network as n
import profiles as p
import units

if not Path("/.dockerenv").exists() or os.getenv("AZ_DISPOSABLE_LAB") != "1":
    sys.exit("Only run in the disposable offline test container")
if {r["ifname"] for r in json.loads(n.run("ip", "-j", "link"))} != {"lo"}:
    sys.exit("Requires --network none")

tmp = Path(tempfile.mkdtemp())
os.chdir(tmp)
procs = []
real = "93.184.216.34"
fake = "198.18.0.7"
ns = ["ip", "netns", "exec", n.NS]
wan = ["ip", "netns", "exec", "wan"]
m.XR = Path("/usr/local/bin/xray")


def start(*cmd):
    out = open(tmp / ("log" + str(len(procs))), "w")
    proc = sp.Popen(cmd, stdout=out, stderr=sp.STDOUT)
    procs.append(proc)
    return proc


def fetch(host, ok=True):
    r = sp.run(["curl", "-fsS", "--max-time", "15" if ok else "2", "--noproxy", "", "--socks5-hostname",
                "127.0.0.1:10808", "http://" + host + ":8080/"], capture_output=True, text=True)
    assert (r.returncode == 0) == ok, (host, r.stderr)
    return r.stdout.strip()


def udp_echo(host):
    with socket.create_connection(("127.0.0.1", 10808), timeout=6) as control:
        control.sendall(bytes([5, 1, 0]))
        assert control.recv(2) == bytes([5, 0])
        control.sendall(bytes([5, 3, 0, 1, 0, 0, 0, 0, 0, 0]))
        reply = control.recv(10)
        assert reply[:2] == bytes([5, 0])
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.settimeout(6)
            data = bytes([0, 0, 0, 1]) + socket.inet_aton(host) + (9443).to_bytes(2, "big") + b"test"
            sock.sendto(data, ("127.0.0.1", int.from_bytes(reply[-2:], "big")))
            return sock.recv(4096)[10:].decode()


def awg_session(binary, v2):
    """Keep the same userspace AWG peers alive across VLESS creation and teardown."""
    sys.path.insert(0, str(Path(__file__).resolve().parent / "interop"))
    from test_interop import gen, request
    params = gen.generate(preset="medium", random_trailers="on", disable_cookies="on")
    if v2:
        params = {k: params[k] for k in gen.IFACE_KEYS_20 if k in params}
    peers = [sp.Popen([binary], stdin=sp.PIPE, stdout=sp.PIPE, text=True) for _ in range(2)]
    procs.extend(peers)
    endpoints = [peer.stdout.readline().split() for peer in peers]
    for i, peer in enumerate(peers):
        key, port = endpoints[1-i]
        profile = gen.to_uapi(params) + f"\npublic_key={key}\nendpoint=127.0.0.1:{port}\nallowed_ip=10.0.0.{2-i}/32\n"
        assert request(peer, "set", Config=profile.lstrip()) == "ok"

    def exchange():
        for i in (0, 1):
            assert request(peers[i], "send", Src=i+1, Dst=2-i, Size=1200) == "ok"
            assert request(peers[1-i], "recv") == f"{i+1} {2-i} 1200"
        print("AWG", "2.0 profile" if v2 else "3.1", "bidirectional exchange OK", flush=True)
    return exchange


def test():
    run = n.run
    run("ip", "link", "set", "lo", "up")
    run("ip", "netns", "add", "wan")
    run("ip", "link", "add", "outside", "type", "veth", "peer", "name", "web", "netns", "wan")
    run("ip", "addr", "add", "93.184.216.1/24", "dev", "outside")
    run("ip", "link", "set", "outside", "up")
    for dev in ("lo", "web"):
        run(*wan, "ip", "link", "set", dev, "up")
    for ip in (real, "93.184.216.35"):
        run(*wan, "ip", "addr", "add", ip + "/24", "dev", "web")
    run(*wan, "ip", "route", "add", "default", "via", "93.184.216.1")
    run("nft", "-f", "-", data="""
table ip antizapret {
 map mapping { type ipv4_addr : ipv4_addr; elements = { 198.18.0.7 : 93.184.216.34 }; }
 chain mapping_hook {
  type nat hook prerouting priority -50; policy accept;
  ip saddr 10.28.0.0/15 ip daddr 198.18.0.0/15 dnat to ip daddr map @mapping
 }
}
""")
    for proto in ("tcp", "udp"):
        run("iptables", "-A", "INPUT", "-s", "10.28.0.0/15", "-p", proto, "!", "--dport", "53", "-j", "DROP")
        run("iptables", "-t", "nat", "-A", "PREROUTING", "-s", "10.29.0.0/16", "-p", proto,
            "--dport", "53", "-j", "DNAT", "--to-destination", "127.1.1.1")
    run("ip", "link", "add", "awg-fixture", "type", "dummy")
    run("ip", "addr", "add", "10.29.240.1/24", "dev", "awg-fixture")
    run("ip", "link", "set", "awg-fixture", "up")
    before = run("nft", "list", "table", "ip", "antizapret")
    n.IPS = tmp / "ips"
    n.IPS.write_text(", 198.18.0.0/15, 93.184.216.34/32")
    c = m.initial(argparse.Namespace(host="127.0.0.1", sni="lab.test", port=443, base=""), m.XR)
    # An existing TCP service (such as x-ui) must keep its listener. UDP 443
    # can stay bound throughout the real Reality test.
    udp443 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    udp443.bind(("0.0.0.0", 443))
    with socket.create_server(("0.0.0.0", 443)) as occupied:
        try:
            n.discover(c, fresh=True, check_port=True)
        except ValueError as exc:
            assert "TCP 443" in str(exc), exc
        else:
            raise AssertionError("Occupied TCP 443 accepted")
        assert occupied.getsockname()[1] == 443
    nets = n.discover(c, fresh=True, check_port=True)
    run("nft", "-f", "-", data="""
table ip conflict {
 set taken { type inet_service; elements = {443}; }
 chain pre {
  type nat hook prerouting priority dstnat; policy accept;
  tcp dport @taken redirect to :50443
 }
}
""")
    try:
        n.discover(c, check_port=True)
    except ValueError as exc:
        assert "NAT" in str(exc), exc
    else:
        raise AssertionError("Missed named NAT set")
    run("nft", "delete", "table", "ip", "conflict")
    assert c["az"] == "10.29.239.0/24"
    c["users"]["alice"] = u = p.new_user()
    for name, data in units.units(c).items():
        (tmp / name).write_text(data.replace(units.CTL, "/bin/true").replace(units.ROOT + "/xray", str(m.XR)))
    # An empty container may lack multi-user.target. Verify only when systemd units are installed.
    if Path("/usr/lib/systemd/system/multi-user.target").exists():
        run("systemd-analyze", "verify", *map(str, tmp.glob("az-vless-*")))
    m.build(c, nets, m.XR)
    m.build(dict(c, users={}), nets, m.XR)
    run("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", "key",
        "-out", "cert", "-subj", "/CN=lab.test", "-addext", "subjectAltName=DNS:lab.test", "-days", "1")
    os.environ["SSL_CERT_FILE"] = str(tmp / "cert")
    if os.getenv("AZ_TEST_QUIC"):
        start(*wan, "python3", str(Path(__file__).resolve().with_name("vless_quic.py")))
    start(*wan, "python3", "-u", "-c", """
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
""")
    start(*wan, "python3", "-u", "-c", """
from http.server import BaseHTTPRequestHandler,HTTPServer
class Echo(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(self.client_address[0].encode())
HTTPServer(('0.0.0.0',8080),Echo).serve_forever()
""")
    start(*wan, "python3", "-u", "-c", """
import socket
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
s.bind(('0.0.0.0', 9443))
while True:
    data, peer = s.recvfrom(2048)
    s.sendto(peer[0].encode(), peer)
""")
    # A cold tunnel can consume the default four-second DNS budget. Exercise
    # the same deadline deterministically with uncached delayed A answers, offline.
    start("python3", "-u", "-c", """
import socket, struct, time
with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
    s.bind(('127.0.0.1', 15353))
    while True:
        query, peer = s.recvfrom(4096)
        end = query.index(bytes([0]), 12) + 5
        if query[12:end] != bytes.fromhex('04736c6f7704746573740000010001'):
            continue
        time.sleep(4.5)
        header = query[:2] + bytes.fromhex('81800001000100000000')
        answer = bytes.fromhex('c00c00010001') + struct.pack('!IH', 0, 4) + socket.inet_aton('198.18.0.7')
        s.sendto(header + query[12:end] + answer, peer)
""")
    start("dnsmasq", "-k", "--no-resolv", "--no-hosts", "--bind-interfaces", "--user=root",
          "--server=/slow.test/127.0.0.1#15353", "--listen-address=127.1.1.1", "--address=/localhost/127.0.0.1",
          "--address=/warp.test/198.18.0.10", "--address=/blocked.test/" + fake, "--address=/direct.test/93.184.216.35")
    sessions = [awg_session(os.environ["AWG_PEER"], v) for v in (True, False)] if os.getenv("AWG_PEER") else []
    for exchange in sessions:
        exchange()
    n.up(c)
    cfg = p.server(c)
    cfg["inbounds"][0]["streamSettings"]["realitySettings"]["target"] = real + ":443"
    (tmp / "srv.json").write_text(json.dumps(cfg))
    tmp.chmod(0o755)
    start(*ns, "setpriv", "--reuid=nobody", "--regid=nogroup", "--clear-groups",
          "xray", "run", "-c", str(tmp / "srv.json"))
    start("systemd-socket-activate", "-l", "127.0.0.1:443", "/usr/lib/systemd/systemd-socket-proxyd",
          p.addr(c, "transit") + ":14443")
    time.sleep(.6)
    for mode in p.MODES:
        client = p.client(c, u, mode, nets)
        (tmp / "client.json").write_text(json.dumps(client))
        cli = start("xray", "run", "-c", "client.json")
        time.sleep(.4)
        assert fetch(real) == p.addr(c, mode)
        assert udp_echo(fake if mode == "az" else real) == p.addr(c, mode)
        if os.getenv("AZ_TEST_QUIC"):
            from vless_quic import exchange as quic
            quic(fake if mode == "az" else real)
            print(mode, "QUIC UDP/443 OK", flush=True)
        for exchange in sessions:
            exchange()
        if mode == "az":
            assert fetch(fake) == p.addr(c, mode)
            assert fetch("blocked.test") == p.addr(c, mode)
            assert fetch("slow.test") == p.addr(c, mode)
            print("Delayed AZ DNS answer stayed on the tunnel", flush=True)
            assert fetch("93.184.216.35") == "93.184.216.1"
            assert fetch("direct.test") == "93.184.216.1"
            fetch("198.18.0.8", False)
            # Independent post-DNAT protection must survive loss of the main table.
            run(*wan, "ip", "addr", "add", "192.168.201.1/32", "dev", "web")
            run("ip", "route", "add", "192.168.201.1/32", "via", real)
            run("curl", "-fsS", "--max-time", "2", "http://192.168.201.1:8080/")
            run("nft", "add", "element", "ip", "antizapret", "mapping", "{ 198.18.0.9 : 192.168.201.1 }")
            saved = run("nft", "list", "table", "inet", "azvl")
            run("nft", "delete", "table", "inet", "azvl")
            assert not n.healthy(c)
            response = sp.run(["curl", "-s", "-o", "/dev/null", "-w", "%{http_code}", "--max-time", "2",
                               "--socks5-hostname", "127.0.0.1:10808", "http://198.18.0.9:8080/"],
                              capture_output=True, text=True)
            assert response.stdout == "000"
            run("nft", "-f", "-", data=saved)
            run("nft", "delete", "element", "ip", "antizapret", "mapping", "{ 198.18.0.9 }")
            run("ip", "route", "del", "192.168.201.1/32")
            print("Isolation survives primary table loss", flush=True)
        else:
            assert fetch("93.184.216.35") == p.addr(c, mode)
            fetch("127.0.0.1", False)
        cli.terminate()
        cli.wait()
        print(mode, "Reality, routing and isolation OK", flush=True)
    counts = m.counters()
    for mode in p.MODES:
        assert any("alice@" + mode in k and v > 0 for k, v in counts.items()), counts
    n.down()
    for exchange in sessions:
        exchange()
    assert before == run("nft", "list", "table", "ip", "antizapret")
    assert "10.29.240.1" in run("ip", "addr", "show", "awg-fixture")
    assert not any(n.present())
    print("Stats, cleanup and existing interface OK")
    from vless_lifecycle import exercise
    exercise(tmp, n.IPS, sessions)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as client:
        client.sendto(b"still-bound", ("127.0.0.1", 443))
        udp443.settimeout(1)
        assert udp443.recv(64) == b"still-bound"
    udp443.close()
    print("TCP 443 conflict rejected, UDP 443 remained available", flush=True)
    for exchange in sessions:
        exchange()
    assert before == run("nft", "list", "table", "ip", "antizapret")


try:
    test()
except Exception:
    for f in tmp.glob("log[0-9]*"):
        print(f.name, f.read_text()[-2000:])
    raise
finally:
    for proc in procs:
        proc.terminate()
