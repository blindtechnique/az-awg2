"""Exercise the actual bot callbacks, name submission and long-link delivery."""
import asyncio
import hashlib
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import aiogram_stub

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "bot"), str(ROOT / "overlay/bin")]
aiogram_stub.install()
os.environ.update(AWG_BOT_TOKEN="123456:AAstub", AWG_BOT_ADMINS="42",
                  AWG_SERVICES_ENV="/nonexistent/testa/services.env")
import awg_bot as bot
import client_testa
import testa_original


class ClientPresets(unittest.TestCase):
    def test_original_packet(self):
        self.assertEqual(len(testa_original.INITIAL), 1200)
        self.assertEqual(hashlib.sha256(testa_original.INITIAL).hexdigest(),
                         "06a05662b20250c3deb761ae258fb6ae84948166c6a749c09e3882248aee1222")

    def test_legacy_packet_survives_without_generator(self):
        original = "I1 = <b 0x" + testa_original.INITIAL.hex() + ">"
        with patch.object(client_testa, "new_initial", side_effect=AssertionError):
            block = client_testa.render("Jc = 4", "testa", saved=[original])
            self.assertIn(original, block.splitlines())
            with self.assertRaises(ValueError):
                client_testa.render("", "testa", saved=[])

    def test_choices(self):
        for svc in bot.SVC_TITLE:
            for ttl in ("", "6h"):
                for preset in ("default", "testa", "testb", "testc"):
                    with self.subTest(svc=svc, ttl=ttl, preset=preset):
                        asyncio.run(self.choose(svc, ttl, preset))

    async def choose(self, svc, ttl, preset):
        msg = SimpleNamespace(chat=SimpleNamespace(id=42), message_id=1, text="phone",
                              answer=AsyncMock(), delete=AsyncMock())
        cb = SimpleNamespace(message=msg, answer=AsyncMock(),
                             data=f"tempad:{svc}:{ttl}" if ttl else f"awgsvc:{svc}")
        state = AsyncMock()
        with patch.object(bot, "primary_version", return_value="3.1"), \
                patch.object(bot, "show", new_callable=AsyncMock) as show, \
                patch.object(bot, "run", return_value=(0, "", "")) as run, \
                patch.object(bot, "send_awg_files", new_callable=AsyncMock) as send, \
                patch.object(bot, "menu_header", return_value="menu"), patch.object(bot, "main_menu"):
            await bot.on_cb(cb, state)
            buttons = show.await_args.args[2].inline_keyboard
            cb.data = f"awgpreset:{svc}:{ttl}:{preset}"
            self.assertIn(cb.data, [b.callback_data for row in buttons for b in row])
            await bot.on_cb(cb, state)
            state.get_data.return_value = state.set_data.await_args.args[0]
            await bot.on_name(msg, state)
            cmd = [bot.CLIENT_SH, "add", "phone", svc]
            if ttl:
                cmd += ["--ttl", ttl]
            if preset != "default":
                cmd += ["--client-preset", preset]
            run.assert_called_once_with(cmd)
            send.assert_awaited_once_with(42, svc, "phone")

    def test_legacy_and_unknown_callbacks(self):
        async def check():
            cb = SimpleNamespace(message=SimpleNamespace(chat=SimpleNamespace(id=42)), answer=AsyncMock())
            with patch.object(bot, "primary_version", return_value="3.0"), \
                    patch.object(bot, "ask_name", new_callable=AsyncMock) as ask:
                for preset in ("testa", "testb", "testc", "invalid"):
                    cb.data = f"awgpreset:vpn3::{preset}"
                    await bot.on_cb(cb, AsyncMock())
                cb.data = "awgpreset:vpn::invalid"
                await bot.on_cb(cb, AsyncMock())
                ask.assert_not_awaited()
                cb.data = "awgsvc:vpn3"
                await bot.on_cb(cb, AsyncMock())
                self.assertEqual(ask.await_args.kwargs["preset"], "default")
        asyncio.run(check())

    def test_dense_qr_is_a_photo_like_beta(self):
        with tempfile.TemporaryDirectory() as root, patch.object(bot, "FSInputFile", side_effect=lambda path, **kw: path), \
                patch.object(bot.bot, "send_document", new_callable=AsyncMock) as doc, \
                patch.object(bot.bot, "send_photo", new_callable=AsyncMock, create=True) as photo:
            conf = Path(root) / "phone-am.conf"
            conf.write_text("[Interface]\nI1 = <b 0x" + "01" * 1200 + ">")
            qr = Path(root) / "phone.conf.png"
            qr.write_bytes(b"png")
            asyncio.run(bot.send_snapshot(42, "vpn", "phone", str(conf), str(qr), ""))
            doc.assert_awaited_once()
            self.assertEqual(doc.await_args.args, (42, str(conf)))
            photo.assert_awaited_once()
            self.assertEqual(photo.await_args.args, (42, str(qr)))

    def test_resend_uses_saved_marker(self):
        with tempfile.TemporaryDirectory() as root, patch.object(bot, "CLIENT_DIR", root), \
                patch.object(bot.bot, "send_document", new_callable=AsyncMock) as send, \
                patch.object(bot.bot, "send_message", new_callable=AsyncMock), patch.object(bot, "FSInputFile"):
            path = Path(root) / "vpn/vpn-phone-am.conf"
            path.parent.mkdir()
            for label in ("TestA", "TestB", "TestC", ""):
                path.write_text("# awg-client-preset = " + label.lower() if label else "[Interface]")
                asyncio.run(bot.send_snapshot(42, "vpn", "phone", str(path), "", ""))
                caption = send.await_args.kwargs["caption"]
                self.assertEqual([x for x in ("TestA", "TestB", "TestC") if x in caption],
                                 [label] if label else [])

    def test_packet_shapes(self):
        import re
        self.assertEqual(client_testa.PACKETS["testc"], "<r 64>")
        match = re.fullmatch(r"<r 2><b 0x([0-9a-f]+)><rc 62><b 0x([0-9a-f]+)>",
                             client_testa.PACKETS["testb"])
        self.assertIsNotNone(match)
        packet = b"ID" + bytes.fromhex(match[1]) + b"a" * 62 + bytes.fromhex(match[2])
        self.assertEqual(len(packet), 128)
        self.assertEqual(packet[2:13].hex(), "858000010002000000003e")
        self.assertEqual(packet[75:96], b"\x04cdns\x06icloud\x03com\0\0\1\0\1")
        for offset in (96, 112):
            self.assertEqual(packet[offset:offset+12].hex(), "c00c000100010000012c0004")

    def test_delivery_rebuilds_from_selected_conf(self):
        import importlib.util
        import runpy
        exporter = Path(client_testa.__file__).with_name("awg-export.py")
        decode = runpy.run_path(str(exporter))["decode_vpn_uri"]
        import json
        sent = []
        async def document(chat, path, **kwargs):
            sent.append(Path(path).read_bytes())
        photos = []
        async def photo(chat, path, **kwargs):
            import shutil, subprocess
            if shutil.which("zbarimg"):
                photos.append(subprocess.check_output(["zbarimg", "--quiet", "--raw", "-Sdisable", "-Sqrcode.enable", str(path)]).rstrip())
            self.assertTrue(Path(path).read_bytes().startswith(b"\x89PNG"))
        async def message(chat, text, **kwargs):
            if text.startswith("<code>"):
                uri = text[6:-7]
                sent.append(json.loads(decode(uri)["containers"][0]["awg"]["last_config"])["config"].encode())
        with tempfile.TemporaryDirectory() as root, patch.object(bot, "CLIENT_DIR", root), \
                patch.object(bot, "EXPORT_PY", str(exporter)), \
                patch.object(bot, "FSInputFile", side_effect=lambda p, **kw: p), \
                patch.object(bot.bot, "send_document", document), \
                patch.object(bot.bot, "send_photo", photo, create=True), patch.object(bot.bot, "send_message", message):
            svc = "awg2" if (ROOT / "bin").exists() else "vpn"
            base = Path(root) / svc
            base.mkdir()
            raw = b"[Interface]\nPrivateKey = selected\nAddress = 10.0.0.2/32\n[Peer]\nPublicKey = server\nEndpoint = example.org:1234\n"
            (base / (svc + "-alice-vpn-am.conf")).write_bytes(raw)
            for suffix in (".png", ".conf.png", ".vpn"):
                (base / (svc + "-alice-vpn" + suffix)).write_bytes(b"wrong client")
            asyncio.run(bot.send_awg_files(42, svc, "alice-vpn"))
            self.assertEqual(sent, [raw, raw])
            import shutil
            if shutil.which("zbarimg") and importlib.util.find_spec("segno"):
                self.assertEqual(photos, [raw.rstrip()])

    def test_long_testa_qr(self):
        import importlib.util
        import runpy
        import shutil
        import subprocess
        from contextlib import ExitStack

        if not shutil.which("zbarimg") or not importlib.util.find_spec("segno"):
            self.skipTest("QR round trip requires segno and zbarimg")
        exporter = Path(client_testa.__file__).with_name("awg-export.py")
        api = runpy.run_path(str(exporter))
        # Random QR patterns can also look like a linear barcode to ZBar.
        def scan(path):
            return subprocess.check_output(["zbarimg", "--quiet", "--raw", "-Sdisable", "-Sqrcode.enable", str(path)],
                                           stderr=subprocess.DEVNULL).removesuffix(b"\n")

        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / "antizapret3"
            directory.mkdir()
            conf = directory / "antizapret3-phone-am.conf"
            image = directory / "antizapret3-phone.conf.png"
            link = directory / "antizapret3-phone.vpn"
            for packet in (testa_original.INITIAL, client_testa.new_initial()):
                raw = ("[Interface]\n# awg-client-preset = testa\nPrivateKey = " + "aB+" * 14 + "c=\n"
                       "Address = 10.29.10.2/32\nDNS = 10.29.8.1, 10.29.8.1\nMTU = 1280\n"
                       "Jc = 0\nJmin = 16\nJmax = 120\nH1 = 123456-654321\nS1 = 11\nS2 = 12\n"
                       "S3 = 13\nS4 = 14\nRandomTrailers = on\nDisableCookies = on\n"
                       "HeaderProtectionKey = " + "cD/" * 14 + "a=\n"
                       "I1 = <b 0x" + packet.hex() + ">\n\n[Peer]\nPublicKey = " + "dE+" * 14 + "f=\n"
                       "PresharedKey = " + "fg/" * 14 + "h=\nEndpoint = Vpn.example.org:785\n"
                       "AllowedIPs = 10.29.10.0/24, 10.29.8.1/32, 192.0.2.0/24\n"
                       "PersistentKeepalive = 15\n").encode()
                expected = raw.replace(packet.hex().encode(), packet.hex().upper().encode())
                self.assertGreater(len(raw), 2953)
                with ExitStack() as undo:
                    api["publish"](conf, raw, undo)
                    undo.pop_all()
                uri = link.read_bytes()
                self.assertEqual(scan(image), expected)
                image.unlink()
                api["tree"](Path(tmp), "--migrate-tree")
                self.assertEqual(scan(image), expected)
                self.assertEqual(conf.read_bytes(), raw)
                self.assertEqual(link.read_bytes(), uri)
                api["verify_uri"](uri.decode().strip(), raw.decode(), "phone")
                if importlib.util.find_spec("qrcode"):
                    with patch.dict(sys.modules, segno=None):
                        self.assertTrue(api["write_qr"](raw.decode(), str(image)))
                        self.assertEqual(scan(image), expected)
                sent, originals = [], []
                async def document(chat, path, **kwargs):
                    if str(path).endswith(".conf"):
                        self.assertEqual(Path(path).read_bytes(), raw)
                    elif str(path).endswith(".png"):
                        originals.append(scan(path))
                async def photo(chat, path, **kwargs):
                    sent.append(scan(path))
                with patch.object(bot, "CLIENT_DIR", tmp), patch.object(bot, "EXPORT_PY", str(exporter)), \
                        patch.object(bot, "FSInputFile", side_effect=lambda p, **kw: p), \
                        patch.object(bot.bot, "send_document", document), \
                        patch.object(bot.bot, "send_photo", photo, create=True), \
                        patch.object(bot.bot, "send_message", new_callable=AsyncMock):
                    asyncio.run(bot.send_awg_files(42, "antizapret3", "phone"))
                    with patch.object(bot.bot, "send_photo", side_effect=bot.TelegramBadRequest("photo")):
                        asyncio.run(bot.send_awg_files(42, "antizapret3", "phone"))
                self.assertEqual(sent, [expected])
                self.assertEqual(originals, [expected, expected])
                # If routes alone exceed capacity, never leave a stale QR.
                self.assertFalse(api["write_qr"](raw.decode() + "10.0.0.1/32, " * 400, str(image)))
                self.assertFalse(image.exists())
                self.assertIsNone(api["qr_segments"]("I1 = <b 0x" + packet.hex() + ">\n"))

    def test_testa_with_41_routes(self):
        import importlib.util
        import runpy
        import shutil
        import subprocess
        if not shutil.which("zbarimg") or not importlib.util.find_spec("segno"):
            self.skipTest("QR round trip requires segno and zbarimg")
        exporter = Path(client_testa.__file__).with_name("awg-export.py")
        api = runpy.run_path(str(exporter))
        packet = client_testa.new_initial()
        # Synthetic addresses, same field lengths as the failing split profile.
        routes = [f"10.10.{n}.0/24" for n in range(100, 141)]
        key = "aB+/" * 10 + "Zx0="
        dns = "DNS = 10.29.8.1, 10.29.8.1"
        raw = f"""[Interface]
PrivateKey = {key}
Address = 10.29.10.2/32
{dns}
MTU = 1280
# awg-client-preset = testa

Jc = 0
Jmin = 16
Jmax = 120
S1 = 11
S2 = 12
S3 = 13
S4 = 14
H1 = 123456789
H2 = 234567891
H3 = 1234567891
H4 = 2345678912
HeaderProtectionKey = {key}
ContentPaddingAddition = 10-120
RekeyAfterTime = 120-130
RekeyTimeout = 5-6
RejectAfterTime = 180-190
KeepaliveTimeout = 9-10
MaxHandshakeAttempts = 10-15
RandomTrailers = on
DisableCookies = on
I1 = <b 0x{packet.hex()}>

[Peer]
PublicKey = {key}
PresharedKey = {key}
Endpoint = long.test.example.org:785
AllowedIPs = {", ".join(routes)}
PersistentKeepalive = 15
"""
        self.assertEqual(len(raw.encode()), 3812)
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / "antizapret3"
            directory.mkdir()
            conf = directory / "antizapret3-phone-am.conf"
            link = directory / "antizapret3-phone.vpn"
            image = directory / "antizapret3-phone.conf.png"
            conf.write_bytes(raw.encode())
            uri = api["build_vpn_uri"](api["parse_conf"](raw), "phone") + "\n"
            link.write_bytes(uri.encode())
            api["tree"](Path(tmp), "--migrate-tree")
            self.assertEqual(conf.read_bytes(), raw.encode())
            self.assertEqual(link.read_bytes(), uri.encode())
            def verify():
                text = subprocess.check_output(["zbarimg", "--quiet", "--raw", "-Sdisable", "-Sqrcode.enable", image],
                                               stderr=subprocess.DEVNULL, text=True)
                self.assertIn(dns, text.splitlines())
                saved = api["parse_conf"](raw)
                decoded = api["parse_conf"](text)
                self.assertEqual(decoded["interface"]["I1"], "<b 0x" + packet.hex().upper() + ">")
                decoded["interface"]["I1"] = saved["interface"]["I1"]
                self.assertEqual(decoded["interface"], saved["interface"])
                self.assertEqual(decoded["peer"]["AllowedIPs"].split(","), routes)
                decoded["peer"]["AllowedIPs"] = ", ".join(routes)
                self.assertEqual(decoded["peer"], saved["peer"])
            verify()
            if importlib.util.find_spec("qrcode"):
                with patch.dict(sys.modules, segno=None):
                    self.assertTrue(api["write_qr"](raw, str(image)))
                    verify()

    def test_large_uri(self):
        with tempfile.TemporaryDirectory() as root, patch.object(bot, "CLIENT_DIR", root), \
                patch.object(bot.bot, "send_document", new_callable=AsyncMock) as send, \
                patch.object(bot, "FSInputFile") as file:
            path = Path(root) / "vpn/vpn-phone.vpn"
            path.parent.mkdir()
            path.write_text("vpn://" + "a" * 4500)
            asyncio.run(bot.send_snapshot(42, "vpn", "phone", "", "", str(path)))
            file.assert_called_once_with(str(path), filename="phone-vpn.txt")
            send.assert_awaited_once()

    def test_amnezia_series(self):
        import base64
        import struct
        packed = bytes(range(256)) * 11
        uri = "vpn://" + base64.urlsafe_b64encode(packed).decode().rstrip("=")
        parts = bot.amnezia_qr_parts(uri)
        self.assertEqual(len(parts), 4)
        blocks = []
        for i, part in enumerate(parts):
            raw = base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))
            self.assertEqual(struct.unpack(">hBBI", raw[:8]), (1984, len(parts), i, len(raw) - 8))
            blocks.append(raw[8:])
        self.assertEqual(b"".join(blocks), packed)


if __name__ == "__main__":
    unittest.main()
