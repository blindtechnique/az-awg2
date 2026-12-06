from peer_stub import PEER
import os
import importlib.util
import json
import runpy
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1] / "overlay"
sys.path.insert(0, str(ROOT / "bin"))
import parallel31 as p


class Independent(unittest.TestCase):
    def test_follow_inherited_dns_only_while_managed(self):
        from ipaddress import ip_network
        old = dict(VPN3_DNS="1.1.1.1,1.0.0.1", VPN3_DNS_AUTO="1.1.1.1,1.0.0.1")
        def settings():
            return p.settings("VPN31", "vpn-awg31", 54321, ip_network("10.28.12.0/24"), old)
        self.assertEqual(settings()["VPN31_DNS_AUTO"], old["VPN3_DNS"])
        old["VPN3_DNS"] = "9.9.9.9"
        self.assertNotIn("VPN31_DNS_AUTO", settings())

    def test_offline_vless_subnets_remain_reserved(self):
        reservation = self.d / "reserved.json"
        reservation.write_text(json.dumps(["10.29.12.0/24", "10.28.11.0/24"]))
        old = dict(AZ3_SUBNET="10.29.10", VPN3_SUBNET="10.28.10")
        with patch.object(p, "VLESS_RESERVATION", reservation):
            picked = p.allocate(old, "38501,38502", p.TARGETS)
            self.assertEqual([str(row[-1]) for row in picked], ["10.29.13.0/24", "10.28.12.0/24"])

    def test_crypto_failure_precedes_partial_deployment(self):
        dest = Path("/opt/antizapret-awg")
        with patch.object(p.client_testa, "ensure_crypto", side_effect=RuntimeError("missing crypto")), \
                patch.object(p, "replace") as write:
            for action, args in ((p.deploy, (None, dest, self.d)),
                                 (p.refresh_client_tools, (dest, None))):
                with self.assertRaisesRegex(RuntimeError, "missing crypto"):
                    action(*args)
            write.assert_not_called()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.d = Path(tmp.name)
        setup = patch.object(p.client_endpoints, "SETUP", self.d / "antizapret/setup")
        setup.start()
        self.addCleanup(setup.stop)
        self.dest = self.d / "opt"
        self.dest.mkdir()
        self.services = self.d / "services.env"
        self.services.write_text("MODE=parallel\nWAN=eth0\nENDPOINT=example.org\nLAYER2=1\nLAYER3=1\n"
                                 "SUBNET3=10.29.10\nPORT3=32123\nAZ3_PORT=32123\n"
                                 "AZ3_SUBNET=10.29.10\nVPN3_SUBNET=10.28.10\n"
                                 "AZ3_DNS=10.29.8.1\nVPN3_DNS=10.29.8.1\n")
        for name in ("obfuscation.env", "obfuscation3.env", "awg2.conf", "awg3.conf", "awg3.v3"):
            (self.d / name).write_text("unchanged\n")
        for svc in ("antizapret", "vpn", "antizapret3", "vpn3"):
            folder = self.dest / "clients" / svc
            folder.mkdir(parents=True)
            (folder / (svc + "-new-am.conf")).write_text("legacy client must stay unchanged")
        self.active = set()
        self.bot_active = False
        self.fail_bot = False
        self.bot_restarts = 0
        self.units = self.d / "units"
        self.units.mkdir()
        self.bindir = self.d / "bin"
        self.bindir.mkdir()
        local_bin = patch.object(p, "BIN", self.bindir)
        local_bin.start()
        self.addCleanup(local_bin.stop)
        go = self.d / "amneziawg-go"
        go.write_text("#!/bin/sh\necho v3.1.20261116\n")
        go.chmod(0o700)
        (self.d / "knot").write_text("view:addr('10.29.8.0/24')\nview:addr('10.28.8.0/24')\n")
        ctl = self.d / "systemctl"
        ctl.write_text("#!/bin/sh\nexit 1\n")
        self.dns_calls = []
        self.fail_dns = False
        ctl.chmod(0o700)
        env = patch.dict(os.environ, PATH=str(self.d) + ":" + os.environ["PATH"])
        env.start()
        self.addCleanup(env.stop)
        self.engine = patch.object(p, "stage_engine")
        self.engine.start()
        self.addCleanup(self.engine.stop)
        self.fail = False
        stub = patch.object(p, "run", self.run_command)
        stub.start()
        self.addCleanup(stub.stop)
        self.args = SimpleNamespace(plan=False, ports31=None, preset31="medium", defaults=True,
                                    template31=None, fp31=None, cookies31=None, host31=None)

    def run_command(self, *a, **kw):
        rc, out = 0, ""
        if a[0] == "ip":
            out = '[{"dst":"10.29.11.0/24"}]' if "route" in a else "[]"
            if "addr" in a:
                net = "10.28.11" if a[-1].startswith("vpn-awg") else "10.29.12"
                out = '[{"addr_info":[{"local":"' + net + '.1","prefixlen":24}]}]'
        elif a[0] == "ss":
            out = "UNCONN 0 0 *:32124 *:*\n"
        elif a[0] == "awg":
            out = "sample\n"
            if a[1] == "show":
                out = p.read_state(self.d / (a[2] + ".env"))["PORT"]
        elif a[0] == "systemctl":
            if a[1] == "daemon-reload":
                return subprocess.CompletedProcess(a, 0, "")
            if a[-1] == "awg-bot":
                if a[1] == "restart":
                    self.bot_restarts += 1
                    if self.fail_bot:
                        self.fail_bot = False
                        raise subprocess.CalledProcessError(1, a)
                return subprocess.CompletedProcess(a, int(not self.bot_active), "")
            if a[-1] in ("kresd@1", "kresd@2"):
                if a[1] == "restart":
                    self.dns_calls.append(a[-1])
                    if self.fail_dns and a[-1] == "kresd@2":
                        self.fail_dns = False
                        raise subprocess.CalledProcessError(1, a)
                return subprocess.CompletedProcess(a, 0, "")
            unit = a[-1]
            if a[1] in ("enable", "disable", "reset-failed"):
                self.assertIn(unit, ["awg3@" + t[1] for t in p.TARGETS + p.PRIMARY])
                if a[1] == "enable":
                    self.active.add(unit)
                else:
                    self.active.discard(unit)
            else:
                self.assertIn(a[1], ("is-active", "is-enabled"))
                rc = int(unit not in self.active)
        else:
            self.assertEqual(a[2], "verify")
            if self.fail and len(self.active) == len(p.TARGETS):
                raise subprocess.CalledProcessError(1, a)
        if rc and kw.get("check", True):
            raise subprocess.CalledProcessError(rc, a)
        return subprocess.CompletedProcess(a, rc, out)

    def install(self):
        p.install(self.args, self.d, self.dest, self.d / "knot", self.units, self.bindir)

    def snapshot(self):
        return {f: f.read_bytes() for f in self.d.rglob("*") if f.is_file()}

    def legacy(self, inline=False):
        self.services.write_text("MODE=parallel\nAZ_IFACE=antizapret-awg\nAZ_PORT=41111\n"
                                 "AZ_SUBNET=10.29.10\nAZ_DNS=10.29.8.1\nAZ_SPLIT=1\n"
                                 "VPN_IFACE=vpn-awg\nVPN_PORT=41112\nVPN_SUBNET=10.28.10\n"
                                 "VPN_DNS=10.29.8.1\nVPN_SPLIT=0\nMTU=1320\n")
        (self.d / "obfuscation3.env").unlink()
        for svc, iface in (("antizapret", "antizapret-awg"), ("vpn", "vpn-awg")):
            (self.d / (iface + ".conf")).write_text("PrivateKey = old\n[Peer]\nPublicKey = existing\n")
            folder = self.dest / "clients" / (svc + "3")
            (folder / (svc + "3-new-am.conf")).unlink()
            folder.rmdir()
        self.state = self.dest / "install-state.env"
        self.state.write_text("AWG_PRESET='low'\nAWG_BOT_ADMINS='99'\nAWG_BOT_INSTALL='1'\n")
        self.envfile = self.dest / "bot.env"
        self.unit = self.units / "awg-bot.service"
        self.bot = self.dest / "bot/awg_bot.py"
        self.bot.parent.mkdir()
        self.bot.write_text("old bot")
        self.bot_active = True
        if inline:
            self.unit.write_text("[Service]\nEnvironment=AWG_BOT_TOKEN=123:fake\n"
                                 "Environment=AWG_BOT_ADMINS=11,22\nRestart=always\n")
        else:
            self.envfile.write_text("AWG_BOT_TOKEN=123:fake\nAWG_BOT_ADMINS=11,22\nCUSTOM=kept\n")
            self.unit.write_text("[Service]\nEnvironmentFile=" + str(self.envfile) + "\n")

    def test_upgrade_from_awg2(self):
        self.legacy()
        original = self.services.read_bytes()
        old = self.snapshot()
        self.args.defaults = False
        self.args.preset31 = None
        answers = ["", "", "high", "web", "firefox", "off", "example.org", "new.example.org", "", "3", "", "да", "bad", "22,33"]
        with patch.object(sys.stdin, "isatty", return_value=True), patch("builtins.input", side_effect=answers):
            self.install()
        for f, data in old.items():
            if f not in (self.services, self.state, self.envfile, self.bot, self.d / "knot"):
                self.assertEqual(f.read_bytes(), data, str(f))
        self.assertTrue(self.services.read_bytes().startswith(original))
        self.assertEqual(p.read_state(self.services)["LAYER3"], "1")
        self.assertNotIn("LAYER31", p.read_state(self.services))
        for key in ("AWG_ENDPOINT2", "AWG_ENDPOINT3"):
            self.assertEqual(p.read_state(self.services)[key], "new.example.org")
        self.assertEqual(self.active, {"awg3@antizapret-awg3", "awg3@vpn-awg3"})
        self.assertEqual(self.bot_restarts, 1)
        self.assertEqual(p.read_state(self.envfile)["AWG_BOT_ADMINS"], "11,22,33")
        self.assertEqual(p.read_state(self.envfile)["AWG_BOT_TOKEN"], "123:fake")
        self.assertEqual(p.read_state(self.envfile)["CUSTOM"], "kept")
        self.assertEqual(p.read_state(self.state)["AWG_PRESET"], "low")
        self.assertEqual(p.read_state(self.state)["AWG_VER"], "both")
        meta = p.read_state(self.d / "obfuscation3.meta")
        self.assertEqual([meta[k] for k in ("META_PRESET", "META_TEMPLATE", "META_FP", "META_HOST")],
                         ["high", "web", "firefox", "example.org"])
        for _, iface, _, _ in p.PRIMARY:
            wire = (self.d / (iface + ".v3")).read_text()
            self.assertIn("random_trailers=1", wire)
            self.assertIn("disable_cookies=0", wire)
        after = self.snapshot()
        self.args.defaults = True
        self.install()
        self.assertEqual(after, self.snapshot())

    def test_engine_swap_rollback(self):
        from contextlib import ExitStack
        self.engine.stop()
        target = self.bindir / "amneziawg-go"
        target.write_bytes(b"old")
        def build(args, **kw):
            self.assertIn("--prepare-go31", args)
            Path(kw["env"]["AWG_STAGE_ENGINE"]).write_bytes(b"new")
        with patch.object(subprocess, "run", side_effect=build):
            with ExitStack() as rollback:
                p.stage_engine(rollback, self.bindir)
                self.assertEqual(target.read_bytes(), b"new")
            self.assertEqual(target.read_bytes(), b"old")

    def test_inline_bot_and_missing_engine(self):
        self.legacy(inline=True)
        self.bot_active = False
        (self.d / "amneziawg-go").unlink()
        self.engine.stop()
        real = subprocess.run
        prepared = []
        def invoke(args, **kw):
            if "--prepare-go31" in args:
                prepared.append(args)
                return subprocess.CompletedProcess(args, 0)
            return real(args, **kw)
        with patch.object(shutil, "which", side_effect=lambda name: None if name == "amneziawg-go" else "/usr/bin/git"), \
                patch.object(subprocess, "run", side_effect=invoke):
            self.install()
        self.assertEqual(len(prepared), 1)
        self.assertIn("Restart=always", self.unit.read_text())
        self.assertNotIn("123:fake", self.unit.read_text())
        self.assertEqual(p.read_state(self.envfile)["AWG_BOT_TOKEN"], "123:fake")
        self.assertEqual(p.read_state(self.envfile)["AWG_BOT_ADMINS"], "11,22")
        self.assertEqual(self.envfile.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.bot_restarts, 0)

    def test_legacy_bot_failure_rolls_back(self):
        self.legacy(inline=True)
        old = self.snapshot()
        self.fail_bot = True
        with self.assertRaises(subprocess.CalledProcessError):
            self.install()
        self.assertEqual(self.snapshot(), old)
        self.assertEqual(self.bot_restarts, 2)
        self.assertFalse(self.active)

    def test_installer_from_old_vps(self):
        # Run the real shell entry point with a terminal. Redirect absolute paths
        # into the fixture and stub external services, including the UAPI socket.
        import re
        import pty
        self.legacy(inline=True)
        repo = self.d / "repo"
        shutil.copytree(ROOT, repo / "overlay", ignore=shutil.ignore_patterns("__pycache__"))
        (repo / "patches").mkdir()
        (repo / "patches/antizapret-awg-integration.sh").write_text('[[ "$1" == --prepare-go31 && -n "$AWG_STAGE_ENGINE" ]] || exit 93\n')
        (repo / "bot").mkdir()
        shutil.copy(ROOT.parent / "bot/awg_bot.py", repo / "bot")
        (self.d / "up.sh").touch()
        shutil.copyfile(ROOT.parent / "update.sh", repo / "update.sh")
        installer = repo / "install.sh"
        installer.write_text((ROOT.parent / "install.sh").read_text()
                             .replace("/root/antizapret/", str(self.d) + "/")
                             .replace("/etc/amnezia/amneziawg", str(self.d))
                             .replace("/etc/systemd/system", str(self.units))
                             .replace("/opt/antizapret-awg", str(self.dest))
                             .replace('$(id -u)', '0'))
        helper = repo / "overlay/bin/parallel31.py"
        data = helper.read_text().replace("if os.geteuid():", "if False:")
        for key, path in {"ETC": self.d, "DEST": self.dest, "UNITS": self.units,
                          "LOCK": self.d / "lock", "KNOT": self.d / "knot", "BIN": self.bindir}.items():
            data = re.sub("^" + key + " = Path.*$", key + " = Path(" + repr(str(path)) + ")",
                          data, flags=re.M)
        helper.write_text(data)
        endpoints = helper.parent / "client_endpoints.py"
        endpoints.write_text(endpoints.read_text().replace("/root/antizapret/setup", str(self.d / "setup")))
        (helper.parent / "awg3-uapi.py").write_text("import sys\nassert sys.argv[1] == 'verify'\n")
        for name, body in {
            "systemctl": r'''echo "$*" >> calls
case "$1 $2 $3" in
  "is-active --quiet kresd@"*|"is-active --quiet awg-bot") exit 0 ;;
  "is-active --quiet awg3@"*) test -f "$3" ;;
  "is-enabled "*) exit 1 ;;
  "enable --now awg3@"*) touch "$3" ;;
  "daemon-reload  "|"restart "*) exit 0 ;;
  *) exit 94 ;;
esac''',
            "ip": r'''case "$*" in
  *"addr show dev "*) . "./$6.env"; printf '[{"addr_info":[{"local":"%s.1","prefixlen":24}]}]\n' "${SUBNET%.0/24}" ;;
  *) echo '[]' ;;
esac''',
            "ss": "exit 0",
            "awg": PEER + '''if [ "$1" = show ]; then . "./$2.env"; echo "$PORT"; else echo sample; fi''',
        }.items():
            stub = self.d / name
            stub.write_text("#!/bin/sh\n" + body + "\n")
            stub.chmod(0o700)
        command = ["bash", str(installer)]
        before = self.snapshot()
        plan = subprocess.run(command + ["--add31", "--plan"], cwd=self.d, text=True,
                              capture_output=True, timeout=20)
        self.assertEqual(plan.returncode, 0, plan.stderr)
        self.assertFalse((self.d / "obfuscation3.env").exists())
        self.assertEqual(self.services.read_bytes(), before[self.services])
        master, slave = pty.openpty()
        try:
            # Separate session prevents reads from the developer's controlling terminal.
            with subprocess.Popen(command + ["--update"], cwd=self.d, stdin=slave,
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                  start_new_session=True, text=True) as proc:
                try:
                    os.write(master, b"y\n52131\n52132\nmedium\nauto\nchrome\non\n\n1\n\n2\nnew.example.org\n\ny\n33\n")
                    output, _ = proc.communicate(timeout=25)
                finally:
                    if proc.poll() is None:
                        proc.kill()
        finally:
            os.close(master)
            os.close(slave)
        self.assertEqual(proc.returncode, 0, output)
        updater = self.bindir / "az-awg2-update"
        self.assertEqual(updater.read_bytes(), (repo / "update.sh").read_bytes())
        self.assertTrue(os.access(updater, os.X_OK))
        self.assertNotIn("123:fake", output)
        self.assertIn("Адрес подключения", output)
        self.assertEqual(p.read_state(self.services)["AZ3_PORT"], "52131")
        self.assertEqual(p.read_state(self.services)["VPN3_PORT"], "52132")
        self.assertEqual(p.read_state(self.services)["AWG_ENDPOINT3"], "new.example.org")
        self.assertFalse(p.read_state(self.services).get("AWG_ENDPOINT2"))
        installed_bot = self.dest / "bot/awg_bot.py"
        installed_bot.write_text("# previous version")
        original_env = self.envfile.read_bytes()
        for flags in (["--plan"], []):
            before_change = self.services.read_bytes()
            result = subprocess.run(command + ["--endpoints", "--endpoint2", "other.example.org",
                                               "--defaults", *flags], cwd=self.d, text=True, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            if flags:
                self.assertEqual(self.services.read_bytes(), before_change)
                self.assertEqual(installed_bot.read_text(), "# previous version")
        self.assertEqual(installed_bot.read_bytes(), (repo / "bot/awg_bot.py").read_bytes())
        self.assertEqual(self.envfile.read_bytes(), original_env)
        self.assertEqual(p.read_state(self.services)["AWG_ENDPOINT2"], "other.example.org")
        self.assertEqual(p.read_state(self.services)["AWG_ENDPOINT3"], "new.example.org")
        self.assertIn("Оставить всех", output)
        self.assertIn("Добавить ещё", output)
        self.assertEqual(p.read_state(self.envfile)["AWG_BOT_ADMINS"], "11,22,33")
        self.assertNotIn("awg-quick@", (self.d / "calls").read_text())
        self.assertIn("enable --now awg3@antizapret-awg3", (self.d / "calls").read_text())
        self.assertIn("random_trailers=1", (self.d / "vpn-awg3.v3").read_text())
        for f in (self.d / "obfuscation.env", self.d / "vpn-awg.conf",
                  self.dest / "clients/antizapret/antizapret-new-am.conf"):
            self.assertEqual(f.read_bytes(), before[f])

    def test_endpoint_input(self):
        validate = p.client_endpoints.validate
        self.assertEqual(validate("auto"), "")
        self.assertEqual(validate("new.example.org"), "new.example.org")
        self.assertEqual(validate("192.0.2.1"), "192.0.2.1")
        for bad in ("", "https://host", "host:123", "a/b", "a..b", "-bad", "1.2.3.999",
                    "vpn name", "$(id)", "host\nX=y", "x';id"):
            with self.assertRaises(ValueError, msg=bad):
                validate(bad)

    def test_issue_and_readdress(self):
        self.legacy()
        self.args.endpoint2 = "old.example.org"
        self.args.endpoint31 = "three.example.org"
        self.install()
        setup = self.d / "setup"
        setup.write_text("WIREGUARD_HOST=base.example.org\n")
        client = self.dest / "client"
        (client.parent / "awg_state.py").write_bytes((ROOT / "bin/awg_state.py").read_bytes())
        client.write_text((ROOT / "bin/client-awg.sh").read_text()
                          .replace("/root/antizapret/setup", str(setup))
                          .replace("/etc/amnezia/amneziawg", str(self.d)).replace(str(p.DEST), str(self.dest)))
        (self.d / "obfuscation.env").write_text("AWG_Jc=4\n")
        stub = self.d / "awg"
        stub.write_text("#!/bin/sh\n" + PEER + "echo sample\n")
        stub.chmod(0o700)
        env = dict(os.environ, AWG_LOCK=str(self.d / "lock"), PATH=str(self.d) + ":" + os.environ["PATH"])
        def issue(service, name, host, *options):
            result = subprocess.run(["bash", client, "add", name, service, *options], cwd=self.d, env=env,
                                    capture_output=True, text=True, timeout=20)
            self.assertEqual(result.returncode, 0, result.stderr)
            conf = self.dest / "clients" / service / (service + "-" + name + "-am.conf")
            self.assertIn("Endpoint = " + host + ":", conf.read_text())
            self.assertIn("\nDNS = 10.29.8.1, 10.29.8.1\n", conf.read_text())
            uri = conf.with_name(service + "-" + name + ".vpn").read_text().strip()
            payload = runpy.run_path(str(ROOT / "bin/awg-export.py"))["decode_vpn_uri"](uri)
            self.assertEqual((payload["dns1"], payload["dns2"]), ("10.29.8.1", "10.29.8.1"))
            saved = json.loads(payload["containers"][0]["awg"]["last_config"])
            self.assertEqual(saved["config"], conf.read_text())
            if service.startswith("antizapret"):
                self.assertEqual(saved["allowed_ips"].count("10.29.8.1/32"), 1)
            if "--client-preset" in options:
                preset = options[options.index("--client-preset") + 1]
                self.assertIn("# awg-client-preset = " + preset, conf.read_text().splitlines())
                self.assertEqual((saved["mtu"], saved["Jc"], saved["Jmin"], saved["Jmax"]),
                                 ("1280", "0", "16", "120"))
                if preset == "testa":
                    self.assertRegex(saved["I1"], r"^<b 0x[0-9a-f]{2400}>$")
                else:
                    self.assertEqual(saved["I1"], p.client_testa.PACKETS[preset])
                self.assertFalse(set(saved).intersection({"I2", "I3", "I4", "I5"}))
                if service.endswith("3"):
                    self.assertEqual(saved["RandomTrailers"], "on")
                    self.assertIn("HeaderProtectionKey", saved)
            return conf

        for svc in ("antizapret", "vpn"):
            (self.dest / "clients" / svc / (svc + "-new-am.conf")).unlink()
        old = issue("antizapret", "phone", "old.example.org")
        full = issue("vpn", "laptop", "old.example.org")
        three = issue("vpn3", "tablet", "three.example.org")
        issue("antizapret3", "phone", "three.example.org")
        before = {path: path.read_bytes() for path in (old, full, three, self.d / "vpn-awg.conf")}
        self.args.endpoint2 = "new.example.org"
        self.args.endpoint31 = None
        p.configure_endpoints(self.args, self.d, self.dest)
        for path, data in before.items():
            self.assertEqual(path.read_bytes(), data)
        issue("vpn", "next", "new.example.org")
        before[self.d / "vpn-awg.conf"] = (self.d / "vpn-awg.conf").read_bytes()
        self.args.defaults = False
        with patch.object(sys.stdin, "isatty", return_value=True), patch(
                "builtins.input", side_effect=["y", "", ""]):
            p.configure_endpoints(self.args, self.d, self.dest)
        self.assertEqual(three.read_bytes(), before[three])
        self.assertEqual((self.d / "vpn-awg.conf").read_bytes(), before[self.d / "vpn-awg.conf"])
        decode = runpy.run_path(str(ROOT / "bin/awg-export.py"))["decode_vpn_uri"]
        for path in (old, full):
            self.assertEqual(path.read_bytes(), before[path].replace(b"old.example.org", b"new.example.org"))
            base = path.name[:-len("-am.conf")]
            uri = path.with_name(base + ".vpn").read_text().strip()
            data = decode(uri)["containers"][0]["awg"]
            self.assertEqual(json.loads(data["last_config"])["config"], path.read_text())
            if importlib.util.find_spec("segno"):
                for ext in (".conf.png", ".vpn.png"):
                    self.assertTrue(path.with_name(base + ext).read_bytes().startswith(b"\x89PNG"))
        # Reissuing a saved 3.1 client in Telegram reads this same file and URI.
        self.args.endpoint31 = "moved.example.org"
        self.args.endpoint2 = None
        with patch.object(sys.stdin, "isatty", return_value=True), patch(
                "builtins.input", side_effect=["", "", "y"]):
            p.configure_endpoints(self.args, self.d, self.dest)
        self.assertEqual(three.read_bytes(), before[three].replace(b"three.example.org", b"moved.example.org"))
        uri = three.with_name("vpn3-tablet.vpn").read_text().strip()
        payload = decode(uri)
        self.assertEqual(payload["hostName"], "moved.example.org")
        self.assertEqual(json.loads(payload["containers"][0]["awg"]["last_config"])["config"], three.read_text())
        self.args.defaults = True
        self.args.endpoint31 = None
        self.args.endpoint2 = "auto"
        p.configure_endpoints(self.args, self.d, self.dest)
        issue("vpn", "base", "base.example.org")
        setup.write_text("WIREGUARD_HOST=changed.example.org\n")
        issue("vpn", "follow", "changed.example.org")
        issue("vpn3", "fixed", "moved.example.org")

        # Mimic changes are client-only. Check cancellation, new issuance, saved
        # exports, reset and preservation of the live server profile.
        server = self.d / "obfuscation3.env"
        original = server.read_bytes()
        regular = three.read_bytes()
        (self.d / "systemctl").write_text("#!/bin/sh\nexit 0\n")
        marked = {}
        for svc in ("antizapret", "vpn", "antizapret3", "vpn3"):
            host = "moved.example.org" if svc.endswith("3") else "changed.example.org"
            iface = p.read_state(self.services)[("AZ" if svc.startswith("anti") else "VPN")
                                                + ("3" if svc.endswith("3") else "") + "_IFACE"]
            config = self.d / (iface + ".conf")
            previous = config.read_bytes()
            for preset, name in (("testa", "mobile"), ("testb", "dnsphone"), ("testc", "randomphone")):
                file = issue(svc, name, host, "--client-preset", preset, "--ttl", "1h")
                marked[file] = file.read_bytes()
            self.assertTrue(config.read_bytes().startswith(previous + b"\n[Peer]"))
            self.assertNotIn(b"I1 =", config.read_bytes()[len(previous):])
        self.assertEqual(three.read_bytes(), regular)
        self.assertEqual(server.read_bytes(), original)
        self.assertEqual((self.d / "obfuscation.env").read_text(), "AWG_Jc=4\n")
        initials = [next(line for line in data.splitlines() if line.startswith(b"I1 ="))
                    for data in marked.values() if b"awg-client-preset = testa" in data]
        self.assertEqual(len(set(initials)), 4)
        self.assertEqual((self.dest / "expiry.tsv").read_text().count("mobile\t"), 4)
        bad = subprocess.run(["bash", client, "add", "bad", "vpn", "--client-preset", "typo"],
                             cwd=self.d, env=env, capture_output=True)
        self.assertNotEqual(bad.returncode, 0)
        def mimic(*answers):
            with patch.object(sys.stdin, "isatty", return_value=True), patch("builtins.input", side_effect=answers):
                p.configure_mimic(self.args, self.d, self.dest)
        snapshot = self.snapshot()
        mimic("mask.example.org", "y", "")
        self.assertEqual(self.snapshot(), snapshot)
        mimic("mask.example.org", "", "y")
        self.assertEqual(three.read_bytes(), snapshot[three])
        encoded = b"mask.example.org".hex()
        self.assertIn(encoded, issue("vpn3", "masked", "moved.example.org").read_text())
        mimic("mask.example.org", "y", "y")
        self.assertIn(encoded, three.read_text())
        self.assertIn("Endpoint = moved.example.org:", three.read_text())
        self.assertEqual(server.read_bytes(), original)
        self.assertEqual(old.read_bytes(), snapshot[old])
        mimic("profile", "y", "y")
        self.assertNotIn(encoded, three.read_text())
        self.assertNotIn(encoded, issue("vpn3", "reset", "moved.example.org").read_text())
        subprocess.run(["bash", client, "regen-all"], cwd=self.d, env=env, check=True, capture_output=True)
        for file, data in marked.items():
            self.assertEqual(file.read_bytes(), data)
        (self.d / "obfuscation.env").write_text("AWG_Jc=5\nAWG_S1=73\n")
        subprocess.run(["bash", client, "regen-all", "awg2"], cwd=self.d, env=env, check=True, capture_output=True)
        self.assertIn("Jc = 5", full.read_text())
        for file, data in marked.items():
            if not file.parent.name.endswith("3"):
                self.assertEqual(file.read_bytes(), data.replace(b"I1 =", b"S1 = 73\nI1 ="))

    def test_port_changes(self):
        self.legacy()
        self.args.ports31 = "42131,42132"
        self.install()
        old = p.read_state(self.services)
        live = {old[k+"_IFACE"]: old[k+"_PORT"] for k in ("AZ", "VPN", "AZ3", "VPN3")}
        original = live.copy()
        for key in ("AZ", "VPN"):
            (self.d / (old[key+"_IFACE"] + ".conf")).write_text(
                "[Interface]\nListenPort = " + old[key+"_PORT"] + "\n[Peer]\nPublicKey = keep\n")
        def fixture(service, port):
            f = self.dest / "clients" / service / (service + "-new-am.conf")
            f.parent.mkdir(exist_ok=True)
            f.write_text("[Interface]\nPrivateKey = test\nAddress = 10.0.0.2/32\n[Peer]\n"
                         f"PublicKey = test\nEndpoint = retained.example.org:{port}\nAllowedIPs = 0.0.0.0/0\n")
            return f
        two = fixture("antizapret", old["AZ_PORT"])
        three = fixture("vpn3", "42132")
        failure = False
        def runtime(*a, **kw):
            if a[:2] == ("awg", "show"):
                return subprocess.CompletedProcess(a, 0, live[a[2]])
            if a[:2] == ("awg", "set"):
                live[a[2]] = a[-1]
                if failure and a[-1] == "45132":
                    raise ValueError("bind failed")
                return subprocess.CompletedProcess(a, 0)
            return self.run_command(*a, **kw)
        def change(confirm):
            # Reject a reserved port, an occupied one and a duplicate.
            answers = ["51443", "32124", "45131", "", "", "45131", "45132", confirm]
            with patch.object(p, "run", runtime), patch.object(sys.stdin, "isatty", return_value=True), \
                    patch("builtins.input", side_effect=answers):
                p.configure_ports(self.args, self.d, self.dest)
        before = self.snapshot()
        change("")
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(live, original)
        failure = True
        with self.assertRaisesRegex(ValueError, "bind failed"):
            change("y")
        self.assertEqual(live, original)
        self.assertEqual(self.snapshot(), before)
        failure = False
        change("да")
        after = p.read_state(self.services)
        for key, path, number in (("AZ", two, "45131"), ("VPN3", three, "45132")):
            iface = old[key+"_IFACE"]
            self.assertEqual(after[key+"_PORT"], number)
            self.assertEqual(live[iface], number)
            self.assertIn("ListenPort = " + number, (self.d / (iface + ".conf")).read_text())
            self.assertEqual(path.read_bytes(), before[path].replace(old[key+"_PORT"].encode(), number.encode()))
            uri = path.with_name(path.name[:-len("-am.conf")] + ".vpn").read_text().strip()
            decoded = runpy.run_path(str(ROOT / "bin/awg-export.py"))["decode_vpn_uri"](uri)
            self.assertIn("retained.example.org:" + number, decoded["containers"][0]["awg"]["last_config"])
        self.assertEqual(p.read_state(self.d / "vpn-awg3.env")["PORT"], "45132")
        self.assertEqual(after["AZ3_PORT"], old["AZ3_PORT"])
        self.assertEqual(after["VPN_PORT"], old["VPN_PORT"])

    def test_mimic_wire_name(self):
        import re
        import ssl
        host = "mask.example.org"
        packet = p.gen.mk_tls_client_hello(1380, host)
        data = b"".join(bytes.fromhex(h) if h else bytes(int(n))
                        for h, n in re.findall(r"<b 0x([0-9a-f]+)>|<r (\d+)>", packet))
        self.assertEqual(int.from_bytes(data[3:5], "big"), len(data)-5)
        seen = []
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.set_servername_callback(lambda sock, name, context: seen.append(name))
        incoming = ssl.MemoryBIO()
        incoming.write(data)
        with self.assertRaises(ssl.SSLError):  # No certificate on this parser.
            ctx.wrap_bio(incoming, ssl.MemoryBIO(), server_side=True).do_handshake()
        self.assertEqual(seen, [host])
        self.assertIn(b"\x04mask\x07example\x03org\x00".hex(), p.gen.mk_dns_query(1380, host))
        self.assertIn(host.encode().hex(), p.gen.mk_sip(1380, host))

    def test_rewrite_failure_rolls_back(self):
        self.legacy()
        self.args.defaults = False
        self.args.endpoint2 = "target.example.org"
        first = self.dest / "clients/antizapret/antizapret-new-am.conf"
        first.write_text("[Interface]\nPrivateKey = test\nAddress = 10.0.0.2/32\n[Peer]\n"
                         "PublicKey = test\nEndpoint = old.example.org:12345\nAllowedIPs = 0.0.0.0/0\n")
        before = self.snapshot()
        with patch.object(sys.stdin, "isatty", return_value=True), patch("builtins.input", return_value="y"):
            with self.assertRaisesRegex(ValueError, "Endpoint"):
                p.configure_endpoints(self.args, self.d, self.dest)
        self.assertEqual(self.snapshot(), before)

    def test_admin_removal_needs_confirmation(self):
        with patch("builtins.input", side_effect=["n", "33", "", ""]):
            self.assertEqual(p.bot_upgrade.choose_admins("11,22"), "11,22")
        with patch("builtins.input", side_effect=["", ""]):
            self.assertEqual(p.bot_upgrade.choose_admins("11,22"), "11,22")

    def test_plan_conflicts_and_rollback(self):
        old = self.snapshot()
        self.args.plan = True
        self.install()
        self.args.plan = False
        for port in ("32123", "32124"):
            self.args.ports31 = ",".join([port] * len(p.TARGETS))
            with self.assertRaises(ValueError):
                self.install()
        self.args.ports31 = None
        self.fail = True
        with self.assertRaises(subprocess.CalledProcessError):
            self.install()
        self.assertFalse(self.active)
        self.assertEqual(old, self.snapshot())

    def test_dns_rollback(self):
        old = self.snapshot()
        self.fail_dns = True
        with self.assertRaises(subprocess.CalledProcessError):
            self.install()
        self.assertFalse(self.active)
        self.assertEqual(old, self.snapshot())

        self.assertEqual(self.dns_calls, ["kresd@1", "kresd@2", "kresd@2", "kresd@1"])

    def test_independent(self):
        self.args.endpoint31 = "separate.example.org"
        old = self.snapshot()
        self.install()
        dns = (self.d / "knot").read_text()
        self.assertIn(old.pop(self.d / "knot").decode().splitlines()[0], dns)
        self.assertIn("10.29.12.0/24", dns)
        self.assertIn("10.28.11.0/24", dns)
        current = self.snapshot()
        self.install()
        self.assertEqual(current, self.snapshot())
        self.assertTrue(self.services.read_bytes().startswith(old.pop(self.services)))
        self.assertIn("10.29.12", self.services.read_text())
        self.assertEqual(self.dns_calls, ["kresd@1", "kresd@2"])
        for name in ("ip", "awg"):
            stub = self.d / name
            stub.write_text("#!/bin/sh\n" + (PEER + "echo sample" if name == "awg" else "exit 1") + "\n")
            stub.chmod(0o700)
        env = dict(os.environ, AWG_DIR=str(self.d), AWG_LOCK=str(self.d / "lock"),
                   PATH=str(self.d) + ":" + os.environ["PATH"])
        def shell(script, *args):
            result = subprocess.run(["bash", script, *args], cwd=self.d, env=env,
                                    text=True, capture_output=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
        for action in ("--reapply", "--regenerate"):
            shell(ROOT / "bin/awg-obfuscation.sh", "--v31", action)
        client = self.dest / "client"
        (client.parent / "awg_state.py").write_bytes((ROOT / "bin/awg_state.py").read_bytes())
        client.write_text((ROOT / "bin/client-awg.sh").read_text().replace(
            "/etc/amnezia/amneziawg", str(self.d)).replace(str(p.DEST), str(self.dest)))
        (self.d / "server_host").write_text("example.org\n")
        for svc, iface, _, _ in p.TARGETS:
            self.assertIn("random_trailers=1", (self.d / (iface + ".v3")).read_text())
            for preset in p.client_testa.PRESETS:
                shell(client, "add", preset, svc, "--client-preset", preset)
        shell(ROOT / "bin/awg-obfuscation.sh", "--v31", "--regenerate", "--preset", "high", "--apply")
        shell(client, "regen-all", "awg31")
        clients = [path for path in self.d.rglob("*-am.conf") if path not in old]
        self.assertEqual(len(clients), len(p.TARGETS) * 3)
        for cfg in clients:
            self.assertTrue(cfg.with_name(cfg.name.replace("-am.conf", ".vpn")).is_file())
            self.assertIn("Endpoint = separate.example.org:", cfg.read_text())
            preset = cfg.name.split("-")[1]
            self.assertEqual(p.client_testa.saved_preset(cfg.read_text().splitlines()), preset)
            if preset == "testa":
                self.assertRegex(cfg.read_text(), r"I1 = <b 0x[0-9a-f]{2400}>")
            else:
                self.assertIn("I1 = " + p.client_testa.PACKETS[preset], cfg.read_text())
            self.assertNotIn("AWG_ENDPOINT3", p.read_state(self.services))
            self.assertIn("RandomTrailers = on", cfg.read_text())
            self.assertIn("DisableCookies = on", cfg.read_text())
        for path, data in old.items():
            self.assertEqual(path.read_bytes(), data)


if __name__ == "__main__":
    unittest.main()
