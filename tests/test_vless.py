"""Offline regression tests. No root, active services, network or real secrets."""
import asyncio
import copy
import ipaddress
import json
import os
from pathlib import Path
import socket
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch, AsyncMock
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "vless"), str(ROOT / "bot")]
import aiogram_stub
aiogram_stub.install()
os.environ.update(AWG_BOT_TOKEN="123456:AAstub", AWG_BOT_ADMINS="42", AWG_SERVICES_ENV="/nonexistent")
import awg_bot as bot
import feed
import manage as m
import network as n
import profiles as p
import units


def fixture():
    return dict(version=1, host="vpn.example", sni="tls.example", port=38443, base="https://sub.example/az",
                fake="198.18.0.0/15", az="172.29.240.0/24", vpn="172.28.240.0/24",
                private="K"*43, public="P"*43, sid="a"*16, users={"alice": p.new_user()})


class Profiles(unittest.TestCase):
    def setUp(self):
        self.c = fixture()
        self.u = self.c["users"]["alice"]

    def test_alt(self):
        c = self.c
        for src, fake in (("10", "10.30"), ("172", "172.30"), ("172", "198.18")):
            text = f"ip saddr {src}.28.0.0/15 ip daddr {fake}.0.0/15 dnat to ip daddr map @mapping"
            self.assertEqual(n.mapping(text), (src, fake+".0.0/15"))
        self.assertEqual(n.allocate("172", [ipaddress.ip_network(c["az"])], "az"), "172.29.239.0/24")
        with self.assertRaises(ValueError):
            n.mapping("unknown / old backend")

    def test_ports(self):
        for rule in ("-A PREROUTING -p tcp --dport 443 -j DNAT --to :50443",
                     "tcp dport { 80, 440-445 } redirect to :50443"):
            self.assertTrue(n.redirected(rule, 443))
            self.assertFalse(n.redirected(rule, 8443))
        self.assertFalse(n.redirected("udp dport 443 redirect to :50443", 443))
        self.assertIn("38443", units.units(self.c)[m.ENTRY])

    def test_separation(self):
        c, u = self.c, self.u
        with patch.object(n, "discover", return_value=[c["fake"]]):
            result = m.export(c, "alice")
        self.assertNotIn(c["private"], str(result))
        self.assertNotIn(u["vpn"], str(result["az"]))
        self.assertNotIn(u["az"], str(result["vpn"]))
        self.assertIn("@vpn.example:38443?", result["link"])
        self.assertEqual(result["az"]["dns"]["servers"], ["172.29.240.1"])
        self.assertNotIn("routing", result["vpn"])
        self.assertEqual([o["sendThrough"] for o in p.server(c)["outbounds"][-2:]],
                         ["172.29.240.2", "172.28.240.2"])

    def test_reject(self):
        for text in ("", "garbage", ", 198.18.0.0/15, 0.0.0.0/0"):
            with self.assertRaises(ValueError):
                p.routes(text, self.c["fake"])
        for changes in (dict(base="http://plain.example"), dict(port=70000), dict(sni="x\nbad"),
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

    def test_bot_private_only(self):
        msg = SimpleNamespace(chat=SimpleNamespace(type="group", id=-1), answer=AsyncMock())
        with patch.object(bot, "vl_call", new_callable=AsyncMock) as call:
            asyncio.run(bot.vl_menu(SimpleNamespace(message=msg), None, "send:alice"))
            call.assert_not_called()

    @unittest.skipUnless(shutil.which("qrencode") and shutil.which("zbarimg"), "QR tools unavailable")
    def test_bot_export_roundtrip(self):
        with patch.object(n, "discover", return_value=[self.c["fake"]]):
            data = m.export(self.c, "alice")
        seen = {}

        async def document(path, **kwargs):
            self.assertTrue(kwargs["protect_content"])
            seen[path.name] = json.loads(path.read_text())

        async def photo(path, **kwargs):
            self.assertTrue(kwargs["protect_content"])
            seen[path.name] = subprocess.check_output(
                ["zbarimg", "-q", "--raw", path], stderr=subprocess.DEVNULL, text=True).strip()

        msg = SimpleNamespace(answer=AsyncMock(), answer_document=document, answer_photo=photo)
        with patch.object(bot, "vl_call", AsyncMock(return_value=data)), patch.object(bot, "FSInputFile", Path):
            asyncio.run(bot.vl_send(msg, "alice"))
        self.assertEqual(seen, {"az-alice.json": data["az"], "vpn-alice.json": data["vpn"],
                                "link.png": data["link"], "subscription.png": data["subscription"]})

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
        with patch.object(n, "discover", side_effect=ValueError("drift")), patch.object(m, "system") as system:
            with self.assertRaises(ValueError):
                m.sync(self.c)
            system.assert_called_once_with("stop", m.ENTRY, m.PROXY, m.CORE, m.SUB)


if __name__ == "__main__":
    unittest.main()
