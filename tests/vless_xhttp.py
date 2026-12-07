"""Offline XHTTP + REALITY experiment. Never install these listeners on a live host."""
from contextlib import contextmanager, ExitStack
from copy import deepcopy
import http.client
import ipaddress
import json
import os
import socket
import time

import feed
import manage as m
import network as n
import profiles as p
import probe
import units


TAG = p.XHTTP
SITE = "93.184.216.34"
DIRECT = "93.184.216.35"


def wait_port(port, proc):
    for _ in range(100):
        assert proc.poll() is None, f"listener {port} exited"
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=.2):
                return
        except OSError:
            time.sleep(.05)
    raise AssertionError(f"listener {port} unavailable")


@contextmanager
def session(start, cfg, name):
    m.check(m.XR, cfg)
    path = name + ".json"
    with open(path, "w") as f:
        json.dump(cfg, f)
    proc = start("xray", "run", "-c", path)
    try:
        wait_port(cfg["inbounds"][0]["port"], proc)
        yield
    finally:
        proc.terminate()
        proc.wait(timeout=5)


def exchange(sock, source):
    sock.sendall(b"GET /hold HTTP/1.1\r\nHost: lab.test\r\n\r\n")
    with http.client.HTTPResponse(sock) as reply:
        reply.begin()
        assert reply.status == 200 and reply.read().decode() == source


def hold(stack, port, source):
    sock = stack.enter_context(socket.create_connection(("127.0.0.1", port), timeout=8))
    sock.sendall(b"\5\1\0")
    assert probe.exact(sock, 2) == b"\5\0"
    sock.sendall(b"\5\1\0\1" + socket.inet_aton(SITE) + (8080).to_bytes(2, "big"))
    assert probe.exact(sock, 10)[:4] == b"\5\0\0\1"
    exchange(sock, source)
    return sock


def exercise(c, u, nets, cfg, tmp, start, sessions, fetch, app_dns, udp_echo):
    if os.getenv("AZ_TEST_QUIC"):
        from vless_quic import exchange as quic
    else:
        quic = None
    ns = ["ip", "netns", "exec", n.NS]
    backend = p.addr(c, "transit")
    public, inner = c["xhttp_port"], p.backends(c)[TAG]
    generated = units.units(c)
    assert f"ListenStream=0.0.0.0:{public}\n" in generated[units.XSOCKET]
    assert f"systemd-socket-proxyd {backend}:{inner}\n" in generated[units.XPROXY]
    data = json.loads(m.build(dict(c, base="https://sub.test/az"), nets, m.XR)[m.FEED])

    def subscription(target):
        return feed.render(data, data[m.mobile_path(c, u, "xhttp-" + target)])

    az_only, = subscription("happ-az")
    combined, full = subscription("happ")
    assert combined == az_only
    m.check(m.XR, cfg)
    path = tmp / "dual.json"
    path.write_text(json.dumps(cfg))
    tmp.chmod(0o755)
    core = start(*ns, "setpriv", "--reuid=nobody", "--regid=nogroup", "--clear-groups",
                 "xray", "run", "-c", str(path))
    for outside, inside in ((443, 14443), (public, inner)):
        bridge = start("systemd-socket-activate", "-l", f"127.0.0.1:{outside}",
                       "/usr/lib/systemd/systemd-socket-proxyd", f"{backend}:{inside}")
        wait_port(outside, bridge)
    for _ in range(80):
        assert core.poll() is None
        if ":10085" in n.run(*ns, "ss", "-Hln"):
            break
        time.sleep(.05)
    else:
        raise AssertionError("Xray API did not start")

    tcp = p.client(c, u, "vpn", nets)
    tcp["inbounds"][0]["port"] = 10812
    vpn, az = p.addr(c, "vpn"), p.addr(c, "az")
    with session(start, tcp, "legacy"), ExitStack() as stack:
        old = hold(stack, 10812, vpn)
        for target in ("happ", "v2rayng"):
            mobile = az_only if target == "happ" else subscription(target)
            pool = ipaddress.ip_network(mobile["fakedns"][0]["ipPool"])
            before = m.counters()
            with session(start, mobile, target):
                blocked, = app_dns("blocked.test")
                direct, = app_dns("direct.test", tcp=True)
                assert blocked in pool and direct in pool and direct != blocked
                assert fetch(str(blocked)) == udp_echo(str(blocked)) == az
                assert fetch(str(direct)) == udp_echo(str(direct)) == "93.184.216.1"
                if quic:
                    quic(str(blocked))
                fetch(str(pool[-2]), False)
                exchange(old, vpn)
                for ping in sessions:
                    ping()
            after = m.counters()
            for direction in ("uplink", "downlink"):
                key = "user>>>alice@az>>>traffic>>>" + direction
                assert after[key] > before.get(key, 0)
            print(target, "XHTTP FakeDNS, split TCP/UDP, stale IP rejection and counters OK", flush=True)

        wrong = deepcopy(full)
        wrong["outbounds"][0]["streamSettings"]["xhttpSettings"]["path"] = "/unknown/"
        with session(start, wrong, "wrong-path"):
            fetch(SITE, False)
        baseline = m.meter("alice", 0, ("lab", m.counters()), None)
        with session(start, full, "full"), ExitStack() as streams:
            assert fetch(DIRECT) == udp_echo(DIRECT) == vpn
            if quic:
                quic(SITE)
            fetch("127.0.0.1", False)
            active = [hold(streams, 10808, vpn) for _ in range(6)]
            count = len(n.run("ss", "-Hnt", "state", "established", f"dport = :{public}").splitlines())
            assert 1 <= count <= 2, count
            for sock in active:
                exchange(sock, vpn)
            print(f"Full XHTTP TCP/UDP OK, 6 live streams over {count} TCP connection(s)", flush=True)
        delta = m.meter("alice", 0, ("lab", m.counters()), baseline)
        assert delta["up"] > 0 and delta["down"] > 0

        # Remove XHTTP access only. Always use a fresh client for the denial test.
        m.api("rmu", "-tag=" + TAG, "--", "alice@vpn")
        remaining = json.loads(m.api("inbounduser", "-tag=" + TAG))["users"]
        assert [row["email"] for row in remaining] == ["alice@az"]
        with session(start, full, "revoked"):
            fetch(SITE, False)
        with ExitStack() as fresh:
            hold(fresh, 10812, vpn)
        exchange(old, vpn)
        inbound = deepcopy(cfg["inbounds"][1])
        inbound["settings"]["clients"] = [row for row in inbound["settings"]["clients"]
                                           if row["email"] == "alice@vpn"]
        m.api("adu", "stdin:", data=json.dumps(dict(inbounds=[inbound])))
        with session(start, full, "renewed"):
            assert fetch(SITE) == vpn
        exchange(old, vpn)
        assert core.poll() is None
        print("XHTTP revoke and renewal, old and fresh TCP Reality sessions OK", flush=True)
        if quic:
            print("QUIC over XHTTP OK for both split profiles and full VPN", flush=True)
