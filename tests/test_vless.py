"""Offline regression tests. No root, active services, network or real secrets."""
import asyncio
import base64
import copy
import contextlib
import http.client
import io
import ipaddress
import json
import os
from pathlib import Path
import select
import socket
import ssl
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch, AsyncMock
from types import SimpleNamespace
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "vless"), str(ROOT / "bot")]
import aiogram_stub
aiogram_stub.install()
os.environ.update(AWG_BOT_TOKEN="123456:AAstub", AWG_BOT_ADMINS="42", AWG_SERVICES_ENV="/nonexistent")
import awg_bot as bot
import android_profile as android
import feed
import options
import setup_vless
import subscription_port as https
import manage as m
import network as n
import profiles as p
import units
import upstream


def fixture():
    secret = bytes(range(32))
    public = subprocess.check_output(["openssl", "pkey", "-inform", "DER", "-pubout", "-outform", "DER"],
                                    input=bytes.fromhex("302e020100300506032b656e04220420") + secret)[-32:]
    def key(data):
        return base64.urlsafe_b64encode(data).decode().rstrip("=")
    return dict(version=1, host="vpn.example", sni="tls.example", port=38443, base="https://sub.example/az",
                fake="198.18.0.0/15", az="172.29.240.0/24", vpn="172.28.240.0/24",
                transit="192.168.240.0/30", private=key(secret), public=key(public), sid="a"*16, users={"alice": p.new_user()})


class Profiles(unittest.TestCase):
    def setUp(self):
        self.c = fixture()
        self.u = self.c["users"]["alice"]

    def test_restore_review_compares_actual_access_without_secrets(self):
        c = self.c
        self.assertEqual(m.restore_report(c, copy.deepcopy(c))["grant_or_restore"], [])
        self.assertEqual(m.restore_report(None, c)["grant_or_restore"], ["alice"])
        for changes in (dict(private="x"*43), dict(old_sni=["old.example"]),
                        dict(old_ports=[14444]), dict(old_ids=["ab"*8]),
                        dict(subscription_key="01"*32)):
            report = m.restore_report(c, dict(c, **changes))
            self.assertEqual(report["grant_or_restore"], ["alice"])
            for secret in (c["private"], self.u["token"], self.u["az"], c["sid"]):
                self.assertNotIn(secret, json.dumps(report))
        for changes in (dict(token="e"*64), dict(expires=1), dict(vpn=p.new_user()["vpn"]),
                        dict(quota=dict(limit=5, up=4, down=1))):
            now = dict(c, users={"alice": dict(self.u, **changes)})
            self.assertEqual(m.restore_report(now, c)["grant_or_restore"], ["alice"])
        expired = dict(c, users={"alice": dict(self.u, expires=1)})
        self.assertEqual(m.restore_report(c, expired)["grant_or_restore"], [])

    def test_reality_probe_negotiates_and_checks_retained_names(self):
        with tempfile.TemporaryDirectory() as d:
            key, cert = Path(d)/"key", Path(d)/"cert"
            subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                            "-keyout", key, "-out", cert, "-subj", "/CN=target.test",
                            "-addext", "subjectAltName=DNS:target.test,DNS:valid-old.test"],
                           check=True, stderr=subprocess.DEVNULL)

            def check(name="target.test", old=(), *, alpn="h2", group="X25519", tls12=False, trust=True):
                ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                ctx.load_cert_chain(cert, key)
                ctx.set_alpn_protocols([alpn])
                ctx.set_ecdh_curve(group)
                if tls12:
                    ctx.maximum_version = ssl.TLSVersion.TLSv1_2
                with socket.socket() as listener:
                    listener.bind(("127.0.0.1", 0))
                    listener.listen()
                    listener.settimeout(3)

                    def serve():
                        for _ in range(1 + len(old)):
                            with listener.accept()[0] as raw, contextlib.suppress(ssl.SSLError):
                                ctx.wrap_socket(raw, server_side=True).close()

                    address = socket.getaddrinfo(*listener.getsockname(), socket.AF_INET, socket.SOCK_STREAM)
                    worker = threading.Thread(target=serve)
                    worker.start()
                    try:
                        with patch.dict(os.environ, SSL_CERT_FILE=str(cert if trust else key)), \
                                patch.object(socket, "getaddrinfo", return_value=address):
                            return options.check_sni(name, old)
                    finally:
                        worker.join(4)
                        self.assertFalse(worker.is_alive())

            report = check(old=["valid-old.test", "invalid-old.test"])
            self.assertEqual(report["alpn"], "h2")
            self.assertEqual(len(report["warnings"]), 1)
            self.assertIn("invalid-old.test", report["warnings"][0])
            for kwargs in (dict(name="wrong.test"), dict(trust=False), dict(tls12=True),
                           dict(group="prime256v1"), dict(alpn="http/1.1")):
                with self.subTest(**kwargs), self.assertRaises(ValueError):
                    check(**kwargs)

    def test_alt(self):
        c = self.c
        self.assertEqual(n.allocate(ipaddress.ip_network("172.29.0.0/16"), [ipaddress.ip_network(c["az"])], "az"), "172.29.239.0/24")

    def test_pool_roles_and_conflicts(self):
        net = ipaddress.ip_network
        def dns(cidr, dst="127.1.1.1"):
            return "".join(f"-A PREROUTING -s {cidr} -p {proto} -m {proto} --dport 53 "
                           f"-j DNAT --to-destination {dst}:53\n" for proto in ("tcp", "udp"))
        def pools(nat):
            return upstream.client_pools(net("10.74.0.0/17"), net("172.22.0.0/20"), nat)
        az = dns("10.74.0.0/18")
        self.assertEqual(pools(az)["vpn"], net("10.74.64.0/18"))
        self.assertEqual(pools(az + dns("10.74.80.0/20", "127.2.2.2"))["vpn"], net("10.74.80.0/20"))
        for bad in ("", az.splitlines()[0], az.replace("-s ", "! -s "), az + dns("10.74.64.0/18"),
                    dns("10.74.0.0/20"), dns("10.77.0.0/18"), az + dns("10.74.0.0/20", "127.2.2.2"),
                    az + dns("0.0.0.0/0", "127.2.2.2")):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                pools(bad)
        with self.assertRaises(ValueError):
            pools(az + dns("10.74.64.0/18", "127.2.2.2").replace("-s ", "-i eth0 -s "))
        reserved = n.awg_networks("AZ3_SUBNET=10.74.3\nVPN31_SUBNET=10.74.65", pools(az))
        self.assertEqual(list(reserved), [net("10.74.3.0/24"), net("10.74.65.0/24")])
        with self.assertRaises(ValueError):
            list(n.awg_networks("VPN_SUBNET=10.74.2", pools(az)))
        pool = net("10.74.0.0/22")
        self.assertEqual(n.allocate(pool, [net("10.74.3.1"), net("10.74.0.0/23")], "az"), "10.74.2.0/24")
        with self.assertRaises(ValueError):
            n.allocate(pool, [pool], "az")

    def test_dynamic_mapping_validation(self):
        def match(field, value):
            return {"match": {"left": upstream.field(field), "op": "==", "right": value}}

        chain = upstream.CHAIN
        base = dict(family="ip", table="nat")
        entry = dict(base, chain="PREROUTING", handle=1, expr=[
            match("saddr", {"prefix": {"addr": "10.28.0.0", "len": 15}}),
            match("daddr", {"prefix": {"addr": "10.30.0.0", "len": 15}}),
            {"counter": {}}, {"jump": {"target": chain}}])
        row = dict(base, chain=chain, handle=2, expr=[
            match("daddr", "10.30.0.7"), {"counter": {}}, {"xt": {"type": "target", "name": "DNAT"}}])
        items = [{"chain": dict(base, name="PREROUTING", type="nat", hook="prerouting", prio=-100)},
                 {"chain": dict(base, name=chain)}, {"rule": entry}]
        nat = (":ANTIZAPRET-MAPPING - [0:0]\n"
               "-A PREROUTING -s 10.28.0.0/15 -d 10.30.0.0/15 -j ANTIZAPRET-MAPPING\n")
        self.assertEqual(upstream.detect(items, nat)[:3], ("iptables-chain", ipaddress.ip_network("10.28.0.0/15"), "10.30.0.0/15"))
        items.append({"rule": row})
        nat += "-A ANTIZAPRET-MAPPING -d 10.30.0.7/32 -j DNAT --to-destination 93.184.216.34"
        for action in ({"xt": {"type": "target", "name": "DNAT"}}, {"dnat": {"addr": "93.184.216.34"}}):
            row["expr"][-1] = action
            verified = upstream.detect(items, nat)[3]
            n.ports.check(None, 443, items, verified)
            with self.assertRaises(ValueError):
                upstream.detect(items, nat + ":443")
            with self.assertRaises(ValueError):
                upstream.detect(items + [{"rule": entry}], nat)
            with self.assertRaises(ValueError):
                upstream.detect(items, nat.replace("10.30.0.7", "10.32.0.7"))
        row["expr"][-1]["dnat"]["port"] = 443
        with self.assertRaises(ValueError):
            upstream.detect(items, nat)
        with self.assertRaises(ValueError):
            upstream.detect([], "")

    def test_warp_snat(self):
        nat = "-A POSTROUTING -m mark --mark 0x4/0x6 -o warp-vpn -j MASQUERADE"
        self.assertTrue(upstream.snat_present(nat, "warp-vpn", "10.28.240.2", "0x4"))
        self.assertFalse(upstream.snat_present(nat, "warp-vpn", "10.28.240.2", "0x2"))
        self.assertFalse(upstream.snat_present(nat, "outside", "10.28.240.2", "0x4"))
        self.assertFalse(upstream.snat_present(nat + " -p udp", "warp-vpn", "10.28.240.2", "0x4"))

    def test_wrong_warp_route_is_visible(self):
        report = {"policies": [dict(mode="az", table="13335", mark="0x2",
                                   default_devices=["warp-antizapret"], snat_devices=["warp-antizapret"])]}

        def lookup(*args):
            self.assertIn("172.29.240.2", args)
            self.assertIn("0x2", args)
            return json.dumps([{"dev": "eth0"}])

        upstream.check_routes(lookup, self.c, n.DEV, report)
        self.assertFalse(report["policies"][0]["route_and_nat"])
        with self.assertRaises(ValueError):
            upstream.check_routes(lookup, self.c, n.DEV, report, "az")

    def test_ports(self):
        for rule in ("-A PREROUTING -p tcp --dport 443 -j DNAT --to :50443",
                     "tcp dport { 80, 440-445 } redirect to :50443"):
            self.assertTrue(n.redirected(rule, 443))
            self.assertFalse(n.redirected(rule, 8443))
        self.assertFalse(n.redirected("udp dport 443 redirect to :50443", 443))
        self.assertIn("38443", units.units(self.c)[m.ENTRY])

    def test_nat_scope_and_sets(self):
        rule = dict(family="ip", table="antizapret", chain="mapping_hook", handle=12, expr=[
            {"match": {"left": {"payload": {"protocol": "tcp", "field": "dport"}},
                       "op": "in", "right": "@incoming"}},
            {"redirect": {"port": 9443}}])
        chain = dict(family="ip", table="antizapret", name="mapping_hook", hook="prerouting")

        def nft(*args):
            rows = [{"chain": chain}, {"rule": rule}] if args[-1] == "ruleset" else [
                {"set": {"name": "incoming", "elem": [80, {"range": [8440, 8444]}]}}]
            return json.dumps({"nftables": rows})

        items = [{"chain": chain}, {"rule": rule}]
        with self.assertRaises(ValueError):
            n.ports.check(nft, 8443, items, set())
        n.ports.check(nft, 8445, items, set())
        chain["hook"] = "output"
        n.ports.check(nft, 8443, items, set())
        chain["hook"] = "prerouting"
        rule["expr"].pop(0)
        with self.assertRaises(ValueError):
            n.ports.check(nft, 8443, items, set())

    def test_separation(self):
        c, u = self.c, self.u
        with patch.object(n, "discover", return_value=[c["fake"]]):
            result = m.export(c, "alice")
        self.assertNotIn(c["private"], str(result))
        self.assertNotIn(u["vpn"], str(result["az"]))
        self.assertNotIn(u["az"], str(result["vpn"]))
        self.assertIn("@vpn.example:38443?", result["link"])
        self.assertEqual(result["az"]["dns"]["servers"], [{"address": "172.29.240.1", "timeoutMs": 10000}])
        vpn = result["vpn"]
        self.assertTrue({"inbounds", "outbounds", "routing"} <= vpn.keys())
        self.assertEqual(vpn["remarks"], "VPN (full)")
        self.assertEqual(vpn["routing"]["rules"], [])
        self.assertEqual(vpn["outbounds"][0]["tag"], "proxy")
        self.assertNotIn("routing", p.client(c, u, "vpn", [c["fake"]]))
        self.assertEqual([o["sendThrough"] for o in p.server(c)["outbounds"][-2:]],
                         ["172.29.240.2", "172.28.240.2"])

    def test_android_is_opt_in(self):
        c = dict(self.c, fake="10.30.0.0/15", az="10.29.240.0/24")
        nets = [c["fake"], "93.184.216.34/32"]
        classic = p.client(c, self.u, "az", nets)
        original = copy.deepcopy(classic)
        for target in android.TARGETS:
            cfg = android.android(classic, target)
            self.assertEqual(cfg["remarks"], "AntiZapret")
            self.assertEqual(cfg["fakedns"][0]["ipPool"], "198.18.0.0/15")
            self.assertEqual(cfg["dns"]["servers"][1]["address"], "10.29.240.1")
            self.assertEqual(cfg["outbounds"][0], original["outbounds"][0])
            self.assertNotIn(self.u["vpn"], str(cfg))
            self.assertNotIn(c["private"], str(cfg))
            expected = {"happ": ["socks", "http"], "v2rayng": ["socks"], "v2rayng-tun": ["socks", "tun"]}
            self.assertEqual([i["protocol"] for i in cfg["inbounds"]], expected[target])
            for inbound in cfg["inbounds"]:
                self.assertIn("fakedns", inbound["sniffing"]["destOverride"])
            self.assertEqual(cfg["routing"]["rules"][0], original["routing"]["rules"][0])
            self.assertEqual(classic, original)
        with self.assertRaises(ValueError):
            android.android(p.client(c, self.u, "vpn", nets), "happ")
        with self.assertRaises(ValueError):
            android.android(cfg, "happ")
        with self.assertRaises(ValueError):
            android.local_pool(["198.18.0.0/15", "240.18.1.0/24"], c["host"])

    def test_android_offline(self):
        classic = p.client(self.c, self.u, "az", [self.c["fake"]])
        with tempfile.TemporaryDirectory() as folder:
            src, dst = (Path(folder) / n for n in ("classic.json", "phone.json"))
            src.write_text(json.dumps(classic), encoding="utf-8-sig")
            cmd = [sys.executable, android.__file__, src, "happ", dst]
            subprocess.run(cmd, check=True)
            self.assertEqual(json.loads(dst.read_bytes()), android.android(classic, "happ"))
            self.assertEqual(dst.stat().st_mode & 0o077, 0)
            self.assertNotEqual(subprocess.run(cmd, capture_output=True).returncode, 0)
            vpn = Path(folder) / "vpn.json"
            vpn.write_text(json.dumps(p.client(self.c, self.u, "vpn", [])))
            pair = Path(folder) / "pair.json"
            subprocess.run(cmd[:-1] + [pair, "--vpn", vpn], check=True)
            az, full = json.loads(pair.read_bytes())
            self.assertEqual(az, json.loads(dst.read_bytes()))
            self.assertEqual(full["outbounds"], json.loads(vpn.read_bytes())["outbounds"])
            self.assertNotIn("fakedns", full)
            with patch.object(n, "discover", return_value=[self.c["fake"]]):
                exported = m.export(self.c, "alice")["vpn"]
            self.assertEqual(android.happ_pair(az, exported), [az, full])
            exported["routing"]["rules"].append({"outboundTag": "direct", "network": "tcp"})
            with self.assertRaises(ValueError):
                android.happ_pair(az, exported)
            flagged = Path(folder) / "flagged.json"
            subprocess.run(cmd[:-1] + [flagged, "--vpn", vpn, "--happ-flag", "CZ"], check=True)
            self.assertEqual(json.loads(flagged.read_bytes()),
                             [dict(az, remarks="🇨🇿 AntiZapret"), dict(full, remarks="🇨🇿 VPN (full)")])
            for cfg in (az, full):
                self.assertEqual([(i["listen"], i["port"]) for i in cfg["inbounds"]],
                                 [("127.0.0.1", 10808), ("127.0.0.1", 10809)])

    def test_phone_preview(self):
        az = android.android(p.client(self.c, self.u, "az", [self.c["fake"]]), "happ")
        profiles = android.happ_pair(az, p.client(self.c, self.u, "vpn", []))
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "happ.json"
            path.write_text(json.dumps(profiles))
            cmd = [sys.executable, "-I", feed.__file__, "--preview", path]
            with subprocess.Popen(cmd, stdout=subprocess.PIPE, text=True) as proc:
                try:
                    self.assertTrue(select.select([proc.stdout], [], [], 5)[0])
                    proc.stdout.readline()
                    url = urlsplit(proc.stdout.readline().strip())
                    self.assertEqual((url.scheme, url.hostname), ("http", "127.0.0.1"))
                    self.assertRegex(url.path, r"^/[0-9a-f]{64}$")
                    for method, route, status in (("HEAD", url.path, 200), ("GET", url.path, 200),
                                                  ("GET", "/happ.json", 404), ("GET", "/", 404)):
                        with contextlib.closing(http.client.HTTPConnection(url.hostname, url.port, timeout=3)) as conn:
                            conn.request(method, route)
                            response = conn.getresponse()
                            self.assertEqual(response.status, status)
                            body = response.read()
                            if status == 200:
                                self.assertIn("no-store", response.getheader("Cache-Control"))
                                self.assertEqual(response.getheader("dns-from-json-enable"), "true")
                                if method == "HEAD":
                                    self.assertEqual(body, b"")
                                else:
                                    self.assertEqual(json.loads(body), profiles)
                finally:
                    proc.terminate()

    def test_reject(self):
        for text in ("", "garbage", ", 198.18.0.0/15, 0.0.0.0/0"):
            with self.assertRaises(ValueError):
                p.routes(text, self.c["fake"])
        for changes in (dict(public="B"*43), dict(base="http://plain.example"), dict(port=70000), dict(sni="x\nbad"),
                        dict(users={"../x": self.u}), dict(users={"a": self.u, "b": self.u})):
            with self.assertRaises(ValueError):
                p.validate(dict(self.c, **changes))

    @patch.object(m, "check")
    def test_refresh_expiry(self, check):
        c = self.c
        old = m.build(c, [c["fake"]], None)
        new = m.build(c, [c["fake"], "1.2.3.0/24"], None)
        self.assertNotEqual(old[m.FEED], new[m.FEED])
        self.assertEqual(old[m.SERVER], new[m.SERVER])
        self.u["expires"] = 1
        expired = m.build(c, [c["fake"]], None)
        self.assertEqual(json.loads(expired[m.FEED]), {})
        self.assertNotIn(self.u["az"].encode(), expired[m.SERVER])

    def test_feed(self):
        def get(path, until):
            a, b = socket.socketpair()
            with a, b:
                b.sendall(("GET /"+path+" HTTP/1.0\r\n\r\n").encode())
                template = p.client(self.c, {"az": ""}, "az", [self.c["fake"]])
                feed.Feed(a, ("127.0.0.1", 0), {"template": template, "/ok": dict(expires=until, uid=self.u["az"])})
                return b.recv(4096)
        self.assertIn(b"200 OK", get("ok", 0))
        self.assertIn(self.u["az"].encode(), get("ok", 0))
        self.assertNotIn(self.u["vpn"].encode(), get("ok", 0))
        self.assertIn(b"no-store", get("ok", 0))
        self.assertIn(b"404", get("old", 0))
        self.assertIn(b"404", get("ok", 1))

    def test_happ_experiments_are_per_subscription(self):
        c = self.c
        del c["users"]["alice"]["happ_fingerprint"]  # pre-upgrade account
        c["users"]["bob"] = p.new_user()
        data = json.loads(m.build(c, [c["fake"]], None, verify=False)[m.FEED])
        path = m.mobile_path(c, c["users"]["alice"], "happ")
        before = {k: feed.render(data, v) for k, v in data.items() if k.startswith("/")}
        links = json.dumps({"happ": "https://sub.example/az" + path})
        with tempfile.TemporaryDirectory() as tmp, patch.object(feed, "ETC", Path(tmp)), \
                patch("subprocess.check_output", return_value=links):
            folder = Path(tmp) / "happ-experiments"
            feed.toggle("alice", "on")
            feed.select_experiments(data, folder)
            baseline = feed.render(data, data[path])
            feed.toggle("alice", "on", tls=True)
            feed.select_experiments(data, folder)
            for k, original in before.items():
                got = feed.render(data, data[k])
                if k != path:
                    self.assertEqual(got, original)
                    continue
                self.assertEqual(got[:4], baseline)
                self.assertEqual(len(got), 8)
                for trial, source, fp in zip(got[4:], original * 2, ("firefox", "firefox", "safari", "safari")):
                    self.assertIn(fp.title(), trial["remarks"])
                    trial["remarks"] = source["remarks"]
                    reality = trial["outbounds"][0]["streamSettings"]["realitySettings"]
                    self.assertEqual(reality["fingerprint"], fp)
                    reality["fingerprint"] = "chrome"
                    self.assertEqual(trial, source)
            feed.toggle("alice", "firefox", tls=True)
            feed.select_experiments(data, folder)
            limited = feed.render(data, data[path])
            self.assertEqual(limited[:4], baseline)
            self.assertEqual([feed.reality(x)["fingerprint"] for x in limited[4:]], ["firefox"] * 2)
            self.assertEqual(len(limited), 6)
            feed.toggle("alice", "off", tls=True)
            feed.select_experiments(data, folder)
            self.assertEqual(feed.render(data, data[path]), baseline)
            for action in ("on", "on", "off", "off"):
                feed.toggle("alice", action)
                feed.select_experiments(data, folder)
                for k, original in before.items():
                    got = feed.render(data, data[k])
                    if action == "off" or k != path:
                        self.assertEqual(got, original)
                        continue
                    self.assertEqual(got[:2], original)
                    tcp, mobile = got[2:]
                    self.assertEqual(tcp.pop("remarks"), "AntiZapret TCP (test)")
                    self.assertEqual(tcp["routing"]["rules"].pop(0),
                                     p.rule("deny", network="udp", port=443))
                    self.assertEqual(tcp, {k: v for k, v in original[0].items() if k != "remarks"})
                    self.assertEqual(mobile.pop("remarks"), "VPN Mobile (test)")
                    dialer = mobile["outbounds"].pop()
                    self.assertEqual(dialer["settings"]["fragment"]["packets"], "tlshello")
                    self.assertEqual(mobile["outbounds"][0]["streamSettings"].pop("sockopt"),
                                     {"dialerProxy": dialer["tag"]})
                    self.assertEqual(mobile, {k: v for k, v in original[1].items() if k != "remarks"})

    def test_mobile_feed_permissions(self):
        c = self.c
        c["users"]["bob"] = p.new_user()
        data = json.loads(m.build(c, [c["fake"]], None, verify=False)[m.FEED])
        self.assertNotIn(c["private"], str(data))
        original = copy.deepcopy(data)
        for user in c["users"].values():
            classic = feed.render(data, data["/" + user["token"]])
            self.assertEqual(classic, p.client(c, user, "az", [c["fake"]]))
            for target in android.TARGETS:
                path = m.mobile_path(c, user, target)
                self.assertNotIn(user["token"], path)
                result = feed.render(data, data[path])
                az = result[0] if target == "happ" else result
                expected = android.android(classic, target)
                if target == "happ":
                    pair = android.happ_pair(expected, p.client(c, user, "vpn", []))
                    for profile in pair:
                        feed.reality(profile)["fingerprint"] = "firefox"
                    self.assertEqual(result, pair)
                    self.assertEqual(feed.tls_trials(*result, mode="firefox"), [])
                else:
                    self.assertEqual(az, expected)
                self.assertNotIn(user["vpn"], str(az))
                for other in c["users"].values():
                    if other != user:
                        self.assertNotIn(other["az"], str(result))
                        self.assertNotIn(other["vpn"], str(result))
        self.assertEqual(data, original)
        self.assertEqual(m.subscriptions(dict(c, base=""), "alice"), {})
        conflict = json.loads(m.build(c, [c["fake"], "240.18.0.0/15"], None, verify=False)[m.FEED])
        self.assertIn("template", conflict)
        self.assertNotIn("mobile", conflict)
        self.assertIn(m.mobile_path(c, self.u, "vpn"), conflict)

    def test_full_only_requires_explicit_request(self):
        c, u = self.c, self.u
        path = m.mobile_path(c, u, "vpn")
        data = json.loads(m.build(c, [c["fake"]], None, verify=False)[m.FEED])
        self.assertRegex(path, r"^/[0-9a-f]{64}$")
        self.assertNotEqual(path, "/" + u["token"])
        uri = feed.render(data, data[path])
        self.assertEqual(uri.split("#")[0], p.link(c, u, "alice").split("#")[0])
        self.assertNotIn(u["az"], uri)
        with tempfile.TemporaryDirectory() as td, patch.object(m, "FEED", Path(td, "feed.json")):
            m.FEED.write_text(json.dumps(data))
            self.assertNotIn("vpn", m.subscriptions(c, "alice"))
            self.assertEqual(m.subscriptions(c, "alice", vpn_only=True),
                             {"vpn": c["base"] + path + "#sub.example%20%C2%B7%20VPN"})
            del data[path]
            m.FEED.write_text(json.dumps(data))
            self.assertEqual(m.subscriptions(c, "alice", vpn_only=True), {})

    def test_quota_baseline_restart_and_renewal(self):
        c, u = self.c, self.u
        self.assertEqual(m.parse_limit("0,5"), 512 * 1024**2)
        self.assertEqual(m.parse_limit("10MB"), 10 * 1024**2)
        for value in ("-1", "nan", "1e5", "1 2", "1%"):
            with self.assertRaises(ValueError):
                m.parse_limit(value)
        a = "user>>>alice@az>>>traffic>>>uplink"
        b = "user>>>alice@vpn>>>traffic>>>downlink"
        with patch.object(m, "quota_sample", return_value=("a"*32, {a: 100, b: 500})) as sample:
            m.change_access(c, "alice", "quota", "10B", 100)
            self.assertTrue(p.active(u))
            sample.return_value = ("a"*32, {a: 102, b: 504})
            m.collect_quotas(c)
            m.collect_quotas(c)
            self.assertEqual(m.usage(u["quota"]), dict(up=2, down=4, limit=10))
            sample.return_value = ("b"*32, {a: 3, b: 1})
            m.collect_quotas(c)
            self.assertFalse(p.active(u))
            m.change_access(c, "alice", "renew", "0", 100)
            self.assertFalse(p.active(u))
            m.change_access(c, "alice", "quota", "11B", 100)
            self.assertTrue(p.active(u))
            self.assertEqual(u["quota"]["down"], 5)
            m.change_access(c, "alice", "reset-quota", None, 100)
            self.assertEqual(m.usage(u["quota"]), dict(up=0, down=0, limit=11))
            m.change_access(c, "alice", "quota", "0", 100)
            self.assertNotIn("quota", u)
        u["expires"] = 50
        m.change_access(c, "alice", "renew", "2", 100)
        m.change_access(c, "alice", "renew", "3", 200)
        self.assertEqual(u["expires"], 100 + 5 * 86400)

    def test_per_client_transport(self):
        c, u = self.c, self.u
        c["users"]["bob"] = p.new_user()
        def rendered():
            data = json.loads(m.build(c, [c["fake"]], None, verify=False)[m.FEED])
            return {k: feed.render(data, v) for k, v in data.items() if k.startswith("/")}
        before = rendered()
        for key, value in (("happ", "safari:on"), ("v2rayng", "firefox:on"),
                           ("singbox", "chrome:off"), ("vpn", "edge:off")):
            m.change_access(c, "alice", "transport", key+":"+value, 0)
        with self.assertRaises(ValueError):
            m.change_access(c, "alice", "transport", "vpn:safari:on", 0)
        after = rendered()
        changed = {m.mobile_path(c, u, k) for k in (*m.SUBSCRIPTIONS, "vpn", "happ-az")}
        self.assertEqual({k for k in before if before[k] != after[k]}, changed)
        sb = after[m.mobile_path(c, u, "singbox")]
        self.assertEqual(sb["outbounds"][0]["tls"]["utls"]["fingerprint"], "chrome")
        self.assertNotIn("tls_record_fragment", str(sb))
        self.assertIn("fp=edge", after[m.mobile_path(c, u, "vpn")])
        for key in list(u["transport"]):
            m.change_access(c, "alice", "transport", key+":default", 0)
        self.assertEqual(rendered(), before)

    def test_vless_pages_and_telegram_limits(self):
        users = {f"user{i:02}": dict(expires=0, expired=i == 20) for i in range(21)}
        text, keyboard = bot.vl_page(users, 0)
        self.assertIn("активны 20", text)
        self.assertEqual([b.callback_data for b in keyboard.inline_keyboard[-2]],
                         ["vl:page:2", "vl:page:0", "vl:page:1"])
        text, keyboard = bot.vl_page(users, 99)
        self.assertIn("21–21", text)
        self.assertIn("срок истёк", keyboard.inline_keyboard[-3][0].text)
        self.assertEqual(keyboard.inline_keyboard[-2][-1].callback_data, "vl:page:0")
        for key in bot.VL_FORMATS:
            _, keyboard = bot.vl_transport_menu("x"*32, dict(transport=p.transports(self.u), custom=[]), key)
            for row in keyboard.inline_keyboard:
                for button in row:
                    self.assertLessEqual(len(button.callback_data.encode()), 64)

    def test_disabled_card_and_transport_confirmation(self):
        chat = SimpleNamespace(type="private", id=42)
        cb = SimpleNamespace(message=SimpleNamespace(chat=chat), from_user=chat)
        user = dict(p.status(self.u), expired=True, transport=p.transports(self.u), custom=[])
        with (patch.object(bot, "vl_call", AsyncMock(side_effect=[{"alice": user}, {"alice": user}, "b"*32])) as call,
              patch.object(bot, "stats", return_value="traffic"), patch.object(bot, "show", AsyncMock()) as show):
            asyncio.run(bot.vl_menu(cb, AsyncMock(), "user:alice"))
            self.assertIn("срок истёк", show.await_args.args[1])
            actions = [b.callback_data for row in show.await_args.args[2].inline_keyboard for b in row]
            self.assertIn("vl:renew:alice", actions)
            self.assertIn("vl:quota:alice", actions)
            self.assertIn("vl:tls:alice", actions)
            self.assertNotIn("vl:download:alice", actions)
            asyncio.run(bot.vl_menu(cb, AsyncMock(), "settls:alice:happ:safari:on"))
            call.assert_awaited_with("prepare", "transport", "alice", "42", "happ:safari:on")
            self.assertEqual(show.await_args.args[2].inline_keyboard[0][0].callback_data, "vl:confirm:" + "b"*32)

    def test_meter_does_not_invalidate_ticket_until_access_changes(self):
        self.c["policy_revision"] = "a"*32
        q = self.u["quota"] = m.meter("alice", 10, ("b"*32, {}))
        before = m.revision(self.c)
        q["up"] = 1
        self.assertEqual(before, m.revision(self.c))
        q["down"] = 9
        self.assertNotEqual(before, m.revision(self.c))

    def test_happ_default_never_grants_full(self):
        c, user = self.c, self.u
        data = json.loads(m.build(c, [c["fake"]], None, verify=False)[m.FEED])
        original = m.mobile_path(c, user, "happ")
        restricted = m.happ_az_path(c, user)
        self.assertNotEqual(restricted, original)
        self.assertRegex(restricted, r"^/happ-[a-f0-9]{64}$")
        self.assertNotIn("vpn", data[restricted])
        self.assertEqual(data[restricted]["expires"], user["expires"])
        pair = feed.render(data, data[original])
        self.assertEqual(len(pair), 2)
        for switches in ({}, {"experiments": True, "tls_trial": "on"}):
            result = feed.render(data, dict(data[restricted], **switches))
            self.assertEqual(result, pair[:1])
            self.assertNotIn(user["vpn"], json.dumps(result))
        with tempfile.TemporaryDirectory() as tmp, patch.object(m, "FEED", Path(tmp) / "feed"):
            m.FEED.write_text(json.dumps(data))
            self.assertEqual(m.subscriptions(c, "alice")["happ"], c["base"] + restricted)
            self.assertEqual(m.subscriptions(c, "alice", "both")["happ"], c["base"] + original)
            del data[restricted]
            m.FEED.write_text(json.dumps(data))
            self.assertNotIn("happ", m.subscriptions(c, "alice"))

    def test_private_connection_pages(self):
        c, user = self.c, self.u
        def build():
            return json.loads(m.build(c, [c["fake"]], None, verify=False)[m.FEED])
        data = build()
        paths = {s: m.mobile_path(c, user, "page-" + s) for s in ("az", "both", "vpn")}
        self.assertEqual(set(data["pages"]), set(paths.values()))
        for scope, path in paths.items():
            self.assertEqual(data["pages"][path]["client"], "alice")
            rows = data["pages"][path]["choices"]
            self.assertEqual({r[2] for r in rows}, {"az", "both", "vpn"} if scope == "both" else {scope})
            self.assertNotIn(user["vpn"], str(rows))
            self.assertNotIn(user["az"], str(rows))
        page = data["pages"][paths["az"]]
        self.assertEqual({r[0] for r in page["choices"]}, {"happ", "v2rayng", "singbox"})
        self.assertNotIn(m.mobile_path(c, user, "happ"), str(page))
        self.assertNotIn(m.mobile_path(c, user, "vpn"), str(page))
        page["title"] = "</script><b>unsafe"
        def fetch(method):
            a, b = socket.socketpair()
            with a, b:
                b.sendall(f"{method} {paths['az']} HTTP/1.0\r\n\r\n".encode())
                feed.Feed(a, ("127.0.0.1", 0), data)
                a.shutdown(socket.SHUT_WR)
                with b.makefile("rb") as response:
                    return response.read()
        headers, body = fetch("GET").split(b"\r\n\r\n", 1)
        for expected in (b"200 OK", b"text/html", b"no-store", b"no-referrer", b"script-src 'nonce-"):
            self.assertIn(expected, headers)
        self.assertIn(b"qrLibrary", body)
        self.assertNotIn(b"</script><b>unsafe", body)
        self.assertNotIn(b"@NONCE@", body)
        self.assertEqual(fetch("HEAD").split(b"\r\n\r\n", 1)[1], b"")
        page["expires"] = 1
        self.assertIn(b"404", fetch("GET"))
        user["token"] = p.new_user()["token"]
        self.assertTrue(set(paths.values()).isdisjoint(build()["pages"]))

    def test_creation_only_sends_az(self):
        msg = SimpleNamespace(chat=SimpleNamespace(type="private", id=42), from_user=SimpleNamespace(id=42),
                              text="alice 7", answer=AsyncMock())
        for links in ({"page": "https://sub.example/az/page"}, {"happ": "https://sub.example/az/limited"}, {}):
            page = "page" in links
            replies = [None, links] if page else [None, RuntimeError() if links else {}, links]
            with patch.object(bot, "vl_call", AsyncMock(side_effect=replies)) as call, \
                    patch.object(bot, "vl_link", AsyncMock()) as link, \
                    patch.object(bot, "vl_send", AsyncMock()) as raw, patch.object(bot, "kb"), \
                    patch.object(bot, "menu_header", return_value="home"), \
                    patch.object(bot, "main_menu", return_value="keyboard"):
                events = []
                msg.answer.side_effect = lambda text, **kw: events.append(text)
                link.side_effect = raw.side_effect = lambda *a: events.append("sent")
                state = AsyncMock()
                asyncio.run(bot.vl_name(msg, state))
                state.clear.assert_awaited_once()
                self.assertEqual(events[-2:], ["sent", "home"])
                msg.answer.assert_awaited_with("home", parse_mode="HTML", reply_markup="keyboard")
                expected = [("add", "alice", "--days", "7"), ("subscriptions", "alice", "--page", "az")]
                if not page:
                    expected.append(("subscriptions", "alice", "--happ", "az"))
                self.assertEqual([x.args for x in call.await_args_list], expected)
                if links:
                    self.assertEqual(link.await_args.args[-1], links["page" if page else "happ"])
                    raw.assert_not_awaited()
                else:
                    raw.assert_awaited_once_with(msg, "alice")
                    link.assert_not_awaited()

    def test_delivery_error_returns_home(self):
        msg = SimpleNamespace(chat=SimpleNamespace(type="private", id=42), from_user=SimpleNamespace(id=42),
                              text="alice", answer=AsyncMock())
        with (patch.object(bot, "vl_call", AsyncMock()), patch.object(bot, "kb"),
              patch.object(bot, "vl_page_link", AsyncMock(return_value=False)),
              patch.object(bot, "vl_happ", AsyncMock(side_effect=RuntimeError)),
              patch.object(bot, "menu_header", return_value="home"),
              patch.object(bot, "main_menu", return_value="keyboard")):
            asyncio.run(bot.vl_name(msg, AsyncMock()))
            msg.answer.assert_awaited_with("home", parse_mode="HTML", reply_markup="keyboard")

    def test_happ_flags(self):
        for value in ("cz", "CZ", "🇨🇿"):
            self.assertEqual(p.happ_flag(value), "🇨🇿")
        for value in ("C", "CZ RU", "123", "🇨", "🇨🇿🇩🇪", "🚀", "CZ\nDE"):
            with self.assertRaises(ValueError):
                p.happ_flag(value)
        self.assertEqual(p.happ_flag("-"), "")
        args = m.parser().parse_args(["settings", "--happ-flag", "cz"])
        c = options.change(self.c, args, 1000)
        self.assertFalse(options.impact(self.c, c, args)["restart"])
        self.assertEqual(options.summary(c)["happ_flags"], {"az": "🇨🇿", "vpn": "🇨🇿"})
        self.assertEqual(p.titles(c), p.titles(self.c))
        def rendered(cfg):
            data = json.loads(m.build(cfg, [cfg["fake"]], None, verify=False)[m.FEED])
            return {k: feed.render(data, v) for k, v in data.items() if k.startswith("/")}
        original, flagged = rendered(self.c), rendered(c)
        for key, value in flagged.items():
            if isinstance(value, str):
                self.assertTrue(value.endswith("#%F0%9F%87%A8%F0%9F%87%BF%20VPN%20%28full%29"))
                flagged[key] = value.replace("#%F0%9F%87%A8%F0%9F%87%BF%20", "#")
            if isinstance(value, list):
                for profile in value:
                    self.assertIn(profile["remarks"], ("🇨🇿 AntiZapret", "🇨🇿 VPN (full)"))
                    profile["remarks"] = profile["remarks"][3:]
        self.assertEqual(original, flagged)
        args = m.parser().parse_args(["settings", "--happ-az-flag", "EE", "--happ-vpn-flag", "RU"])
        split = options.change(c, args, 1000)
        pair = rendered(split)[m.mobile_path(split, self.u, "happ")]
        self.assertEqual([x["remarks"] for x in pair], ["🇪🇪 AntiZapret", "🇷🇺 VPN (full)"])
        reset = options.change(split, m.parser().parse_args(["settings", "--happ-az-flag=-"]), 1000)
        self.assertEqual(options.flags(reset), {"az": "", "vpn": "🇷🇺"})
        self.assertEqual(p.titles(reset), p.titles(self.c))

    def test_singbox_remote_profile(self):
        c, u = self.c, self.u
        u.update(fingerprint="firefox", sniffing="off")
        c["users"]["bob"] = p.new_user()
        data = json.loads(m.build(c, [c["fake"], "203.0.113.0/24"], None, verify=False)[m.FEED])
        original = copy.deepcopy(data)
        path = m.mobile_path(c, u, "singbox")
        self.assertRegex(path, r"^/[a-f0-9]{64}$")
        profile = feed.render(data, data[path])
        self.assertEqual(data, original)
        self.assertNotIn("vpn", data[path])
        for secret in (u["vpn"], c["private"], c["users"]["bob"]["az"]):
            self.assertNotIn(secret, str(profile))
        proxy, direct, entry = profile["outbounds"]
        self.assertEqual(direct["type"], "direct")
        self.assertEqual(proxy["uuid"], u["az"])
        self.assertEqual(proxy["tls"]["utls"]["fingerprint"], "safari")
        self.assertTrue(proxy["tls"]["reality"]["enabled"])
        self.assertEqual(profile["inbounds"][1], dict(type="direct", tag="hello", network="tcp",
                                                    listen="127.0.0.1", listen_port=proxy["server_port"]))
        self.assertEqual(proxy["server"], "127.0.0.1")
        self.assertEqual(entry, dict(type="direct", tag="entry",
                                    domain_resolver=dict(server="bootstrap", strategy="ipv4_only")))
        self.assertEqual(profile["route"]["rules"][0], dict(
            inbound=["hello"], action="route", outbound="entry", tls_record_fragment=True,
            override_address=c["host"], override_port=c["port"]))
        self.assertEqual(proxy["domain_resolver"]["server"], "bootstrap")
        self.assertTrue(profile["inbounds"][0]["auto_route"])
        self.assertTrue(profile["experimental"]["cache_file"]["store_fakeip"])
        bootstrap, resolver, fake = profile["dns"]["servers"]
        self.assertEqual((resolver["server"], resolver["detour"]), ("172.29.240.1", proxy["tag"]))
        self.assertFalse(ipaddress.ip_network(fake["inet4_range"]).overlaps(ipaddress.ip_network(c["fake"])))
        rules = profile["route"]["rules"]
        self.assertNotIn("sniff", [r["action"] for r in rules])
        self.assertIn("203.0.113.0/24", next(r["ip_cidr"] for r in rules if r.get("outbound") == proxy["tag"]))
        other = feed.render(data, data[m.mobile_path(c, c["users"]["bob"], "singbox")])
        self.assertNotEqual(profile["experimental"], other["experimental"])
        self.assertIn("sniff", [r["action"] for r in other["route"]["rules"]])

    def test_singbox_fingerprint_is_scoped_to_this_format(self):
        c, u = self.c, self.u
        for fp in p.FINGERPRINTS:
            with self.subTest(fp=fp):
                u["fingerprint"] = fp
                data = json.loads(m.build(c, [c["fake"]], None, verify=False)[m.FEED])
                sb = feed.render(data, data[m.mobile_path(c, u, "singbox")])
                actual = sb["outbounds"][0]["tls"]["utls"]["fingerprint"]
                self.assertEqual(actual, "safari")
                ng = feed.render(data, data[m.mobile_path(c, u, "v2rayng")])
                self.assertEqual(feed.reality(ng)["fingerprint"], fp)
                self.assertEqual(u["fingerprint"], fp)

    def test_singbox_bot_one_copyable_link_and_import_qr(self):
        msg = SimpleNamespace(answer=AsyncMock(), answer_photo=AsyncMock())
        value = "sing-box://import-remote-profile?url=https%3A%2F%2Fsub.example%2Faz%2Fabc#Test"
        with patch.object(bot, "FSInputFile", Path), patch.dict(sys.modules, segno=unittest.mock.Mock()):
            asyncio.run(bot.vl_link(msg, "singbox", "sing-box", value))
        text = msg.answer.await_args_list[0].args[0]
        self.assertEqual(text, "sing-box\n<code>https://sub.example/az/abc</code>\n\n"
                         "Отсканируйте QR-код или добавьте подписку по ссылке.")
        self.assertFalse(msg.answer.await_args.kwargs["protect_content"])
        self.assertFalse(msg.answer_photo.await_args.kwargs["protect_content"])

    def test_retired_link_does_not_invalidate_rotated_clients(self):
        c, u = self.c, self.u
        u["legacy_links"] = {"nekobox": "a" * 64, "singbox": "b" * 64}
        data = json.loads(m.build(c, [c["fake"]], None, verify=False)[m.FEED])
        with tempfile.TemporaryDirectory() as td, patch.object(m, "FEED", Path(td, "feed.json")):
            m.FEED.write_text(json.dumps(data))
            links = m.subscriptions(c, "alice")
            self.assertNotIn("nekobox", links)
            self.assertIn("b" * 64, links["singbox"])
        self.assertNotIn("/" + "a" * 64, data)
        self.assertEqual(data["/" + "b" * 64]["target"], "singbox")

    def test_subscription_titles(self):
        self.assertEqual(p.titles(self.c), dict(az="sub.example", both="sub.example + VPN", vpn="sub.example · VPN"))
        args = m.parser().parse_args(["settings", "--title", "Моя подписка"])
        c = options.change(self.c, args, 1000)
        self.assertEqual(p.titles(c)["both"], "Моя подписка + VPN")
        self.assertEqual(len(p.titles(dict(c, title="x"*25))["both"]), 25)
        for bad in ("x"*26, "header\r\nInjected", "x\x00y"):
            args.title = bad
            with self.assertRaises(ValueError):
                options.change(self.c, args, 1000)

    def test_simple_installer(self):
        with (patch("builtins.input", side_effect=["vpn.example", "", "", ""]),
              patch.object(subprocess, "run") as run, contextlib.redirect_stdout(io.StringIO())):
            setup_vless.install()
            run.assert_called_once()
            args = run.call_args.args[0]
            self.assertEqual(args[-1], "--plan")
            self.assertIn("--download", args)
            self.assertEqual(args[args.index("--port")+1], "443")
            self.assertEqual(args[args.index("--sni")+1], options.DEFAULT_SNI)

    def test_tls_installer_prepares_site_before_xray(self):
        answers = ["sub.example", "да", "", "", "", "", "4", "", "", "", "", "", "9443", "да"]
        with (patch("builtins.input", side_effect=answers), patch.object(subprocess, "run") as run,
              patch.object(subprocess, "check_output", return_value=b""), patch.object(Path, "exists", return_value=False),
              patch.dict(os.environ, AZ_VLESS_TOOLS_INSTALLED="1"), contextlib.redirect_stdout(io.StringIO())):
            setup_vless.install()
        commands = [call.args[0] for call in run.call_args_list]
        self.assertIn("--prepare-site", commands[2])
        args = m.parser().parse_args(commands[3][2:])
        self.assertEqual((args.port, args.xhttp_tls_port, args.base, args.primary),
                         (0, 443, "https://sub.example:9443/az", "tls"))

    def test_wizard_offers_tools_once(self):
        for combined in ("0", "1"):
            with (patch.dict(os.environ, AZ_VLESS_TOOLS_INSTALLED=combined),
                  patch("builtins.input", side_effect=["vpn.example", "", "", "да"]),
                  patch.object(subprocess, "run") as run, contextlib.redirect_stdout(io.StringIO())):
                setup_vless.install()
                commands = [call.args[0] for call in run.call_args_list]
                self.assertEqual(commands[-1], ["az-vless", "doctor"])
                self.assertEqual(sum(str(setup_vless.ROOT/"management.py") in cmd for cmd in commands),
                                 int(combined == "0"))

    def test_pinned_download_rejects_bad_archive(self):
        with (tempfile.TemporaryDirectory() as d, patch.object(subprocess, "run"),
              patch("platform.system", return_value="Linux"), patch("platform.machine", return_value="x86_64")):
            (Path(d)/"xray.zip").write_bytes(b"invalid")
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                setup_vless.download(Path(d))
            self.assertFalse((Path(d)/"xray").exists())

    def test_settings_preserve_profiles_and_urls(self):
        c, u = self.c, self.u
        def change(*args):
            return options.change(c, m.parser().parse_args(["settings", *args]), 1000)
        before = m.build(c, [c["fake"]], None, verify=False)
        updated = change("--fingerprint", "safari", "--happ-fingerprint", "chrome", "--sniffing", "off")
        after = m.build(updated, [c["fake"]], None, verify=False)
        self.assertEqual(before[m.FEED], after[m.FEED])
        self.assertEqual(before[m.SERVER], after[m.SERVER])
        self.assertEqual(c["users"], updated["users"])
        for mode in p.SNIFFING:
            updated = change("--fingerprint", "safari", "--happ-fingerprint", "chrome",
                             "--sniffing", mode, "--existing")
            user = updated["users"]["alice"]
            self.assertEqual(m.happ_az_path(c, u), m.happ_az_path(updated, user))
            data = json.loads(m.build(updated, [c["fake"]], None, verify=False)[m.FEED])
            classic = feed.render(data, data["/" + u["token"]])
            self.assertEqual(feed.reality(classic)["fingerprint"], "safari")
            self.assertEqual(classic["inbounds"][0].get("sniffing"), p.sniff(mode))
            self.assertIn("fp=chrome", p.link(updated, user, "alice"))
            pair = feed.render(data, data[m.mobile_path(c, u, "happ")])
            self.assertEqual(feed.render(data, data[m.happ_az_path(c, u)]), pair[:1])
            for profile in pair:
                self.assertEqual(feed.reality(profile)["fingerprint"], "chrome")
            for inbound in pair[0]["inbounds"]:
                self.assertEqual(inbound["sniffing"], p.sniff(mode, fake=True))
                self.assertIn("fakedns", inbound["sniffing"]["destOverride"])
            for inbound in pair[1]["inbounds"]:
                self.assertEqual(inbound.get("sniffing"), p.sniff(mode))
            android.happ_pair(android.android(classic, "happ"), p.client(updated, user, "vpn", []))
            for target in ("v2rayng", "v2rayng-tun"):
                self.assertEqual(feed.render(data, data[m.mobile_path(c, u, target)]),
                                 android.android(classic, target))

    def test_retained_endpoints_and_rotation(self):
        def change(c, *args):
            return options.change(c, m.parser().parse_args(["settings", *args]), 1000)
        c = change(self.c, "--port", "443", "--sni", "new.example", "--sid-days", "30")
        self.assertEqual(p.listeners(c), [443, 38443])
        self.assertEqual(units.units(c)[m.ENTRY].count("ListenStream="), 2)
        self.assertEqual(p.reality(c, True)["realitySettings"]["serverNames"], ["new.example", "tls.example"])
        self.assertNotIn(c["sid"], json.dumps(options.summary(c)))
        server = p.server(c)
        new = change(c, "--rotate-sid")
        self.assertEqual(server, p.server(new))
        self.assertNotEqual(c["sid"], new["sid"])
        self.assertIn(c["sid"], p.short_ids(new))
        self.assertEqual(new["sid_due"], 1000 + 30 * 86400)
        self.assertEqual(change(new, "--sid-days", "0")["sid_due"], 0)
        self.assertEqual(p.listeners(change(new, "--port", "38443")), [38443, 443])
        self.assertEqual(p.listeners(change(new, "--retire", "ports")), [443])
        self.assertNotIn(c["sid"], p.short_ids(change(new, "--retire", "ids")))
        self.assertNotIn("old_sni", change(new, "--retire", "sni"))
        for args in (("--port", "18089"), ("--sid-days", "-1"), ("--key-days", "-1"), ("--update-hours", "0"), ("--sni", "invalid/name"), ("--existing",)):
            with self.assertRaises(ValueError):
                change(c, *args)

    def test_settings_confirmation(self):
        with (tempfile.TemporaryDirectory() as d, patch.object(m, "STATE", Path(d)/"state"),
              patch.object(m, "CONFIRM", Path(d)/"tickets"), patch.object(n, "discover", return_value=[]),
              patch.object(m, "build"), patch.object(m, "apply") as apply):
            m.write(m.STATE, m.encode(self.c))
            def settings(*args):
                with contextlib.redirect_stdout(io.StringIO()) as out:
                    m.settings(self.c, m.parser().parse_args(["settings", *args]))
                return json.loads(out.getvalue())
            self.assertTrue(settings("--port", "443", "--plan")["restart"])
            apply.assert_not_called()
            token = settings("--port", "443", "--prepare", "42")["nonce"]
            with self.assertRaises(ValueError):
                settings("--confirm", token, "--admin", "43")
            token = settings("--port", "443", "--prepare", "42")["nonce"]
            m.write(m.STATE, m.encode(self.c))
            with self.assertRaises(ValueError):
                settings("--confirm", token, "--admin", "42")
            token = settings("--port", "443", "--prepare", "42")["nonce"]
            apply.assert_not_called()
            settings("--confirm", token, "--admin", "42")
            self.assertEqual(apply.call_args.args[0]["port"], 443)
            with self.assertRaises(FileNotFoundError):
                settings("--confirm", token, "--admin", "42")

    def test_key_plan_and_schedule(self):
        args = m.parser().parse_args(["settings", "--rotate-keys", "--plan"])
        target = options.change(self.c, args, 1000)
        self.assertEqual(target, self.c)
        self.assertTrue(options.impact(self.c, target, args)["confirm"])
        self.assertNotIn(self.c["private"], json.dumps(options.summary(target)))
        options.key_schedule(target, 7, 1000)
        self.assertEqual(target["key_due"], 1000 + 7 * 86400)
        options.key_schedule(target, 0, 1000)
        self.assertEqual(target["key_due"], 0)
        with tempfile.TemporaryDirectory() as d, patch.object(options, "MANAGED", Path(d)/"base"):
            self.assertFalse(options.certificate(self.c)["managed"])

    def test_settings_bot_preview(self):
        msg = SimpleNamespace(chat=SimpleNamespace(type="private", id=42), answer=AsyncMock())
        cb = SimpleNamespace(message=msg, from_user=SimpleNamespace(id=42))
        report = dict(options.summary(self.c), nonce="b"*32)
        with patch.object(bot, "vl_call", AsyncMock(return_value=report)) as call, patch.object(bot, "kb", lambda x: x):
            asyncio.run(bot.vl_menu(cb, AsyncMock(), "future:sniffing:off"))
            call.assert_awaited_once_with("settings", "--sniffing", "off", "--prepare", "42")
            self.assertIn("vl:save:", str(msg.answer.await_args.kwargs))
            self.assertNotIn(self.c["sid"], str(msg.answer.await_args))
            msg.chat.type = "group"
            asyncio.run(bot.vl_menu(cb, AsyncMock(), "save:" + "b"*32))
            self.assertEqual(call.await_count, 1)

    def test_bot_happ_flag(self):
        msg = SimpleNamespace(chat=SimpleNamespace(type="private", id=42), from_user=SimpleNamespace(id=42),
                              text="🇨🇿", answer=AsyncMock())
        state = AsyncMock()
        state.get_data.return_value = {"field": "happ-az-flag"}
        report = dict(options.summary(dict(self.c, happ_az_flag="🇨🇿")), nonce="b"*32)
        with patch.object(bot, "is_admin", return_value=True), patch.object(bot, "kb", lambda x: x), \
                patch.object(bot, "vl_call", AsyncMock(return_value=report)) as call:
            asyncio.run(bot.vl_setting_input(msg, state))
            call.assert_awaited_once_with("settings", "--happ-az-flag=🇨🇿", "--prepare", "42")
            self.assertIn("🇨🇿", msg.answer.await_args.args[0])

    def test_transport_wizard_and_plan(self):
        with patch("builtins.input", side_effect=["4", ""]):
            self.assertEqual(setup_vless.transports(), ["--port", "0", "--xhttp-port", "0", "--primary",
                                                         "tls", "--xhttp-tls-port", "443"])
        with patch("builtins.input", side_effect=["2", ""]):
            args = setup_vless.transports()
        self.assertEqual(args, ["--port", "0", "--xhttp-port", "443", "--primary", "xhttp"])
        change = m.parser().parse_args(["settings", *args])
        old = dict(self.c, port=443, old_ports=[38443])
        only = options.change(old, change, 1000)
        self.assertEqual(options.change(only, m.parser().parse_args(["settings"]), 1000), only)
        self.assertEqual(p.public_ports(only), [443])
        self.assertEqual(p.backends(only), {p.XHTTP: 14444})
        self.assertNotIn(m.ENTRY, units.units(only))
        self.assertTrue(options.impact(old, only, change)["confirm"])
        swap = m.parser().parse_args(["settings", "--port", "24443", "--xhttp-port", "443", "--primary", "xhttp"])
        both = options.change(old, swap, 1000)
        self.assertEqual(p.listeners(both), [24443, 38443])
        self.assertTrue(any("перейдёт от TCP" in s for s in options.impact(old, both, swap)["notes"]))
        self.assertEqual(options.change(dict(only, primary="xhttp"), m.parser().parse_args(["settings"]), 1), only)
        for invalid in (dict(only, xhttp_port=0), dict(only, primary="tcp"), dict(only, old_ports=[123])):
            with self.assertRaises(ValueError):
                p.validate(invalid)
        with patch("builtins.input", side_effect=["3", "xhttp", "", ""]):
            self.assertEqual(setup_vless.transports(), ["--port", "24443", "--xhttp-port", "443", "--primary", "xhttp"])

    def test_tls_only_no_reality_material_and_no_cross_transport_tokens(self):
        c = dict(self.c, port=0, tls_port=443)
        self.assertEqual(p.primary(c), "tls")
        self.assertEqual(p.backends(c), {p.TLS: 14445})
        self.assertNotIn("realitySettings", json.dumps(p.server(c)))
        self.assertNotIn(m.ENTRY, units.units(c))
        data = json.loads(m.build(c, [c["fake"]], None, verify=False)[m.FEED])
        self.assertNotIn("/" + self.u["token"], data)
        self.assertNotIn(m.mobile_path(c, self.u, "xhttp-happ"), data)
        item = data[m.mobile_path(c, self.u, "tls-happ-az")]
        profile, = feed.render(data, item)
        self.assertNotIn("realitySettings", json.dumps(profile))
        self.assertNotIn(self.u["vpn"], json.dumps(profile))
        stream = profile["outbounds"][0]["streamSettings"]
        self.assertEqual(stream["tlsSettings"], dict(serverName="sub.example", fingerprint="firefox", alpn=["h2"]))
        args = m.parser().parse_args(["settings", "--xhttp-tls-port", "9443"])
        self.assertTrue(options.impact(c, options.change(c, args, 1), args)["confirm"])

    def test_managed_https_preserves_links_and_rolls_back(self):
        c = dict(self.c, base="https://sub.example:8443/az", xhttp_port=24443)
        with (tempfile.TemporaryDirectory() as td, patch.object(options, "MANAGED", Path(td)/"base"),
              patch.object(https, "SITE", Path(td)/"site"), patch.object(n, "run", return_value="") as run,
              patch.object(https, "probe") as probe):
            options.MANAGED.write_text(c["base"] + "\n")
            original = https.TEMPLATE.read_text().replace("HOST_NAME", "sub.example").replace("HTTPS_PORT", "8443")
            https.SITE.write_text(original)
            for invalid in (0, 80, 18089, 65536, c["port"], c["xhttp_port"]):
                with self.assertRaises(ValueError):
                    https.plan(c, invalid)
            run.return_value = "busy"
            with self.assertRaises(ValueError):
                https.plan(c, 9443)
            run.return_value = ""
            probe.side_effect = ValueError("TLS")
            with self.assertRaisesRegex(ValueError, "TLS"):
                https.publish(c, 9443, m.write, lambda: self.fail("premature publication"))
            self.assertEqual(https.SITE.read_text(), original)
            self.assertEqual(options.MANAGED.read_text().strip(), c["base"])
            probe.side_effect = None
            https.publish(c, 9443, m.write, lambda: None)
            self.assertEqual([call.args[1] for call in probe.call_args_list[-2:]], [8443, 9443])
            c["base"] = options.MANAGED.read_text().strip()
            self.assertEqual(c["base"], "https://sub.example:9443/az")
            self.assertEqual(https.plan(c, 8443)[3], [8443, 9443])
            https.SITE.write_text(original + "# custom\n")
            with self.assertRaises(ValueError):
                https.plan(c, 9444)

    def test_xhttp_is_opt_in_and_preserves_tcp(self):
        base = self.c
        dual = dict(base, xhttp_port=24443)
        p.validate(dual)
        for port in (-1, 65536, True, "443", 18089, base["port"], 38444):
            with self.subTest(port=port), self.assertRaises(ValueError):
                p.validate(dict(dual, old_ports=[38444], xhttp_port=port))
        self.assertEqual(p.public_ports(dual), [base["port"], 24443])
        original, extra = units.units(base), units.units(dual)
        self.assertEqual({k: extra[k] for k in original}, original)
        self.assertIn(":24443", extra[units.XSOCKET])
        self.assertIn(":14444", extra[units.XPROXY])
        server = p.server(dual)
        self.assertEqual(server["inbounds"][0], p.server(base)["inbounds"][0])
        self.assertTrue(all(flow is None for _, flow in m.accounts(server, p.XHTTP).values()))
        self.assertEqual(m.restore_report(base, dual)["grant_or_restore"], ["alice"])
        def marker(state):
            return m.config_generation(m.encode(p.server(state)), "run", "release")["static"]
        self.assertNotEqual(marker(base), marker(dual))
        self.assertEqual(marker(dual), marker(dict(dual, users={})))

    def test_ng_xhttp_scopes(self):
        from urllib.parse import unquote
        c, u = dict(self.c, xhttp_port=24443, tls_port=8443, title="Прага", update_hours=1), self.u
        u["transport"] = {"v2rayng": ["chrome", True], "vpn": ["safari", False]}
        with patch.object(m, "quota_sample", return_value=("a"*32, {})):
            m.change_access(c, "alice", "quota", "10MB", 100)

        def build(routes=None):
            return json.loads(m.build(c, routes or [c["fake"]], None, verify=False)[m.FEED])

        data = build()
        paths = set()
        with tempfile.TemporaryDirectory() as td, patch.object(m, "FEED", Path(td)/"feed.json"):
            m.FEED.write_bytes(m.encode(data))
            with self.assertRaises(ValueError):
                m.subscriptions(c, "alice", xhttp=False, v2rayng="both")
            for tls in (False, True):
                profiles = {}
                for scope in ("az", "both", "vpn"):
                    links = m.subscriptions(c, "alice", xhttp=True, tls=tls, v2rayng=scope)
                    url = urlsplit(links["v2rayng"])
                    title = p.titles(c, xhttp=True, tls=tls)[scope]
                    self.assertEqual(unquote(url.fragment), title)
                    path = url.path.removeprefix("/az")
                    self.assertNotIn(path, paths)
                    paths.add(path)
                    item = data[path]
                    self.assertEqual(item["usage"], m.usage(u["quota"]))
                    profiles[scope] = feed.render(data, item)
                    a, b = socket.socketpair()
                    with a, b:
                        b.sendall(f"HEAD {path} HTTP/1.0\r\n\r\n".encode())
                        feed.Feed(a, ("127.0.0.1", 0), data)
                        headers = b.recv(4096)
                    self.assertIn(b"Profile-Title: base64:" + base64.b64encode(title.encode()), headers)
                    self.assertIn(b"Profile-Update-Interval: 1", headers)
                    self.assertIn(b"total=10485760", headers)
                az, vpn = profiles["both"]
                self.assertEqual(az, profiles["az"])
                self.assertEqual(vpn, profiles["vpn"])
                self.assertNotIn(u["vpn"], str(az))
                self.assertNotIn(u["az"], str(vpn))
                self.assertIn(u["vpn"], str(vpn))
                self.assertEqual(vpn["remarks"], "VPN (full)")
                self.assertEqual(vpn["routing"], {"rules": []})
                for profile, fp in ((az, "chrome"), (vpn, "safari")):
                    stream = profile["outbounds"][0]["streamSettings"]
                    self.assertEqual(stream["network"], "xhttp")
                    self.assertEqual(stream["tlsSettings" if tls else "realitySettings"]["fingerprint"], fp)
                self.assertNotIn("client-hello", str(vpn))
                self.assertIn("client-hello", str(az))
            conflict = build([c["fake"], "240.18.0.0/15"])
            self.assertIn(m.mobile_path(c, u, "tls-v2rayng-vpn"), conflict)
            self.assertNotIn(m.mobile_path(c, u, "tls-v2rayng-both"), conflict)
            with patch.object(m, "keypair", return_value=dict(private=c["private"], public=c["public"])):
                m.rotate_keys(c, 100)
            self.assertTrue(paths <= build().keys())
            u["quota"]["down"] = u["quota"]["limit"]
            self.assertFalse(paths.intersection(build()))

    def test_xhttp_separate_links_and_rotation(self):
        c = dict(self.c, xhttp_port=24443)
        def build(state):
            return json.loads(m.build(state, [state["fake"]], None, verify=False)[m.FEED])
        old, data = build(self.c), build(c)
        for path, item in old.items():
            if path.startswith("/"):
                self.assertEqual(feed.render(data, data[path]), feed.render(old, item))
        keys = {t: m.mobile_path(c, self.u, "xhttp-" + t) for t in p.XHTTP_TARGETS}
        for path in keys.values():
            self.assertRegex(path, "^/[a-f0-9]{64}$")
            self.assertNotIn(path, old)
        only = feed.render(data, data[keys["happ-az"]])
        pair = feed.render(data, data[keys["happ"]])
        self.assertEqual(only, pair[:1])
        self.assertNotIn(self.u["vpn"], json.dumps(only))
        for profile in [*pair, feed.render(data, data[keys["v2rayng"]])]:
            proxy = profile["outbounds"][0]
            self.assertEqual(proxy["streamSettings"]["network"], "xhttp")
            self.assertEqual(proxy["streamSettings"]["realitySettings"]["fingerprint"], "firefox")
            self.assertEqual(proxy["settings"]["vnext"][0]["port"], 24443)
            self.assertNotIn("flow", proxy["settings"]["vnext"][0]["users"][0])
        self.assertNotIn(c["private"], json.dumps(data))
        custom = copy.deepcopy(c)
        custom["title"] = "a" * 25
        custom["users"]["alice"]["transport"] = {"happ": ["safari", True]}
        changed = build(custom)
        self.assertLessEqual(len(changed["xhttp_titles"]["both"]), 25)
        self.assertTrue(changed["xhttp_titles"]["both"].endswith(" + VPN · XHTTP"))
        for profile in feed.render(changed, changed[keys["happ"]]):
            stream = profile["outbounds"][0]["streamSettings"]
            self.assertEqual(stream["realitySettings"]["fingerprint"], "safari")
            self.assertEqual(stream["sockopt"]["dialerProxy"], "client-hello")
            self.assertEqual(stream["network"], "xhttp")
        with tempfile.TemporaryDirectory() as td, patch.object(m, "FEED", Path(td) / "feed.json"):
            m.FEED.write_bytes(m.encode(data))
            links = m.subscriptions(c, "alice", xhttp=True)
            self.assertEqual(urlsplit(links["happ"]).path, "/az" + keys["happ-az"])
            self.assertNotIn("singbox", links)
            with self.assertRaises(ValueError):
                m.subscriptions(c, "alice", vpn_only=True, xhttp=True)
        with patch.object(m, "keypair", return_value=dict(private=c["private"], public=c["public"])):
            m.rotate_keys(c, 100)
        self.assertTrue(set(keys.values()) <= build(c).keys())
        self.u["expires"] = 1
        self.assertFalse(set(keys.values()) & build(c).keys())
        self.assertTrue(all(not i["settings"]["clients"] for i in p.server(c)["inbounds"]))

    def test_close_access_stops_owned_xhttp_only(self):
        with tempfile.TemporaryDirectory() as td, patch.object(m, "UNIT", Path(td)), patch.object(m, "system") as ctl:
            (m.UNIT / units.XSOCKET).write_text("foreign service")
            for name in (m.ENTRY, m.PROXY):
                (m.UNIT / name).write_text(units.units(self.c)[name])
            m.close_access()
            self.assertNotIn(units.XSOCKET, ctl.call_args.args)
            files = units.units(dict(self.c, xhttp_port=24443))
            for name in (units.XSOCKET, units.XPROXY):
                (m.UNIT / name).write_text(files[name])
            m.close_access()
            self.assertTrue({m.CORE, m.ENTRY, m.PROXY, units.XSOCKET, units.XPROXY} <= set(ctl.call_args.args))

    def test_dual_reconcile_withdraws_first_and_verifies_both(self):
        server = p.server(dict(self.c, xhttp_port=24443))
        tcp, xhttp = (m.accounts(server, i["tag"]) for i in server["inbounds"])
        stale = {"obsolete@az": ("old", None)}
        with (patch.object(m, "running_accounts", side_effect=[stale, stale, tcp, {}]),
              patch.object(m, "api") as api, self.assertRaisesRegex(ValueError, p.XHTTP)):
            m.reconcile(server)
        self.assertEqual([call.args[0] for call in api.call_args_list], ["rmu", "rmu", "adu", "adu"])
        self.assertEqual(api.call_args_list[1].args[1], "-tag=" + p.XHTTP)
        self.assertEqual(m.accounts(json.loads(api.call_args.kwargs["data"]), p.XHTTP), xhttp)

    def test_live_acl(self):
        server = p.server(self.c)
        empty = p.server(dict(self.c, users={}))
        self.assertEqual(server["routing"], empty["routing"])
        self.assertEqual(server["api"]["listen"], "127.0.0.1:10085")
        current = m.accounts(server)
        stale = dict(current, **{"alice@vpn": ("obsolete", p.FLOW), "-old@az": ("old", p.FLOW)})
        with (patch.object(m, "running_accounts", side_effect=[stale, current]),
              patch.object(m, "api") as api):
            m.reconcile(server)
            remove, add = api.call_args_list
            self.assertEqual(remove.args, ("rmu", "-tag=clients", "--", "alice@vpn", "-old@az"))
            self.assertEqual(add.args, ("adu", "stdin:"))
            self.assertEqual(m.accounts(json.loads(add.kwargs["data"])), {"alice@vpn": current["alice@vpn"]})
        with patch.object(m, "running_accounts", return_value=stale), patch.object(m, "api"):
            with self.assertRaisesRegex(ValueError, "не подтвердил"):
                m.reconcile(server)

    def test_failed_withdrawal_keeps_intent(self):
        target = dict(self.c, users={})
        with (tempfile.TemporaryDirectory() as td, patch.object(m, "ETC", Path(td)),
              patch.object(m, "read", return_value=self.c), patch.object(m, "close_access") as stop,
              patch.object(n, "discover", side_effect=ValueError("preflight"))):
            with self.assertRaisesRegex(ValueError, "preflight"):
                m.apply(target)
            stop.assert_called_once()
            self.assertEqual(json.loads((Path(td) / "pending.json").read_bytes()), target)

    def test_happ_bot_private(self):
        msg = SimpleNamespace(chat=SimpleNamespace(type="private", id=42), answer=AsyncMock())
        cb = SimpleNamespace(message=msg, from_user=SimpleNamespace(id=42))
        link = "https://sub.example/az/happ-secret"
        with patch.object(bot, "vl_call", AsyncMock(side_effect=[{"alice": 0}, {"happ": link}])), \
                patch.object(bot, "vl_link", AsyncMock()) as send:
            asyncio.run(bot.vl_menu(cb, AsyncMock(), "happ:alice"))
            self.assertEqual(send.await_args.args[-1], link)
            msg.chat.type = "group"
            asyncio.run(bot.vl_menu(cb, AsyncMock(), "happ:alice"))
            send.assert_awaited_once()

    def test_full_requires_distinct_button(self):
        msg = SimpleNamespace(chat=SimpleNamespace(type="private", id=42), answer=AsyncMock())
        cb = SimpleNamespace(message=msg, from_user=SimpleNamespace(id=42))
        for op, scope in (("happ", "az"), ("happfull", "both")):
            with patch.object(bot, "vl_call", AsyncMock(side_effect=[{"alice": 0}, {"happ": scope}])) as call, \
                    patch.object(bot, "vl_link", AsyncMock()) as send:
                asyncio.run(bot.vl_menu(cb, AsyncMock(), op + ":alice"))
                self.assertEqual(call.await_args.args, ("subscriptions", "alice", "--happ", scope))
                self.assertEqual(send.await_args.args[-1], scope)

    def test_xhttp_bot_navigation_and_settings(self):
        chat = SimpleNamespace(type="private", id=42)
        msg = SimpleNamespace(chat=chat, from_user=chat, answer=AsyncMock(), text="24443")
        cb = SimpleNamespace(message=msg, from_user=chat)
        state = AsyncMock()
        info = options.summary(dict(self.c, xhttp_port=24443))
        def cli(*args):
            return {"alice": dict(expires=0)} if args[0] == "list" else info
        with (patch.object(bot, "vl_call", AsyncMock(side_effect=cli)) as call,
              patch.object(bot, "show", AsyncMock()) as show, patch.object(bot, "kb", lambda rows: rows)):
            def menu(action):
                asyncio.run(bot.vl_menu(cb, state, action))
                return [value for row in show.await_args.args[2] for _, value in row]
            self.assertIn("vl:field:xhttp-port", menu("settings"))
            self.assertIn("XHTTP · TCP 24443", show.await_args.args[1])
            menu("field:xhttp-port")
            state.update_data.assert_awaited_with(field="xhttp-port")
            state.get_data.return_value = dict(field="xhttp-port")
            with patch.object(bot, "is_admin", return_value=True):
                for port in ("24443", "0"):
                    msg.text = port
                    asyncio.run(bot.vl_setting_input(msg, state))
                    call.assert_awaited_with("settings", "--xhttp-port=" + port, "--prepare", "42")
            self.assertEqual(menu("download:alice"), ["vl:tcp:alice", "vl:xhttp:alice", "vl:user:alice"])
            self.assertIn("vl:field:subscription-port", menu("settings"))
            self.assertIn("vl:field:only-xhttp", menu("inputs"))
            info["tls_port"] = 8443
            self.assertIn("vl:primary:tls", menu("inputs"))
            self.assertIn("vl:tls-xhttp:alice", menu("download:alice"))
            self.assertIn("vl:tls-xhapp:alice", menu("tls-xhttp:alice"))
            info["tls_port"] = 0
            info.update(primary="xhttp")
            self.assertEqual(menu("download:alice")[0], "vl:xhttp:alice")
            saved_port = info["port"]
            info["port"] = 0
            self.assertIn("vl:xhapp:alice", menu("download:alice"))
            self.assertEqual(menu("download:alice")[-1], "vl:user:alice")
            with patch.object(bot, "is_admin", return_value=True):
                state.get_data.return_value = dict(field="only-xhttp")
                msg.text = "443"
                asyncio.run(bot.vl_setting_input(msg, state))
                call.assert_awaited_with("settings", "--port", "0", "--xhttp-port", "443",
                                         "--primary", "xhttp", "--prepare", "42")
            info.update(primary="tcp", port=saved_port)
            self.assertEqual(menu("tcp:alice")[-1], "vl:download:alice")
            actions = menu("xhttp:alice")
            self.assertIn("vl:xhapp:alice", actions)
            self.assertIn("vl:xboth:alice", actions)
            self.assertIn("vl:xngboth:alice", actions)
            self.assertIn("vl:xngvpn:alice", actions)
            self.assertNotIn("vl:singbox:alice", actions)
            info["base"] = ""
            self.assertEqual(menu("xhttp:alice"), ["vl:xfileh:alice", "vl:xfileng:alice",
                                                   "vl:xfilevpn:alice", "vl:download:alice"])
            info["xhttp_port"] = 0
            self.assertIn("vl:happ:alice", menu("download:alice"))
            self.assertIn("vl:field:xhttp-port", menu("settings"))
            self.assertEqual(menu("xboth:alice"), ["vl:download:alice"])
            msg.answer.reset_mock()
            del info["xhttp_port"]
            self.assertNotIn("vl:field:xhttp-port", menu("settings"))
            self.assertNotIn("vl:xhttp:alice", menu("download:alice"))
            chat.type = "group"
            call.reset_mock()
            asyncio.run(bot.vl_menu(cb, state, "xhapp:alice"))
            call.assert_not_awaited()

    def test_xhttp_delivery_scope_and_home(self):
        chat = SimpleNamespace(type="private", id=42)
        msg = SimpleNamespace(chat=chat)
        cb = SimpleNamespace(message=msg, from_user=chat)
        for op, target, scope in (("xhapp", "happ", "az"), ("xboth", "happ", "both"),
                                  ("xng", "v2rayng", "az"), ("xtun", "v2rayng-tun", "az"),
                                  ("xngboth", "v2rayng", "both"), ("xngvpn", "v2rayng", "vpn"),
                                  ("xfileh", "happ", None), ("xfileng", "v2rayng", None),
                                  ("xfilevpn", "vpn", None)):
            events = []
            result = {target: "url"} if scope else ({"az": "private", "vpn": "file"} if target == "vpn" else "file")
            with (self.subTest(op=op), patch.object(bot, "vl_call", AsyncMock(side_effect=[
                    {"alice": {"expires": 0}}, {"xhttp_port": 24443}, result])) as call,
                  patch.object(bot, "vl_link", AsyncMock(side_effect=lambda *a: events.append(a[-1]))),
                  patch.object(bot, "vl_document", AsyncMock(side_effect=lambda *a: events.append(a[-1]))),
                  patch.object(bot, "vl_home", AsyncMock(side_effect=lambda *a: events.append("home")))):
                asyncio.run(bot.vl_menu(cb, AsyncMock(), op + ":alice"))
                if scope:
                    option = "--v2rayng" if op in ("xngboth", "xngvpn") else "--happ"
                    call.assert_awaited_with("subscriptions", "alice", "--xhttp", option, scope)
                    self.assertEqual(events, ["url", "home"])
                else:
                    args = [] if target == "vpn" else ["--android", target]
                    call.assert_awaited_with("export", "alice", "--xhttp", *args)
                    self.assertEqual(events, ["file", "home"])

    def test_download_menu_only_lists_formats(self):
        chat = SimpleNamespace(type="private", id=42)
        cb = SimpleNamespace(message=SimpleNamespace(chat=chat), from_user=chat)
        with (patch.object(bot, "vl_call", AsyncMock(return_value={"alice": 0})) as call,
              patch.object(bot, "stats", return_value="traffic"),
              patch.object(bot, "show", AsyncMock()) as show):
            def buttons(action):
                asyncio.run(bot.vl_menu(cb, AsyncMock(), action + ":alice"))
                return [b.callback_data for row in show.await_args.args[2].inline_keyboard for b in row]
            self.assertEqual(buttons("user"), ["vl:download:alice", "vl:rotate:alice", "vl:delete:alice", "vl:menu"])
            self.assertEqual(buttons("download"), ["vl:" + op + ":alice" for op in
                             ("happ", "happfull", "v2rayng", "v2rayng-tun", "singbox", "send",
                              "vpnsub", "vpnlink", "sendvpn", "user")])
            self.assertEqual([a.args for a in call.await_args_list], [("list", "--all")] * 2)

    def test_client_card_returns_home_after_each_delivery(self):
        for op in ("send", "sendvpn", "happ", "happfull", "v2rayng", "v2rayng-tun", "singbox", "vpnsub", "vpnlink",
                   "connect-az", "connect-both", "connect-vpn"):
            events = []
            msg = SimpleNamespace(chat=SimpleNamespace(type="private", id=42),
                                  answer=AsyncMock(side_effect=lambda text, **kw: events.append(text)))
            cb = SimpleNamespace(message=msg, from_user=SimpleNamespace(id=42))
            send = AsyncMock(side_effect=lambda *args, **kw: events.append("sent"))
            with (self.subTest(op=op), patch.object(bot, "vl_send", send),
                  patch.object(bot, "vl_link", send),
                  patch.object(bot, "vl_call", AsyncMock(side_effect=[
                      {"alice": 0}, {"happ": "url", op: "url", "vpn": "sub", "link": "uri", "page": "url"}])) as call,
                  patch.object(bot, "menu_header", return_value="home"),
                  patch.object(bot, "main_menu", return_value="keyboard")):
                state = AsyncMock()
                asyncio.run(bot.vl_menu(cb, state, op + ":alice"))
                state.clear.assert_awaited_once()
                self.assertEqual(events, ["sent", "home"])
                if op == "vpnsub":
                    self.assertEqual(call.await_args.args, ("subscriptions", "alice", "--vpn-only"))
                    self.assertEqual(send.await_args.args[-1], "sub")
                if op == "vpnlink":
                    self.assertEqual(send.await_args.args[-1], "uri")
                msg.answer.assert_awaited_once_with("home", parse_mode="HTML", reply_markup="keyboard")

    def test_bot_private_only(self):
        msg = SimpleNamespace(chat=SimpleNamespace(type="group", id=-1), answer=AsyncMock())
        with patch.object(bot, "vl_call", new_callable=AsyncMock) as call:
            asyncio.run(bot.vl_menu(SimpleNamespace(message=msg), None, "send:alice"))
            call.assert_not_called()

    def test_confirmation_is_bound_short_lived_and_single_use(self):
        with tempfile.TemporaryDirectory() as td, patch.object(m, "CONFIRM", Path(td)):
            def issue():
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    m.confirmation(self.c, SimpleNamespace(cmd="prepare", action="delete", name="alice", admin=42))
                return json.loads(buf.getvalue())

            def confirm(nonce, admin=42):
                args = SimpleNamespace(cmd="confirm", nonce=nonce, admin=admin)
                m.confirmation(self.c, args)
                self.assertEqual((args.cmd, args.name), ("delete", "alice"))

            nonce = issue()
            confirm(nonce)
            with self.assertRaises(FileNotFoundError):
                confirm(nonce)
            with self.assertRaises(ValueError):
                confirm(issue(), 43)
            nonce = issue()
            self.c["users"]["alice"] = p.new_user()
            with self.assertRaises(ValueError):
                confirm(nonce)
            nonce = issue()
            with patch.object(m.time, "time", return_value=9999999999), self.assertRaises(FileNotFoundError):
                confirm(nonce)

    @unittest.skipUnless(__import__("importlib.util").util.find_spec("segno") and shutil.which("zbarimg"), "QR tools unavailable")
    def test_bot_export_roundtrip(self):
        with patch.object(n, "discover", return_value=[self.c["fake"]]):
            data = m.export(self.c, "alice")
        seen = {}

        async def document(path, **kwargs):
            self.assertFalse(kwargs["protect_content"])
            seen[path.name] = json.loads(path.read_text())

        async def photo(path, **kwargs):
            self.assertFalse(kwargs["protect_content"])
            seen[path.name] = subprocess.check_output(
                ["zbarimg", "-q", "--raw", path], stderr=subprocess.DEVNULL, text=True).strip()

        msg = SimpleNamespace(answer=AsyncMock(), answer_document=document, answer_photo=photo)
        with patch.object(bot, "vl_call", AsyncMock(return_value=data)), patch.object(bot, "FSInputFile", Path):
            asyncio.run(bot.vl_send(msg, "alice"))
            self.assertEqual(seen, {"az-alice.json": data["az"], "subscription.png": data["subscription"]})
            asyncio.run(bot.vl_send(msg, "alice", "vpn"))
            remote = "sing-box://import-remote-profile?url=https%3A%2F%2Fsub.example%2Faz%2Fabc#Test"
            asyncio.run(bot.vl_link(msg, "singbox", "sing-box", remote))
            self.assertEqual(seen.pop("singbox.png"), remote)
            vpn = "https://sub.example/az/" + "a"*64 + "#Prague%20%C2%B7%20VPN"
            asyncio.run(bot.vl_link(msg, "vpn", "Полный VPN", vpn))
            self.assertEqual(seen.pop("vpn.png"), vpn)
        self.assertEqual(seen, {"az-alice.json": data["az"], "vpn-alice.json": data["vpn"],
                                "link.png": data["link"], "subscription.png": data["subscription"]})

    def test_forward_and_copy_subscription(self):
        msg = SimpleNamespace(answer=AsyncMock(), answer_photo=AsyncMock())
        for value in ("https://sub.example/az/abc", "vless://example?type=tcp&spx=" + "a" * 300):
            with patch.object(bot, "FSInputFile", Path):
                asyncio.run(bot.vl_link(msg, "happ", "Happ", value))
            self.assertEqual(msg.answer.await_args.args[0], "Happ\n<code>" + value.replace("&", "&amp;") + "</code>")
            kw = msg.answer.await_args_list[0].kwargs
            self.assertFalse(kw["protect_content"])
            self.assertTrue(kw["disable_web_page_preview"])
            self.assertEqual(kw["parse_mode"], "HTML")
            self.assertIsNone(kw.get("reply_markup"))
            msg.answer.reset_mock()

    def test_standalone_menu_and_later_awg(self):
        with tempfile.TemporaryDirectory() as tmp, patch.multiple(
                bot, STATS_PY=str(Path(tmp)/"awg_stats.py"), SERVICES_ENV=str(Path(tmp)/"services.env"),
                VLESS=sys.executable, kb=lambda rows: rows):
            (Path(tmp)/".vless-tools").touch()
            menu = str(bot.main_menu())
            for action in ("vl:menu", "info:server", "doctor:run"):
                self.assertIn(action, menu)
            self.assertNotIn("clients:menu", menu)
            Path(bot.SERVICES_ENV).touch()
            self.assertIn("clients:menu", str(bot.main_menu()))

    def test_bot_hidden_when_disabled(self):
        with patch.object(bot, "kb", side_effect=lambda rows: rows), patch.object(bot, "layers_available", return_value=(True, False)):
            with patch.object(bot, "VLESS", "/no/such/az-vless"):
                self.assertNotIn("vl:menu", str(bot.main_menu()))
            with patch.object(bot, "VLESS", sys.executable):
                self.assertIn("vl:menu", str(bot.main_menu()))

    def test_rollback(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            paths = dict(ETC=root, STATE=root/"state", SERVER=root/"server", FEED=root/"feed",
                         CURRENT=root/"current", CTL=root/"ctl", UNIT=root/"units")
            paths["UNIT"].mkdir()
            with (patch.multiple(m, **paths), patch.object(m, "check"), patch.object(m, "system") as system,
                  patch.object(m, "reserve"), patch.object(n, "down"),
                  patch.object(n, "discover", return_value=[self.c["fake"]]),
                  patch.object(n, "present", return_value=(False,)*3), patch.object(m, "activate") as activate):
                m.apply(self.c, root/"release", fresh=True)
                before = {f: f.read_bytes() for f in root.rglob("*") if f.is_file()}
                self.assertEqual(m.STATE.stat().st_mode & 0o777, 0o600)
                changed = copy.deepcopy(self.c)
                changed["users"]["bob"] = p.new_user()
                activate.side_effect = [ValueError("startup"), None]
                with self.assertRaisesRegex(ValueError, "startup"):
                    m.apply(changed, root/"next")
                self.assertEqual(m.CURRENT.readlink(), root/"release")
                self.assertEqual(before, {f: f.read_bytes() for f in root.rglob("*") if f.is_file()})
                self.assertNotIn("awg", str(system.call_args_list))

    def test_failed_sync_stops_only_module(self):
        with (patch.object(m, "read", side_effect=ValueError("drift")), patch.object(m, "system") as system,
              patch.object(m, "installed", side_effect=lambda *names: names)):
            with self.assertRaises(ValueError):
                m.sync()
            system.assert_called_once_with("stop", m.ENTRY, m.SUB, m.PROXY, m.CORE)


if __name__ == "__main__":
    unittest.main()
