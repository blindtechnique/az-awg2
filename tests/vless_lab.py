"""Destructive fixtures only inside a disposable, offline Docker network namespace."""
import argparse
import ipaddress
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
import android_profile
import feed
import probe

if not Path("/.dockerenv").exists() or os.getenv("AZ_DISPOSABLE_LAB") != "1":
    sys.exit("Only run in the disposable offline test container")
if {r["ifname"] for r in json.loads(n.run("ip", "-j", "link"))} != {"lo"}:
    sys.exit("Requires --network none")

tmp = Path(tempfile.mkdtemp())
os.chdir(tmp)
procs = []
real = "93.184.216.34"
from vless_warp import SOURCE, AZ, BUSY, EXPECTED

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


def udp_echo(host, port=9443):
    with socket.create_connection(("127.0.0.1", 10808), timeout=6) as control:
        control.sendall(bytes([5, 1, 0]))
        assert control.recv(2) == bytes([5, 0])
        control.sendall(bytes([5, 3, 0, 1, 0, 0, 0, 0, 0, 0]))
        reply = control.recv(10)
        assert reply[:2] == bytes([5, 0])
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.settimeout(6)
            data = bytes([0, 0, 0, 1]) + socket.inet_aton(host) + port.to_bytes(2, "big") + b"test"
            sock.sendto(data, ("127.0.0.1", int.from_bytes(reply[-2:], "big")))
            return sock.recv(4096)[10:].decode()


def app_dns(name, tcp=False, qtype=1, port=10808):
    """Emulate Android sending raw DNS to its configured public resolver via SOCKS."""
    query = (bytes.fromhex("123401000001000000000000") +
             b"".join(bytes([len(x)]) + x.encode() for x in name.split(".")) +
             b"\0" + qtype.to_bytes(2, "big") + b"\0\1")
    with socket.create_connection(("127.0.0.1", port), timeout=8) as control:
        control.sendall(b"\5\1\0")
        assert probe.exact(control, 2) == b"\5\0"
        dest = b"\1" + socket.inet_aton("1.1.1.1") + b"\0\x35"
        control.sendall(b"\5\1\0" + dest if tcp else b"\5\3\0\1" + bytes(6))
        reply = probe.exact(control, 10)
        assert reply[:2] == b"\5\0"
        if tcp:
            control.sendall(len(query).to_bytes(2, "big") + query)
            data = probe.exact(control, int.from_bytes(probe.exact(control, 2), "big"))
        else:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.settimeout(8)
                sock.sendto(bytes(3) + dest + query, ("127.0.0.1", int.from_bytes(reply[-2:], "big")))
                data = sock.recv(4096)[10:]
    assert data[:2] == query[:2] and data[2] & 128 and not data[3] & 15, data
    return list(probe.addresses(data))


def tun_checks(pool, source):
    # Only the emulated phone resolver and its virtual pool enter the TUN.
    # Client sockets to the test Reality endpoint and direct WAN stay outside.
    local = "10.10.14.1"
    n.run("ip", "addr", "add", local + "/30", "dev", "xray0")
    n.run("ip", "link", "set", "xray0", "up")
    for dst in ("1.1.1.1/32", str(pool)):
        n.run("ip", "route", "add", dst, "dev", "xray0")
    for name, expected in (("blocked.test", source), ("direct.test", "93.184.216.1")):
        for tcp in (False, True):
            addr, = probe.addresses(probe.lookup(local, "1.1.1.1", name, tcp))
            assert addr in pool
        # Plain client, no SOCKS, no hostname passed to Xray.
        assert n.run("curl", "--noproxy", "*", "-fsS", "--max-time", "15",
                     f"http://{addr}:8080/").strip() == expected
    print("Native Linux TUN: DNS UDP/TCP and both destinations OK", flush=True)


def happ_experiment_checks(c, u, nets):
    az = android_profile.android(p.client(c, u, "az", nets), "happ")
    vpn = android_profile.happ_vpn(p.client(c, u, "vpn", []))
    tcp, mobile = feed.experiments(az, vpn)
    az_ff, vpn_ff, az_sf, vpn_sf = feed.tls_trials(az, vpn)
    if not os.getenv("AZ_TEST_QUIC"):
        start(*wan, "python3", "-u", "-c", """
import socket
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
s.bind(('0.0.0.0', 443))
while True:
    data, peer = s.recvfrom(2048)
    s.sendto(peer[0].encode(), peer)
""")
    for cfg in (az, tcp, mobile, az_ff, vpn_ff, az_sf, vpn_sf):
        (tmp / "experiment.json").write_text(json.dumps(cfg))
        cli = start(os.getenv("HAPP_XRAY", "xray"), "run", "-c", "experiment.json")
        try:
            time.sleep(.5)
            assert cli.poll() is None
            if cfg in (mobile, vpn_ff, vpn_sf):
                assert fetch(real) == p.addr(c, "vpn")
            else:
                host = str(app_dns("blocked.test")[0])
                assert fetch(host) == p.addr(c, "az")
                assert udp_echo(host) == p.addr(c, "az")
                if not os.getenv("AZ_TEST_QUIC"):
                    try:
                        result = udp_echo(host, 443)
                    except TimeoutError:
                        assert cfg is tcp
                    else:
                        assert cfg is not tcp and result == p.addr(c, "az")
            print(cfg["remarks"], "Happ experiment check OK", flush=True)
        finally:
            cli.terminate()
            cli.wait()


def xray_outage(c, target, pool, phase):
    from vless_dns_outage import outage

    def lookup(name):
        addr, = app_dns(name)
        assert addr in pool
        return str(addr)

    assert fetch(lookup("warm.test")) == "93.184.216.1"
    if phase == "offline":
        rule = ["OUTPUT", "-d", "127.0.0.1", "-p", "tcp", "--dport", "443", "-j", "REJECT"]
    else:
        rule = ["INPUT", "-s", p.addr(c, "az"), "-p", "udp", "--dport", "53", "-j", "DROP"]
    n.run("iptables", "-I", *rule)
    try:
        addresses, _ = outage(target + " " + phase, lookup, "93.184.216.1", socks=True)
        counts = n.run("iptables", "-nvxL", rule[0], "1")
        assert int(counts.splitlines()[-1].split()[0]) > 0, counts
    finally:
        n.run("iptables", "-D", *rule)
    assert fetch(addresses["cold"]) == "93.184.216.1"
    assert fetch(addresses["protected"]) == p.addr(c, "az")
    print(target, "recovered both original FakeIPs", flush=True)


def android_checks(c, u, nets):
    classic = p.client(c, u, "az", nets)
    for target in android_profile.TARGETS:
        cfg = android_profile.android(classic, target)
        m.check(m.XR, cfg)
        tun = target == "v2rayng-tun" and os.getenv("AZ_TEST_TUN")
        if target == "v2rayng-tun" and not tun:
            print("Native TUN skipped (set AZ_TEST_TUN=1 with /dev/net/tun)", flush=True)
            cfg["inbounds"].pop()
        (tmp / "mobile.json").write_text(json.dumps(cfg))
        binary = os.getenv("HAPP_XRAY", "xray") if target == "happ" else "xray"
        cli = start(binary, "run", "-c", "mobile.json")
        try:
            time.sleep(.45)
            pool = ipaddress.ip_network(cfg["fakedns"][0]["ipPool"])
            if tun:
                tun_checks(pool, p.addr(c, "az"))
            blocked, = app_dns("blocked.test")
            direct, = app_dns("direct.test", tcp=True)
            assert blocked in pool and direct in pool and blocked != direct
            assert app_dns("blocked.test", tcp=True) == [blocked]
            assert not app_dns("blocked.test", qtype=28)
            assert not app_dns("blocked.test", qtype=65)
            # Only an IP reaches the client. UDP echo contains no hostname.
            assert fetch(str(blocked)) == p.addr(c, "az")
            assert fetch(str(direct)) == "93.184.216.1"
            assert udp_echo(str(blocked)) == p.addr(c, "az")
            assert udp_echo(str(direct)) == "93.184.216.1"
            if target != "v2rayng-tun":
                xray_outage(c, target, pool, "silent" if target == "happ" else "offline")
            if target == "happ":
                for domain, source in (("blocked.test", p.addr(c, "az")), ("direct.test", "93.184.216.1")):
                    assert n.run("curl", "-fsS", "--max-time", "15", "--noproxy", "",
                                 "--proxy", "http://127.0.0.1:10809", f"http://{domain}:8080/").strip() == source
                print("Happ local HTTP proxy: AZ and direct OK", flush=True)
            assert fetch(real) == p.addr(c, "az")
            fetch(str(pool[-2]), False)
            if os.getenv("AZ_TEST_QUIC"):
                from vless_quic import exchange
                exchange(str(blocked))
                print(target, "QUIC UDP/443 via local FakeDNS OK", flush=True)
            print(target, "FakeDNS UDP/TCP, AZ, direct, IP and stale mapping checks OK", flush=True)
        finally:
            cli.terminate()
            cli.wait(timeout=5)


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
  ip saddr SOURCE_POOL ip daddr 198.18.0.0/15 dnat to ip daddr map @mapping
 }
}
""".replace("SOURCE_POOL", SOURCE))
    for proto in ("tcp", "udp"):
        run("iptables", "-A", "INPUT", "-s", SOURCE, "-p", proto, "!", "--dport", "53", "-j", "DROP")
        run("iptables", "-t", "nat", "-A", "PREROUTING", "-s", AZ, "-p", proto,
            "--dport", "53", "-j", "DNAT", "--to-destination", "127.1.1.1")
    run("ip", "link", "add", "awg-fixture", "type", "dummy")
    run("ip", "addr", "add", BUSY + "/24", "dev", "awg-fixture")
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
    assert c["az"] == EXPECTED
    c["users"]["alice"] = u = p.new_user()
    for name, data in units.units(c).items():
        (tmp / name).write_text(data.replace(units.CTL, "/bin/true").replace(units.ROOT + "/xray", str(m.XR)))
    # An empty container may lack multi-user.target. Verify only when systemd units are installed.
    if Path("/usr/lib/systemd/system/multi-user.target").exists():
        run("systemd-analyze", "verify", *map(str, tmp.glob("az-vless-*")))
    m.build(c, nets, m.XR)
    m.build(dict(c, users={}), nets, m.XR)
    run("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", "key",
        "-out", "cert", "-subj", "/CN=lab.test", "-addext",
        "subjectAltName=DNS:lab.test,DNS:blocked.test,DNS:direct.test", "-days", "1")
    os.environ["SSL_CERT_FILE"] = str(tmp / "cert")
    if os.getenv("AZ_TEST_QUIC"):
        start(*wan, "python3", str(Path(__file__).resolve().with_name("vless_quic.py")))
    from vless_warp import TLS_SITE
    start(*wan, "python3", "-u", "-c", TLS_SITE)
    start(*wan, "python3", "-u", "-c", """
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
class Echo(BaseHTTPRequestHandler):
    def do_GET(self):
        body = self.client_address[0].encode()
        if self.path == "/quota":
            body = body.ljust(600 * 1024)
        if self.path == "/hold":
            self.protocol_version = "HTTP/1.1"
            self.close_connection = False
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
ThreadingHTTPServer(('0.0.0.0',8080),Echo).serve_forever()
""")
    # The full XHTTP test queries both WAN addresses. Reply from the queried
    # address so connected UDP sockets accept replies from the second site.
    xhttp = os.getenv("AZ_TEST_XHTTP") == "1"
    for bind in ((real, "93.184.216.35") if xhttp else ("0.0.0.0",)):
        start(*wan, "python3", "-u", "-c", """
import socket, sys
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
s.bind((sys.argv[1], 9443))
while True:
    data, peer = s.recvfrom(2048)
    s.sendto(peer[0].encode(), peer)
""", bind)
    # A cold tunnel can consume the default four-second DNS budget. Exercise
    # the same deadline deterministically with uncached delayed A answers, offline.
    start("python3", "-u", "-c", """
import socket, struct, time
with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
    s.bind(('127.0.0.1', 15353))
    while True:
        query, peer = s.recvfrom(4096)
        end = query.index(bytes([0]), 12) + 5
        suffix = bytes([4]) + b'slow' + bytes([4]) + b'test' + bytes([0, 0, 1, 0, 1])
        if query[12:end] not in (suffix, bytes([5]) + b'short' + suffix):
            continue
        if query[12:end] != suffix:
            open('short-query-received', 'w').close()
        time.sleep(4.5)
        header = query[:2] + bytes.fromhex('81800001000100000000')
        answer = bytes.fromhex('c00c00010001') + struct.pack('!IH', 0, 4) + socket.inet_aton('198.18.0.7')
        s.sendto(header + query[12:end] + answer, peer)
""")
    start("dnsmasq", "-k", "--no-resolv", "--no-hosts", "--bind-interfaces", "--user=root",
          "--server=/slow.test/127.0.0.1#15353", "--listen-address=127.1.1.1", "--address=/localhost/127.0.0.1",
          "--address=/warp.test/198.18.0.10", "--address=/blocked.test/" + fake,
          "--host-record=warm.test,93.184.216.35,120",
          "--address=/fallback.test/" + fake, "--address=/direct.test/93.184.216.35")
    sessions = [awg_session(os.environ["AWG_PEER"], v) for v in (True, False)] if os.getenv("AWG_PEER") else []
    for exchange in sessions:
        exchange()
    if xhttp:
        if os.getenv("AZ_TEST_XHTTP_ONLY"):
            c.update(port=0, xhttp_port=443)
        else:
            c["xhttp_port"] = 24443
        if os.getenv("AZ_TEST_XHTTP_TLS"):
            c.update(port=25443, base="https://sub.test:443/az", tls_port=443)
    n.up(c)
    cfg = p.server(c)
    for inbound in cfg["inbounds"]:
        if inbound["tag"] == p.TLS:
            continue
        inbound["streamSettings"]["realitySettings"]["target"] = real + ":443"
    if xhttp:
        from vless_xhttp import exercise
        exercise(c, u, nets, cfg, tmp, start, sessions, fetch, app_dns, udp_echo)
        n.down()
        assert not any(n.present())
        assert before == run("nft", "list", "table", "ip", "antizapret")
        for exchange in sessions:
            exchange()
        return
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
        if mode == "az":
            # Compare with the suggested shorter deadline on a fresh name.
            # Only this disposable client changes. The AZ DNS delay stays 4.5s.
            from vless_dns_outage import request
            client["dns"]["servers"][0]["timeoutMs"] = 4000
            (tmp / "short.json").write_text(json.dumps(client))
            short = start("xray", "run", "-c", "short.json")
            try:
                time.sleep(.4)
                assert fetch("direct.test") == "93.184.216.1"
                code, source, elapsed = request("short.slow.test", True)
                assert (tmp / "short-query-received").exists()
                print(f"4s client DNS deadline, 4.5s answer: curl={code} source={source or '-'} "
                      f"elapsed={elapsed:.2f}s", flush=True)
                assert (code and not source) or (not code and source == p.addr(c, "az"))
            finally:
                short.terminate()
                short.wait(timeout=5)
        print(mode, "Reality, routing and isolation OK", flush=True)
    android_checks(c, u, nets)
    if os.getenv("AZ_TEST_SINGBOX"):
        from vless_singbox import exercise as check_singbox
        check_singbox(os.environ["AZ_TEST_SINGBOX"], c, u, nets)
    if os.getenv("AZ_TEST_HIDDIFY"):
        from vless_hiddify import exercise as check_hiddify
        check_hiddify(os.environ["AZ_TEST_HIDDIFY"], c, u, nets)
    happ_experiment_checks(c, u, nets)
    counts = m.counters()
    for mode in p.MODES:
        assert any("alice@" + mode in k and v > 0 for k, v in counts.items()), counts
    n.down()
    for exchange in sessions:
        exchange()
    assert before == run("nft", "list", "table", "ip", "antizapret")
    assert BUSY in run("ip", "addr", "show", "awg-fixture")
    assert not any(n.present())
    print("Stats, cleanup and existing interface OK")
    from vless_lifecycle import exercise
    exercise(tmp, n.IPS, sessions, app_dns)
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
    for prefix in ([], ns, wan):
        for cmd in (["ip", "-4", "route"], ["ss", "-ntla"]):
            sp.run([*prefix, *cmd], check=False)
    for f in tmp.glob("log[0-9]*"):
        print(f.name, f.read_text()[-4000:])
    raise
finally:
    for proc in procs:
        proc.terminate()
