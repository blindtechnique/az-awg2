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
import subscription_port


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
    data = json.loads(m.build(dict(c, base=c.get("base") or "https://sub.test/az"), nets, m.XR)[m.FEED])

    def subscription(target):
        return feed.render(data, data[m.mobile_path(c, u, "xhttp-" + target)])

    az_only, = subscription("happ-az")
    combined, full = subscription("happ")
    assert combined == az_only
    ng_az, ng_full = subscription("v2rayng-both")
    assert ng_az == subscription("v2rayng") and ng_full == subscription("v2rayng-vpn")
    m.check(m.XR, ng_full)
    m.check(m.XR, cfg)
    path = tmp / "dual.json"
    path.write_text(json.dumps(cfg))
    tmp.chmod(0o755)
    core = start(*ns, "setpriv", "--reuid=nobody", "--regid=nogroup", "--clear-groups",
                 "xray", "run", "-c", str(path))
    for outside, inside in ([(c["port"], 14443)] if c["port"] else []) + [(public, inner)]:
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

    if not c["port"]:
        assert public == 443 and m.ENTRY not in generated
        assert all(item.get("xhttp_port") == 443 for k, item in data.items() if k.startswith("/"))
        for target in ("happ", "v2rayng"):
            mobile = az_only if target == "happ" else subscription(target)
            with session(start, mobile, target):
                blocked, = app_dns("blocked.test")
                direct, = app_dns("direct.test", tcp=True)
                assert fetch(str(blocked)) == udp_echo(str(blocked)) == p.addr(c, "az")
                assert fetch(str(direct)) == "93.184.216.1"
                for ping in sessions:
                    ping()
        with session(start, full, "full"):
            assert fetch(SITE) == p.addr(c, "vpn")
        with session(start, ng_full, "ng-full"):
            assert fetch(SITE) == p.addr(c, "vpn")
        print("XHTTP alone on TCP 443, Happ, v2rayNG, split, full and AWG OK", flush=True)
        return

    tcp = p.client(c, u, "vpn", nets)
    tcp["inbounds"][0]["port"] = 10812
    vpn, az = p.addr(c, "vpn"), p.addr(c, "az")
    with session(start, tcp, "legacy"), ExitStack() as stack:
        old = hold(stack, 10812, vpn)
        if c.get("tls_port"):
            with open("/etc/hosts", "a") as hosts:
                hosts.write("\n127.0.0.1 sub.test\n")
            n.run("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                  "-subj", "/CN=Offline CA", "-addext", "basicConstraints=critical,CA:TRUE",
                  "-keyout", "ca.key", "-out", "ca.crt")
            n.run("openssl", "req", "-new", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=sub.test",
                  "-addext", "subjectAltName=DNS:sub.test", "-keyout", "own.key", "-out", "own.csr")
            n.run("openssl", "x509", "-req", "-in", "own.csr", "-CA", "ca.crt", "-CAkey", "ca.key",
                  "-copy_extensions", "copy", "-out", "own.crt", "-days", "1")
            trust = tmp/"trust.pem"
            trust.write_bytes((tmp/"cert").read_bytes() + (tmp/"ca.crt").read_bytes())
            os.environ["SSL_CERT_FILE"] = str(trust)
            conf = subscription_port.config(c, [443], c["tls_port"]).decode()
            conf = conf.replace("/etc/letsencrypt/live/sub.test/fullchain.pem", str(tmp/"own.crt"))
            conf = conf.replace("/etc/letsencrypt/live/sub.test/privkey.pem", str(tmp/"own.key"))
            conf = conf.replace("error_log /dev/null crit;", "error_log stderr info;")
            path = tmp/"nginx.conf"
            path.write_text(f"daemon off; pid {tmp}/nginx.pid; events {{}} http {{\n{conf}\n}}")
            nginx = start("nginx", "-p", str(tmp), "-c", str(path))
            wait_port(443, nginx)
            subscription_port.check_tls(c)
            tls_az, tls_full = feed.render(data, data[m.mobile_path(c, u, "tls-happ")])
            tls_ng = feed.render(data, data[m.mobile_path(c, u, "tls-v2rayng")])
            ng_pair = feed.render(data, data[m.mobile_path(c, u, "tls-v2rayng-both")])
            tls_ng_full = feed.render(data, data[m.mobile_path(c, u, "tls-v2rayng-vpn")])
            assert ng_pair == [tls_ng, tls_ng_full]
            for client in (tls_az, tls_ng, tls_full, tls_ng_full):
                m.check(m.XR, client)
                # Only the isolated test trusts this temporary CA. Keep hostname verification enabled.
                tls = client["outbounds"][0]["streamSettings"]["tlsSettings"]
                tls["certificates"] = [dict(usage="verify", certificateFile=str(tmp/"ca.crt"))]
            for client in (tls_az, tls_ng):
                stream = client["outbounds"][0]["streamSettings"]
                assert stream["security"] == "tls" and "realitySettings" not in stream
                assert stream["tlsSettings"]["serverName"] == "sub.test"
                with session(start, client, "own"):
                    blocked, = app_dns("blocked.test")
                    direct, = app_dns("direct.test", tcp=True)
                    assert fetch(str(blocked)) == udp_echo(str(blocked)) == az
                    assert fetch(str(direct)) == "93.184.216.1"
                    exchange(old, vpn)
            with session(start, tls_full, "own-full"):
                assert fetch(SITE) == vpn
            with session(start, tls_ng_full, "own-ng-full"):
                assert fetch(SITE) == vpn
                exchange(old, vpn)
            wrong = deepcopy(tls_full)
            wrong["outbounds"][0]["streamSettings"]["tlsSettings"]["serverName"] = "invalid.test"
            with session(start, wrong, "wrong-cert"):
                fetch(SITE, False)
            print("Own-domain XHTTP TLS, certificate rejection, split and full alongside REALITY OK", flush=True)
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

        with session(start, ng_full, "ng-full"):
            assert fetch(DIRECT) == udp_echo(DIRECT) == vpn
            exchange(old, vpn)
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
