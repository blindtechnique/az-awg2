import importlib.util
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

src = Path(__file__).resolve().parents[1] / "overlay/bin/awg-export.py"
spec = importlib.util.spec_from_file_location("export", src)
e = importlib.util.module_from_spec(spec)
spec.loader.exec_module(e)


class Exports(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.services = self.root / "services.env"
        self.clients = self.root / "clients"
        self.native = self.root / "client/wireguard/vpn"
        self.native.mkdir(parents=True)
        (self.root / "setup").write_text("VPN_DNS=2\n")
        self.services.write_text("".join(f"AZ{s}_DNS=10.29.8.1\nVPN{s}_DNS=10.29.8.1\n"
                                         for s in ("", "3", "31")))
        self.conf = ("[Interface]\nPrivateKey = sample\nAddress = 10.28.10.2/32\n"
                     "DNS = 10.29.8.1, 10.29.8.1\nI1 = <b 0x" + "abcdef01" * 300 +
                     ">\n[Peer]\nPublicKey = server\nEndpoint = example.org:80\n"
                     "AllowedIPs = 0.0.0.0/0, ::/0\n")
        for svc in ("vpn", "vpn3", "vpn31", "antizapret3"):
            f = self.clients / svc / "phone-am.conf"
            f.parent.mkdir(parents=True)
            f.write_text(self.conf)

    def sync(self):
        e.sync_dns(self.services, self.clients, self.root, self.root / "wg")

    def test_dns(self):
        (self.native / "vanilla.conf").write_text("DNS = 9.9.9.9, 1.0.0.1\n")
        custom = self.clients / "vpn/custom-am.conf"
        custom.write_text(self.conf.replace("10.29.8.1", "8.8.8.8"))
        self.sync()
        self.sync()
        for svc in ("vpn", "vpn3", "vpn31"):
            folder = self.clients / svc
            raw = (folder / "phone-am.conf").read_text()
            self.assertEqual(raw, self.conf.replace("10.29.8.1, 10.29.8.1", "9.9.9.9, 1.0.0.1"))
            e.verify_uri((folder / "phone.vpn").read_text().strip(), raw, svc)
        self.assertIn("VPN31_DNS=9.9.9.9,1.0.0.1", self.services.read_text())
        self.assertIn("8.8.8.8", custom.read_text())
        self.assertEqual((self.clients / "antizapret3/phone-am.conf").read_text(), self.conf)
        (self.root / "setup").write_text("VPN_DNS=1\n")
        self.sync()
        self.assertEqual((self.clients / "vpn3/phone-am.conf").read_text(), self.conf)

    def test_template_and_update(self):
        templates = self.root / "wg/templates"
        templates.mkdir(parents=True)
        (templates / "vpn-client-am.conf").write_text("DNS = 1.1.1.1, 1.0.0.1\n")
        (self.native / "old.conf").write_text("DNS = 8.8.8.8\n")
        candidate = self.root / "services.new"
        candidate.write_bytes(self.services.read_bytes())
        self.services.unlink()
        def install():
            e.sync_dns(self.services, self.clients, self.root, self.root / "wg", candidate)
        install()
        self.assertIn("VPN3_DNS=1.1.1.1,1.0.0.1", self.services.read_text())
        (self.root / "setup").unlink()
        install()
        self.assertIn("VPN3_DNS=1.1.1.1,1.0.0.1", self.services.read_text())
        self.services.write_text(self.services.read_text().replace("VPN3_DNS=1.1.1.1,1.0.0.1", "VPN3_DNS=9.9.9.9"))
        (self.root / "setup").write_text("VPN_DNS=1\n")
        install()
        self.assertIn("VPN3_DNS=9.9.9.9", self.services.read_text())
        self.assertIn("VPN_DNS=10.29.8.1", self.services.read_text())

    def test_rollback_and_conflict(self):
        (self.native / "test.conf").write_text("DNS = 1.1.1.1\n")
        old = self.services.read_bytes()
        (self.clients / "vpn31/phone-am.conf").write_text(self.conf + "DNS = 1.1.1.1\n")
        with self.assertRaises(ValueError):
            self.sync()
        self.assertEqual(self.services.read_bytes(), old)
        self.assertEqual((self.clients / "vpn/phone-am.conf").read_text(), self.conf)
        self.assertFalse((self.clients / "vpn/phone.vpn").exists())
        for i in (1, 2):
            (self.native / f"{i}.conf").write_text(f"DNS = 1.1.1.{i}\n")
        with self.assertRaisesRegex(ValueError, "разные DNS"):
            self.sync()

    def test_qr_roundtrip(self):
        raw = self.conf.replace("0.0.0.0/0, ::/0", ", ".join(f"10.0.{i}.0/24" for i in range(40)))
        compact = "".join(e.compact_segments(raw))
        self.assertIn("DNS = 10.29.8.1, 10.29.8.1\n", compact)
        self.assertIn("AllowedIPs = 0.0.0.0/0, ::/0\n", "".join(e.compact_segments(self.conf)))
        self.assertGreater(len(raw), 2953)
        self.assertEqual(e.parse_conf(raw)["interface"]["PrivateKey"], e.parse_conf(compact)["interface"]["PrivateKey"])
        self.assertEqual(e.parse_conf(raw)["awg"]["I1"].lower(), e.parse_conf(compact)["awg"]["I1"].lower())
        if not importlib.util.find_spec("segno"):
            self.skipTest("segno unavailable")
        image = self.root / "qr.png"
        # TestA fits with original spacing. Only a larger profile needs compaction.
        expected = raw.replace("abcdef01" * 300, "ABCDEF01" * 300)
        padded = raw + "# " + "extra notes " * 200 + "\n"
        for payload, decoded in ((raw, expected), (padded, compact)):
            with self.subTest(compacted=payload == padded):
                self.assertTrue(e.write_qr(payload, str(image)))
                if shutil.which("zbarimg"):
                    scanned = subprocess.check_output(["zbarimg", "--quiet", "--raw", "-Sdisable", "-Sqrcode.enable", str(image)])
                    self.assertEqual(scanned.decode(), decoded + "\n")
        self.assertFalse(e.write_qr(raw * 4, str(image)))
        self.assertFalse(image.exists())


if __name__ == "__main__":
    unittest.main()
