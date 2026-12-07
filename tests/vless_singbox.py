"""Run the actual remote JSON, unchanged, inside a separate offline phone namespace."""
import contextlib
import http.client
import http.server
import ipaddress
import json
from pathlib import Path
import socket
import ssl
import subprocess as sp
import sys
import threading
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "vless"))
import feed
import manage as m
import profiles as p
import probe


def run(*args, timeout=25):
    return sp.check_output(args, text=True, timeout=timeout).strip()


@contextlib.contextmanager
def service(*args):
    proc = sp.Popen(args)
    try:
        yield proc
    finally:
        proc.terminate()
        try:
            proc.wait(5)
        except sp.TimeoutExpired:
            proc.kill()
            proc.wait()


def download(c, u, nets):
    data = json.loads(m.build(c, nets, None, verify=False)[m.FEED])
    path = m.mobile_path(c, u, "singbox")
    def handle(sock, address, server):
        feed.Feed(sock, address, data)

    with http.server.HTTPServer(("127.0.0.1", 0), handle) as server:
        worker = threading.Thread(target=server.handle_request)
        worker.start()
        with contextlib.closing(http.client.HTTPConnection(*server.server_address, timeout=5)) as conn:
            conn.request("GET", path)
            response = conn.getresponse()
            assert response.status == 200 and response.headers.get_content_type() == "application/json"
            body = response.read()
        worker.join()
    assert u["az"].encode() in body and u["vpn"].encode() not in body and c["private"].encode() not in body
    cfg = json.loads(body)
    fp, split = p.transports(u)["singbox"]
    assert cfg["outbounds"][0]["tls"]["utls"]["fingerprint"] == fp
    assert bool(cfg["route"]["rules"][0].get("tls_record_fragment")) == split
    Path("remote.json").write_bytes(body)


def fetch(addr, timeout=12):
    return run("curl", "--noproxy", "*", "-fsS", "--max-time", str(timeout), f"http://{addr}:8080/")


def phone(az, phase):
    pool = ipaddress.ip_network(next(s["inet4_range"] for s in
        json.loads(Path("remote.json").read_bytes())["dns"]["servers"] if s["type"] == "fakeip"))
    saved = Path("phone-cache.json")

    def lookup(name):
        addr, = probe.addresses(probe.lookup("0.0.0.0", "172.19.0.2", name, False))
        assert addr in pool
        return str(addr)

    if phase == "prime":
        assert fetch(lookup("warm.test")) == "192.0.2.2"
        return
    if phase in ("offline", "silent"):
        from vless_dns_outage import outage
        addresses, results = outage("sing-box " + phase, lookup, "192.0.2.2", socks=False)
        if phase == "silent":
            code, _, elapsed = results["protected"]
            assert code != 28 and elapsed >= 9, (code, elapsed)
        Path("offline-ip").write_text(json.dumps(addresses))
        return
    if phase == "restored":
        addresses = json.loads(Path("offline-ip").read_text())
        addr = addresses["protected"]
        for attempt in range(3):
            try:
                source = fetch(addr)
            except sp.CalledProcessError:
                if attempt == 2:
                    raise
                time.sleep(1)
            else:
                assert source == az, source
                assert fetch(addresses["cold"]) == "192.0.2.2"
                print("Recovered both original FakeIPs without restarting sing-box", flush=True)
                return
    if phase == "reconnect":
        for ip, source in json.loads(saved.read_text()).items():
            assert fetch(ip) == source
        assert fetch("93.184.216.34") == "192.0.2.2"
        print("sing-box updated IP route and reconnect with cached phone addresses OK", flush=True)
        return
    mappings = {}
    for name, source in (("blocked.test", az), ("direct.test", "192.0.2.2")):
        for dns, tcp in (("172.19.0.2", False), ("1.1.1.1", True)):
            addr, = probe.addresses(probe.lookup("0.0.0.0", dns, name, tcp))
            assert addr in pool
        assert fetch(addr) == source
        with socket.create_connection((str(addr), 443), timeout=8) as conn:
            with ssl.create_default_context(cafile="cert").wrap_socket(conn, server_hostname=name) as tls:
                assert tls.version()
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.settimeout(8)
            sock.sendto(b"echo", (str(addr), 9443))
            assert sock.recv(64).decode() == source
        mappings[str(addr)] = source
        print("sing-box DNS UDP/TCP, HTTP, TLS and UDP", name, addr, "source", source, flush=True)
    assert fetch("93.184.216.34") == az
    assert fetch("93.184.216.35") == "192.0.2.2"
    saved.write_text(json.dumps(mappings))


def exercise(binary, c, u, nets):
    ns = ["ip", "netns", "exec", "sb-phone"]
    run("ip", "netns", "add", "sb-phone")
    try:
        run("ip", "link", "add", "sb-gw", "type", "veth", "peer", "name", "cell", "netns", "sb-phone")
        run("ip", "addr", "add", "192.0.2.1/30", "dev", "sb-gw")
        run("ip", "link", "set", "sb-gw", "up")
        run(*ns, "ip", "link", "set", "lo", "up")
        run(*ns, "ip", "link", "set", "cell", "up")
        run(*ns, "ip", "addr", "add", "192.0.2.2/30", "dev", "cell")
        run(*ns, "ip", "route", "add", "default", "via", "192.0.2.1")
        # Supply the underlying network DNS for the REALITY hostname.
        etc = Path("/etc/netns/sb-phone")
        etc.mkdir(parents=True, exist_ok=True)
        (etc / "resolv.conf").write_text("nameserver 192.0.2.1\n")
        c = dict(c, host="entry.test", base="https://sub.test/az")
        log = Path("isp-dns.log").resolve()
        with service("dnsmasq", "-k", "--no-resolv", "--no-hosts", "--bind-interfaces",
                     "--user=root", "--log-queries", "--log-facility=" + str(log),
                     "--interface=sb-gw", "--except-interface=lo", "--address=/entry.test/192.0.2.1",
                     "--address=/direct.test/93.184.216.35",
                     "--address=/fallback.test/93.184.216.35"), \
             service("systemd-socket-activate", "-l", "192.0.2.1:443",
                     "/usr/lib/systemd/systemd-socket-proxyd", "127.0.0.1:443"):
            for phase in ("initial", "reconnect", "offline", "silent", "custom"):
                if phase == "initial":
                    download(c, u, nets)
                    run(binary, "check", "-c", "remote.json")
                if phase == "custom":
                    user = dict(u, transport={"singbox": ["firefox", False]})
                    changed = dict(c, users={n: user if v["az"] == u["az"] else v for n, v in c["users"].items()})
                    download(changed, user, nets)
                    run(binary, "check", "-c", "remote.json")
                if phase == "reconnect":
                    # Remove the literal route. The blocked name still uses
                    # server-side mapping, even with the phone's cached FakeIP.
                    download(c, u, [net for net in nets if net != "93.184.216.34/32"])
                outage = ["OUTPUT", "-d", "192.0.2.1", "-p", "tcp", "--dport", "443", "-j", "REJECT"]
                where = ns
                if phase == "silent":
                    # Leave REALITY up, silently discard only AZ DNS after DNAT.
                    where = []
                    outage = ["INPUT", "-s", p.addr(c, "az"), "-p", "udp", "--dport", "53", "-j", "DROP"]
                with service(*ns, binary, "run", "-c", "remote.json") as proc:
                    for _ in range(80):
                        if proc.poll() is not None:
                            raise RuntimeError("sing-box failed to start")
                        if "172.19.0.1/" in run(*ns, "ip", "-4", "addr"):
                            break
                        time.sleep(.1)
                    else:
                        raise TimeoutError("sing-box TUN")
                    probe_cmd = [*ns, "python3", "-B", str(Path(__file__).resolve()), p.addr(c, "az")]
                    if phase in ("offline", "silent"):
                        run(*probe_cmd, "prime")
                        run(*where, "iptables", "-I", *outage)
                        try:
                            print(run(*probe_cmd, phase, timeout=35), flush=True)
                            if phase == "silent":
                                counts = run("iptables", "-nvxL", "INPUT", "1")
                                assert int(counts.splitlines()[-1].split()[0]) > 0, counts
                        finally:
                            run(*where, "iptables", "-D", *outage)
                        print(run(*probe_cmd, "restored"), flush=True)
                        assert proc.poll() is None
                    else:
                        print(run(*probe_cmd, phase), flush=True)
            # The device may look up its entry, but no application name should
            # reach the ISP. Only after checking the log, query it as a control.
            queries = [line for line in log.read_text().splitlines() if "query[" in line]
            assert any("entry.test" in line for line in queries), queries
            assert not any(name in line for line in queries for name in
                           ("cold.direct.test", "fallback.test", "warm.test", "blocked.test")), queries
            for name in ("cold.direct.test", "fallback.test"):
                answer, = probe.addresses(probe.lookup("192.0.2.1", "192.0.2.1", name, False))
                assert str(answer) == "93.184.216.35"
            print("No application lookup at ISP during outages. Control DNS gives the same direct IP "
                  "for names that require opposite routes.", flush=True)
    finally:
        run("ip", "netns", "del", "sb-phone")


if __name__ == "__main__":
    phone(*sys.argv[1:])
