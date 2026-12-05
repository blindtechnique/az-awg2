"""Local profile, migration, export and failure tests. No host interfaces."""
import importlib
import itertools
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1] / "overlay"
BIN = ROOT / "bin"
sys.path[:0] = [str(BIN), str(ROOT / "obfuscation")]
import awg3_obfuscate as gen

export = importlib.import_module("awg-export")
uapi = importlib.import_module("awg3-uapi")
selftest = importlib.import_module("awg-selftest")
CLIENT = """[Interface]
PrivateKey = private
Address = 10.0.0.2/32
MTU = 1380
{}
[Peer]
PublicKey = public
PresharedKey = shared
AllowedIPs = 0.0.0.0/0, ::/0
Endpoint = example.org:51820
"""


class Profiles(unittest.TestCase):
    def test_vpn_uri_dns_from_profile(self):
        for value, expected in [
            ("10.29.8.1", ("10.29.8.1", "10.29.8.1")),
            ("172.29.8.1, 172.29.8.1", ("172.29.8.1", "172.29.8.1")),
            ("10.29.8.1, 10.28.8.1", ("10.29.8.1", "10.28.8.1")),
        ]:
            with self.subTest(dns=value):
                text = CLIENT.format("DNS = " + value)
                uri = export.build_vpn_uri(export.parse_conf(text), "dns")
                profile = export.decode_vpn_uri(uri)
                self.assertEqual((profile["dns1"], profile["dns2"]), expected)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.d = Path(tmp.name)
        self.env = dict(os.environ, AWG_DIR=tmp.name, AWG_LOCK=str(self.d / "lock"),
                        PATH=tmp.name + ":" + os.environ["PATH"])
        for key in ("AWG3_AZ_CONF", "AWG3_VPN_CONF", "AWG_SERVICES_ENV"):
            self.env.pop(key, None)
        for name in ("ip", "systemctl"):
            self.stub(name, "exit 1")
        (self.d / "services.env").write_text("LAYER2=1\nLAYER3=1\nAZ3_IFACE=az-test\nVPN3_IFACE=vpn-test\n")
        for iface in ("az-test", "vpn-test"):
            (self.d / (iface + ".conf")).write_text("[Interface]\nPrivateKey = server\n[Peer]\nPublicKey = existing\n")

    def stub(self, name, body):
        p = self.d / name
        p.write_text("#!/bin/sh\n" + body + "\n")
        p.chmod(0o700)

    def shell(self, script, *args, ok=True):
        r = subprocess.run(["bash", script, *args], env=self.env, text=True,
                           capture_output=True, timeout=25, cwd=self.d)
        self.assertEqual(r.returncode == 0, ok, r.stderr)
        return r.stdout

    def obf(self, *args, **kwargs):
        return self.shell(BIN / "awg-obfuscation.sh", "--v3", *args, **kwargs)

    def test_formats(self):
        for rt, dc in itertools.product((None, "on", "off"), repeat=2):
            with self.subTest(rt=rt, dc=dc):
                p = gen.generate(random_trailers=rt, disable_cookies=dc)
                native = gen.to_interface_block(p)
                if rt == "on":
                    self.assertEqual(len({int(p[f"H{i}"]) for i in range(1, 5)}), 4)
                text = CLIENT.format(native)
                uri = export.build_vpn_uri(export.parse_conf(text), "sample")
                a = export.decode_vpn_uri(uri)["containers"][0]["awg"]
                lc = json.loads(a["last_config"])
                self.assertEqual(a["protocol_version"], "2")
                self.assertEqual(lc["config"], text)
                for k, v in (("RandomTrailers", rt), ("DisableCookies", dc)):
                    self.assertEqual(lc.get(k), v)
                    self.assertEqual(a.get(k), v)
                    self.assertNotIn(k, gen.to_interface_block(p, v3=False))
                    self.assertEqual(k in gen.to_env(p), v is not None)
                    self.assertEqual(k in native, v is not None)
                    pairs = dict(x.split("=", 1) for x in gen.to_uapi(p).splitlines())
                    self.assertEqual(pairs.get(gen.UAPI_NAMES[k]), {None: None, "on": "1", "off": "0"}[v])
        with self.assertRaises(ValueError):
            gen.generate(random_trailers="yes")

    def test_layer_and_migration(self):
        self.obf("--preset", "router", "--apply")
        state = self.d / "obfuscation3.env"
        old = state.read_bytes()
        self.obf("--awg31", "--apply", ok=False)
        self.obf("--awg31", "--reapply", ok=False)
        self.obf("--disable-cookies", "yes", ok=False)
        self.shell(BIN / "awg-obfuscation.sh", "--awg31", "--apply", ok=False)
        self.assertEqual(state.read_bytes(), old)
        self.obf("--regenerate", "--awg31", "--disable-cookies", "off")
        self.obf("--regenerate")
        current = state.read_bytes()
        self.obf("--reapply")
        self.assertEqual(state.read_bytes(), current)
        wire = self.d / "az-test.v3"
        self.assertEqual(wire.read_bytes(), (self.d / "vpn-test.v3").read_bytes())
        self.assertEqual(wire.read_text(), "random_trailers=1\ndisable_cookies=0\n")
        self.assertIn("PublicKey = existing", (self.d / "az-test.conf").read_text())
        self.assertNotIn("RandomTrailers", (self.d / "az-test.conf").read_text())
        shutil.copy(BIN / "awg_state.py", self.d)
        script = (BIN / "client-awg.sh").read_text().replace(
            'AWG_DIR="/etc/amnezia/amneziawg"', 'AWG_DIR="$PWD"').replace(
            'CLIENT_DIR="/opt/antizapret-awg/clients"', 'CLIENT_DIR="$PWD/clients"')
        (self.d / "client").write_text(script)
        shutil.copy(BIN / "awg-export.py", self.d)
        clients = {}
        for svc in ("antizapret", "vpn", "antizapret3", "vpn3"):
            folder = self.d / "clients" / svc
            folder.mkdir(parents=True)
            clients[svc] = folder / f"{svc}-ann-am.conf"
            clients[svc].write_text(CLIENT.format(""))
        self.shell("client", "regen-all", "awg3")
        for svc in ("antizapret3", "vpn3"):
            conf = clients[svc]
            self.assertEqual(conf.read_text().count("RandomTrailers = on"), 1)
            self.assertIn("DisableCookies = off", conf.read_text())
            self.assertIn("PrivateKey = private", conf.read_text())
            self.assertEqual(selftest.check(str(conf)), [])
            self.assertTrue((conf.parent / f"{svc}-ann.vpn").is_file())
            if importlib.util.find_spec("segno"):
                for suffix in (".conf.png", ".vpn.png"):
                    self.assertTrue((conf.parent / (svc + "-ann" + suffix)).read_bytes().startswith(b"\x89PNG"))
        self.obf("--regenerate", "--random-trailers", "omit", "--disable-cookies", "omit")
        self.shell("client", "regen-all", "awg3")
        self.assertFalse(wire.exists())
        self.assertFalse((self.d / "vpn-test.v3").exists())
        for svc, conf in clients.items():
            self.assertNotIn("RandomTrailers", conf.read_text())
            self.assertNotIn("DisableCookies", conf.read_text())
            if not svc.endswith("3"):
                self.assertEqual(conf.read_text(), CLIENT.format(""))

    def test_failed_migration_restores_files(self):
        self.obf("--apply")
        # Never query a real host socket, even if the test runs as root.
        self.stub("python3", 'case "$1" in *awg3-uapi.py) exit 0 ;; esac\nexec ' + sys.executable + ' "$@"')
        before = {p: p.read_bytes() for p in self.d.glob("*.*")}
        self.stub("systemctl", 'echo "$*" >> calls\n[ "$1 $2" != "start awg3@vpn-test" ]')
        self.obf("--regenerate", "--awg31", ok=False)
        self.assertEqual(before, {p: p.read_bytes() for p in self.d.glob("*.*")})
        self.assertIn("restart awg3@az-test awg3@vpn-test", (self.d / "calls").read_text())

    def test_failed_engine_restart(self):
        source = (ROOT.parent / "patches/antizapret-awg-integration.sh").read_text()
        body = source.split("finish_engine() {", 1)[1].split("\n}", 1)[0]
        (self.d / "rollback").write_text("finish_engine() {" + body.replace(
            "/usr/local/bin/amneziawg-go", "engine") + "\n}\nerr() { :; }\n"
            "AWG_GO_STAGE=stage\nfinish_engine 1 az-test vpn-test\n")
        (self.d / "stage").mkdir()
        (self.d / "stage/previous").write_text("old")
        (self.d / "engine").write_text("new")
        self.stub("systemctl", 'echo "$*" >> calls\n[ "$(cat engine)" = old ]')
        self.shell("rollback", ok=False)
        self.assertEqual((self.d / "engine").read_text(), "old")
        self.assertEqual((self.d / "calls").read_text().splitlines(),
                         ["restart awg3@az-test", "restart awg3@vpn-test"])

    def test_uapi_fail_closed(self):
        path = self.d / "profile"
        path.write_text("random_trailers=1\nheader_protection_key=12345678abcd\n")
        with patch.object(uapi, "talk", return_value=path.read_text() + "errno=0\n\n"):
            uapi.cmd_verify("test", path)
        for reply in ("errno=0\n", "errno=5\n\n", "", "random_trailers=0\n\n"):
            with patch.object(uapi, "talk", return_value=reply), self.assertRaises(SystemExit):
                uapi.cmd_set("test", ["random_trailers=1"])
        for body in (path.read_text().replace("abcd", "ffff"),
                     path.read_text().replace("=1\n", "=0\n"),
                     path.read_text() + "disable_cookies=1\n"):
            with patch.object(uapi, "talk", return_value=body + "errno=0\n\n"):
                with self.assertRaises(SystemExit) as exc:
                    uapi.cmd_verify("test", path)
                self.assertNotIn("12345678", str(exc.exception))


if __name__ == "__main__":
    unittest.main()
