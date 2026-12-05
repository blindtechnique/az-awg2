"""Exercise actual CLI operations without root, network, mounts or a live systemd."""
import fcntl
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
AZ = (ROOT / "overlay").exists()
BIN = (ROOT / "overlay" if AZ else ROOT) / "bin"
DEST = "/opt/antizapret-awg" if AZ else "/opt/awg3"
CLI = "client-awg.sh" if AZ else "awg-client.sh"


class Restore(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.r = Path(tmp.name)
        self.d = self.r / "dest"
        self.e = self.r / "etc"
        self.s = self.e / "services.env"
        self.marker = self.e / ".restore-in-progress"
        self.file = self.r / "snapshot.tar.gz"
        self.log = self.r / "log"
        self.log.touch()
        self.az = self.r / "az"
        self.knot = self.r / "knot"
        self.lock = self.r / "lock"
        self.env = dict(os.environ, PATH=str(self.r) + ":" + os.environ["PATH"],
                        AWG_LOCK=str(self.lock), LOG=str(self.log), ETC=str(self.e))
        for d in (self.d, self.e, self.az, self.knot, self.r / "obfuscation"):
            d.mkdir()
        for name in ("awg_archive.py", "awg_rollback.py", "awg_state.py", "awg-backup.sh", CLI):
            text = (BIN / name).read_text()
            if name == "awg_rollback.py":
                text = text.replace("/usr/local/bin", str(self.r / "usr/local/bin"))
                text = text.replace("/etc/systemd/system", str(self.r / "etc/systemd/system"))
            for old, new in [("/etc/amnezia/amneziawg", self.e), (DEST, self.d),
                             ("/root/antizapret", self.az), ("/etc/knot-resolver", self.knot),
                             ("/etc/openvpn/easyrsa3", self.r / "pki"),
                             ("/etc/wireguard/ips", self.r / "ips")]:
                text = text.replace(old, str(new))
            (self.d / name).write_text(text)
        shutil.copyfile(BIN / "awg-export.py", self.d / "awg-export.py")
        shutil.copyfile(BIN / "client_testa.py", self.d / "client_testa.py")
        (self.d / "awg-knot-view.sh").write_text("exit 0\n")
        (self.az / "setup").write_text("WIREGUARD_HOST=old.example\n")
        (self.az / "doall.sh").write_text("exit 0\n")
        (self.knot / "kresd.conf").write_text("original\n")
        self.stub("systemctl", '''echo "$*" >>"$LOG"
if [ "$1" = restart ] && [ "$KILL" = yes ]; then kill -9 "$PPID"; exit 1; fi
[ "$1" != "$FAIL" ]''')
        self.stub("awg", r'''case "$1" in
 pubkey) sed 's/^/pub-/' ;;
 genkey) echo "key-$$" ;;
 genpsk) echo psk ;;
 set) [ "$FAIL" != remove ] && [ "$FAIL" != activate ] ;;
 show) case "$3" in
    allowed-ips) [ "$FAIL" != readback ] && awk '/^PublicKey/{k=$3} /^AllowedIPs/{print k,$3}' "$ETC/$2.conf" ;;
    listen-port) awk '/^ListenPort/{print $3}' "$ETC/$2.conf" ;;
    public-key) awk '/^PrivateKey/{print "pub-" $3}' "$ETC/$2.conf" ;;
    peers) awk '/^PublicKey/{print $3}' "$ETC/$2.conf" ;;
 esac ;;
esac''')
        self.stub("ip", 'echo "2: awg2: <UP>"; echo "3: vpn-awg: <UP>"')
        self.svc = "vpn" if AZ else "awg2"
        self.iface = "vpn-awg" if AZ else "awg2"
        self.conf = self.e / (self.iface + ".conf")
        self.s.write_text("MODE=parallel\nAZ_IFACE=antizapret-awg\nAZ_SUBNET=10.29.9\n"
                          "AZ_PORT=41112\nAZ_DNS=10.29.8.1\nAZ_SPLIT=1\nVPN_IFACE=vpn-awg\n"
                          "VPN_SUBNET=10.28.9\nVPN_PORT=41111\nVPN_DNS=10.28.8.1\nVPN_SPLIT=0\nMTU=1320\n"
                          if AZ else "LAYER2=1\nIFACE2=awg2\nPORT2=41111\nSUBNET2=10.28.9\n"
                          "ENDPOINT=old.example\nWAN=eth0\n")
        (self.e / "obfuscation.env").write_text("AWG_Jc=4\n")
        self.conf.write_text("[Interface]\nPrivateKey = server\nListenPort = 41111\nAddress = 10.28.9.1/24\n")
        if AZ:
            (self.e / "antizapret-awg.conf").write_text(self.conf.read_text().replace(
                "41111", "41112").replace("10.28", "10.29"))
        self.profile = self.d / "clients" / self.svc / (self.svc + "-old-am.conf")
        self.ledger = self.d / "expiry.tsv"
        self.call(CLI, "add", "old", self.svc, "--ttl", "1h")
        self.call("awg-backup.sh", "backup", self.file)

    def stub(self, name, text):
        p = self.r / name
        p.write_text("#!/bin/sh\n" + text + "\n")
        p.chmod(0o700)

    def call(self, name, *args, fail=False):
        p = subprocess.run(["bash", self.d / name, *args], cwd=self.r, env=self.env,
                           capture_output=True, stdin=subprocess.DEVNULL, text=True, timeout=15, umask=0o022)
        self.assertEqual(p.returncode != 0, fail, p.stdout + p.stderr)
        return p

    def restore(self, *args, **kw):
        return self.call("awg-backup.sh", "restore", self.file, *args, **kw)

    def test_preset_archive_roundtrip_and_regeneration(self):
        shutil.copyfile(BIN / "client_testa.py", self.d / "client_testa.py")
        shutil.copyfile(BIN / "awg-export.py", self.d / "awg-export.py")
        old = self.profile.read_bytes()
        for preset in ("testa", "testb", "testc"):
            self.call(CLI, "add", preset, self.svc, "--client-preset", preset, "--ttl", "6h")
        self.assertEqual(self.profile.read_bytes(), old)
        # Simulate a client issued by the original TestA release.
        import testa_original
        self.call(CLI, "add", "legacy", self.svc, "--client-preset", "testa")
        legacy = self.profile.with_name(self.svc + "-legacy-am.conf")
        lines = legacy.read_text().splitlines()
        original = "I1 = <b 0x" + testa_original.INITIAL.hex() + ">"
        legacy.write_text("\n".join(original if line.startswith("I1 =") else line for line in lines) + "\n")
        self.call(CLI, "regen-all")
        self.assertIn(original, legacy.read_text())
        self.call("awg-backup.sh", "backup", self.file)
        saved = {p: p.read_bytes() for p in self.profile.parent.iterdir() if p.is_file()}
        deadlines = self.ledger.read_bytes()
        for path in saved:
            path.unlink()
        self.restore("--accept-clients")
        self.assertEqual(self.ledger.read_bytes(), deadlines)
        for path, data in saved.items():
            self.assertEqual(path.read_bytes(), data)
        self.call(CLI, "regen-all")
        for path, data in saved.items():
            if path.suffix == ".conf" and path != self.profile:
                self.assertEqual(path.read_bytes(), data)

    def test_peer_failure_and_retry_keeps_keys(self):
        for failure in ("activate", "readback"):
            self.env["FAIL"] = failure
            self.call(CLI, "add", failure, self.svc, "--client-preset", "testa", fail=True)
            path = self.profile.with_name(f"{self.svc}-{failure}-am.conf")
            data = path.read_bytes()
            self.env.pop("FAIL")
            self.call(CLI, "activate", failure, self.svc)
            self.assertEqual(data, path.read_bytes())

    def test_export_failure_is_not_success(self):
        before = {p: p.read_bytes() for p in self.profile.parent.iterdir()}
        (self.d / "awg-export.py").write_text("raise OSError('write failed')\n")
        self.call(CLI, "regen-all", fail=True)
        self.call(CLI, "add", "broken", self.svc, fail=True)
        self.assertEqual(before, {p: p.read_bytes() for p in self.profile.parent.iterdir()})
        self.assertNotIn("# broken", self.conf.read_text())

    def test_invalid_profile_and_stale_link(self):
        self.call(CLI, "add", "alpha", self.svc, "--client-preset", "testa")
        path = self.profile.with_name(self.svc + "-alpha-am.conf")
        good = path.read_text()
        path.write_text("\n".join(x for x in good.splitlines() if not x.startswith("I1 =")))
        self.call("awg-backup.sh", "backup", self.file, fail=True)
        packet = next(line for line in good.splitlines() if line.startswith("I1 ="))
        changed = packet[:-2] + ("0" if packet[-2] != "0" else "1") + ">"
        path.write_text(good.replace(packet, changed))
        path.with_name(self.svc + "-alpha.vpn").unlink()
        self.call("awg-backup.sh", "backup", self.file, fail=True)
        path.write_text(good)
        path.with_name(self.svc + "-alpha.vpn").write_text("vpn://stale")
        self.call("awg-backup.sh", "backup", self.file, fail=True)
        # A rollback snapshot must preserve the old bytes even if the cache is stale.
        self.call("awg-backup.sh", "backup", self.file, "--for-update")
        import sys
        subprocess.run([sys.executable, self.d / "awg-export.py", "--check-profiles", path.parent.parent],
                       env=self.env, check=True)
        subprocess.run([sys.executable, self.d / "awg-export.py", "--migrate-tree", path.parent.parent],
                       env=self.env, check=True)
        self.assertEqual(path.read_text(), good)
        self.call("awg-backup.sh", "backup", self.file)
        self.call(CLI, "repair-exports")
        self.call("awg-backup.sh", "backup", self.file)

    def test_partial_publish_rolls_back(self):
        import runpy
        from contextlib import ExitStack
        from unittest.mock import patch
        import sys
        with patch.object(sys, "path", [str(BIN)] + sys.path):
            export = runpy.run_path(str(BIN / "awg-export.py"))
            put = export["put_file"]
            conf = self.profile.with_name("rollback-am.conf")
            link = conf.with_name("rollback.vpn")
            link.write_bytes(b"before")
            def fail(path, data):
                if path == conf and data:
                    raise OSError("simulated disk error")
                put(path, data)
            with patch.dict(export["publish"].__globals__, put_file=fail):
                with self.assertRaisesRegex(OSError, "simulated disk error"), ExitStack() as undo:
                    export["publish"](conf, b"[Interface]\nPrivateKey = client\nAddress = 10.0.0.2/32\n[Peer]\nPublicKey = server\nEndpoint = example.org:1234\n", undo)
            self.assertEqual(link.read_bytes(), b"before")
            self.assertFalse(conf.exists())
            self.assertFalse(conf.with_name("rollback.conf.png").exists())

    def test_qr_collision_and_old_cache(self):
        import importlib.util
        for first, second in (("a-vpn", "a"), ("b", "b-vpn")):
            for name in (first, second):
                self.call(CLI, "add", name, self.svc, "--client-preset", "testc")
            base = self.profile.parent / (self.svc + "-" + first.split("-")[0])
            wrong = base.with_name(base.name + "-vpn.png")
            wrong.write_bytes(b"historical ambiguous cache")
            self.call("awg-backup.sh", "backup", self.file)
            self.restore()
            self.assertFalse(wrong.exists())
            survivor = self.profile.with_name(self.svc + "-" + second)
            files = [survivor.with_name(survivor.name + ext) for ext in (".vpn", "-am.conf")]
            if importlib.util.find_spec("segno"):
                files += [survivor.with_name(survivor.name + ext) for ext in (".conf.png", ".vpn.png")]
            before = [path.read_bytes() for path in files]
            wrong.write_bytes(b"legacy key")
            self.call(CLI, "del", first, self.svc)
            self.assertFalse(wrong.exists())
            self.assertEqual(before, [path.read_bytes() for path in files])

    def test_timer_retry_and_lock(self):
        original = self.conf.read_bytes()
        for ttl in ("", "typo", "0s", "1+1h"):
            self.call(CLI, "add", "bad", self.svc, "--ttl", ttl, fail=True)
        self.env["FAIL"] = "is-active"
        self.call(CLI, "add", "bad", self.svc, "--ttl", "1h", fail=True)
        self.assertEqual(original, self.conf.read_bytes())
        self.ledger.write_text(f"old\t{self.svc}\t1\n")
        with self.lock.open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.call(CLI, "expire-check")
            self.assertEqual(original, self.conf.read_bytes())
        self.env["FAIL"] = "remove"
        self.call(CLI, "expire-check", fail=True)
        self.assertTrue(self.profile.exists() and self.ledger.read_text())
        del self.env["FAIL"]
        self.call(CLI, "expire-check")
        self.assertFalse(self.profile.exists())
        self.assertEqual(self.ledger.read_text(), "")
        self.assertNotIn("[Peer]", self.conf.read_text())

    def test_rollback_and_interrupt(self):
        self.s.write_text(self.s.read_text() + "AWG_ENDPOINT2=other.example\n")
        before = self.s.read_bytes()
        self.env["FAIL"] = "restart"
        self.restore(fail=True)
        self.assertEqual(before, self.s.read_bytes())
        self.assertTrue(self.marker.exists())
        del self.env["FAIL"]
        self.env["KILL"] = "yes"
        self.restore(fail=True)
        self.assertTrue(self.marker.exists())
        del self.env["KILL"]
        self.restore()
        self.assertFalse(self.marker.exists())
        self.assertNotIn("other.example", self.s.read_text())

    def test_primary_downgrade(self):
        self.s.write_text(self.s.read_text() + "LAYER3=1\n")
        (self.e / "obfuscation3.env").write_text("AWG_RandomTrailers='on'\n")
        self.restore(fail=True)
        self.assertFalse(self.marker.exists())
        self.assertIn("LAYER3=1", self.s.read_text())

    def test_signed_restore_and_roster(self):
        original = self.profile.read_bytes()
        self.restore("--telegram")
        self.call(CLI, "add", "new", self.svc)
        self.restore(fail=True)
        self.restore("--accept-clients")
        self.assertEqual(original, self.profile.read_bytes())
        self.assertFalse(list(self.profile.parent.glob("*-new-am.conf")))
        self.assertEqual(self.profile.stat().st_mode & 0o777, 0o600)
        (self.d / ".backup-signing-key").write_bytes(os.urandom(32))
        self.restore("--telegram", fail=True)
        self.restore("--plan")

    def test_wal_and_bot(self):
        live = self.d / "bot.env"
        live.write_text("AWG_BOT_TOKEN=old\nAWG_BOT_ADMINS=1,2\n")
        (self.d / "install-state.env").write_text("AWG_BOT_TOKEN=old\n")
        db = self.d / "stats.db"
        c = sqlite3.connect(db)
        c.execute("pragma journal_mode=WAL")
        c.execute("create table t(x)")
        c.execute("insert into t values (42)")
        c.commit()
        self.call("awg-backup.sh", "backup", self.file)
        c.close()
        db.unlink()
        live.write_text("AWG_BOT_TOKEN=new\nAWG_BOT_ADMINS=3,4\n")
        if not AZ:
            self.s.write_text(self.s.read_text().replace("old.example", "new.example").replace("eth0", "ens3"))
        self.restore()
        self.assertIn("new", live.read_text())
        self.assertIn("3,4", (self.d / "install-state.env").read_text())
        if not AZ:
            self.assertIn("new.example", self.s.read_text())
            self.assertIn("ens3", self.s.read_text())
        with sqlite3.connect(db) as c:
            self.assertEqual(c.execute("select x from t").fetchone(), (42,))
        c.close()
        self.restore("--restore-bot")
        self.assertIn("1,2", live.read_text())

    def test_expired_restore(self):
        self.ledger.write_text(f"old\t{self.svc}\t1\n")
        self.call("awg-backup.sh", "backup", self.file)
        self.restore("--accept-clients")
        self.assertNotIn("[Peer]", self.conf.read_text())
        self.assertFalse(self.profile.exists())

    def test_legacy_import_and_incomplete_archive(self):
        import tarfile
        stage = self.r / "legacy"
        # This fixture is produced locally by the CLI above.
        with tarfile.open(self.file) as tar:
            for member in tar:
                if member.isfile():
                    path = stage / member.name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(tar.extractfile(member).read())
        for name in ("INDEX.json", "SIGNATURE"):
            (stage / name).unlink()
        (stage / "MANIFEST").write_text(("AntiZapret-AWG" if AZ else "awg3") + " backup 2025\n")
        if AZ:
            (stage / "amneziawg/services.env").unlink()
        def pack():
            with tarfile.open(self.file, "w:gz") as tar:
                tar.add(stage, arcname=".")
        pack()
        self.s.write_text(self.s.read_text().replace("41111", "45555"))
        before = self.s.read_bytes()
        self.restore("--telegram", fail=True)
        self.assertEqual(before, self.s.read_bytes())
        self.restore()
        self.assertIn("41111", self.s.read_text())
        self.call(CLI, "add", "next", self.svc)
        self.assertIn(":41111", next(self.profile.parent.glob("*-next-am.conf")).read_text())
        if AZ:
            self.s.write_text(self.s.read_text().replace("10.28.9", "10.28.99"))
            self.restore("--accept-clients", fail=True)
            self.s.write_text(self.s.read_text().replace("10.28.99", "10.28.9"))
        (stage / "amneziawg" / self.conf.name).unlink()
        pack()
        before = self.conf.read_bytes()
        self.restore("--accept-clients", fail=True)
        self.assertEqual(before, self.conf.read_bytes())
        self.assertFalse(self.marker.exists())

    def test_telegram_excludes_secrets(self):
        import tarfile
        for name in ("bot.env", "install-state.env"):
            (self.d / name).write_text("AWG_BOT_TOKEN=private\n")
        self.call("awg-backup.sh", "backup", self.file, "--telegram")
        with tarfile.open(self.file) as tar:
            self.assertFalse(any(n.endswith(("bot.env", "install-state.env")) for n in tar.getnames()))
        self.restore("--telegram")

    def test_failed_archive_write_and_empty_password(self):
        original = self.file.read_bytes()
        self.stub("tar", ': >"$2"; exit 43')
        self.call("awg-backup.sh", "backup", self.file, fail=True)
        self.assertEqual(self.file.read_bytes(), original)
        (self.r / "tar").unlink()
        self.env["BACKUP_PASS"] = ""
        self.call("awg-backup.sh", "backup", self.file, "--encrypt", fail=True)
        self.assertEqual(self.file.read_bytes(), original)
        self.stub("openssl", "exit 42")
        self.env["BACKUP_PASS"] = "test"
        fresh = self.r / "private.tar.gz"
        self.call("awg-backup.sh", "backup", fresh, "--encrypt", fail=True)
        self.assertFalse(fresh.exists())
        self.assertFalse(Path(str(fresh) + ".enc").exists())

    def test_explicit_layer_rollback(self):
        extra = "AZ3_IFACE=az3\nVPN3_IFACE=vpn3\n" if AZ else "IFACE3=awg3\n"
        self.s.write_text(self.s.read_text() + "LAYER3=1\n" + extra)
        profile = self.e / "obfuscation3.env"
        profile.write_text("AWG_RandomTrailers=on\n")
        denied = self.restore(fail=True)
        self.assertIn("--replace-layers", denied.stderr)
        self.restore("--replace-layers", "--plan")
        self.assertTrue(profile.exists())
        self.restore("--replace-layers")
        self.assertFalse(profile.exists())
        self.assertIn("disable --now awg3@", self.log.read_text())

    def test_restore_lock_and_preserve_live_db(self):
        db = self.d / "stats.db"
        with sqlite3.connect(db) as c:
            c.execute("create table live(x)")
            c.execute("insert into live values (9)")
        c.close()
        # A competing nonblocking reader must not acquire the lock during restart.
        self.stub("systemctl", 'if [ "$1" = restart ]; then flock -n "$AWG_LOCK" true && exit 9; fi\nexit 0')
        self.restore()
        with sqlite3.connect(db) as c:
            self.assertEqual(c.execute("select x from live").fetchone(), (9,))
        c.close()


    def test_live_mismatch_rolls_back(self):
        original = self.s.read_text() + "AWG_ENDPOINT2=before.example\n"
        self.s.write_text(original)
        tool = self.r / "awg"
        tool.write_text(tool.read_text().replace("listen-port) awk", "listen-port) echo 65535; exit 0; awk"))
        self.restore(fail=True)
        self.assertEqual(self.s.read_text(), original)
        self.assertTrue(self.marker.exists())

    def test_local_endpoint_and_timer(self):
        self.s.write_text(self.s.read_text() + "AWG_ENDPOINT2=here.example\n")
        self.env["FAIL"] = "is-enabled"
        self.restore(fail=True)
        self.assertFalse(self.marker.exists())
        del self.env["FAIL"]
        old = self.profile.read_bytes()
        self.restore("--local-endpoints")
        self.assertIn("here.example", self.s.read_text())
        self.assertEqual(self.profile.read_bytes(), old)
        for name in ("client_endpoints.py", "bot_upgrade.py", "awg-export.py"):
            shutil.copyfile(BIN / name, self.d / name)
        flags = ("--local-endpoints", "--rewrite-endpoints")
        self.restore(*flags, "--plan")
        self.assertEqual(self.profile.read_bytes(), old)
        self.restore(*flags)
        self.assertEqual(self.profile.read_bytes(), old.replace(b"old.example", b"here.example"))
        self.assertIn(b"here.example", self.profile.read_bytes())
        self.assertTrue(self.profile.with_name(self.svc + "-old.vpn").is_file())

    def test_optional_legacy_v3(self):
        self.stub("amneziawg-go", "exit 0")
        extra = "LAYER3=1\n"
        targets = [("AZ3_", "az3"), ("VPN3_", "vpn3")] if AZ else [("", "awg3")]
        for n, (prefix, iface) in enumerate(targets):
            suffix = "" if AZ else "3"
            net = f"10.32.{n}"
            port = 51200 + n
            extra += f"{prefix}IFACE{suffix}={iface}\n{prefix}SUBNET{suffix}={net}\n{prefix}PORT{suffix}={port}\n"
            (self.e / (iface + ".conf")).write_text(
                f"[Interface]\nPrivateKey = server\nListenPort = {port}\nAddress = {net}.1/24\n")
            (self.e / (iface + ".env")).write_text(f"PORT={port}\n")
        self.s.write_text(self.s.read_text() + extra)
        profile = self.e / "obfuscation3.env"
        profile.write_text("AWG_Jc=4\n")
        self.call("awg-backup.sh", "backup", self.file)
        stale = self.e / (targets[0][1] + ".v3")
        stale.write_text("obsolete\n")
        self.restore()
        self.assertFalse(stale.exists())
        profile.write_text("AWG_RandomTrailers=on\n")
        self.call("awg-backup.sh", "backup", self.file, fail=True)


    def test_interrupted_legacy_pki_is_preserved(self):
        old = self.r / "pki.old"
        (old / "pki").mkdir(parents=True)
        key = old / "pki/ca.crt"
        key.write_text("archived")
        self.call("awg-backup.sh", "backup", self.file)
        key.write_text("current")
        self.restore("--plan")
        self.assertEqual(key.read_text(), "current")
        self.env["FAIL"] = "restart"
        self.restore(fail=True)
        current = self.r / "pki/pki/ca.crt"
        self.assertEqual(current.read_text(), "current")
        del self.env["FAIL"]
        self.restore()
        self.assertEqual(current.read_text(), "archived")

    def test_pki_and_dns_recovery(self):
        pki = self.r / "pki"
        pki.mkdir()
        key = pki / "key"
        key.write_text("archived")
        self.call("awg-backup.sh", "backup", self.file)
        key.write_text("current")
        self.env["FAIL"] = "restart"
        self.restore(fail=True)
        self.assertEqual(key.read_text(), "current")
        del self.env["FAIL"]
        self.restore()
        self.assertEqual(key.read_text(), "archived")
        self.assertIn("restart kresd@1", self.log.read_text())


    def test_engine_pin_checks_binary(self):
        source = (ROOT / "patches/antizapret-awg-integration.sh").read_text()
        build = source[source.index("install_awg3() {"):source.index("finish_engine() {")]
        tree = self.r / "src/amneziawg-go"
        (tree / ".git").mkdir(parents=True)
        candidate = self.r / "candidate"
        self.env.update(SRC=str(tree.parent), PREPARE_GO31="1", AWG_STAGE_ENGINE=str(candidate),
                        AWG_GO_REF="v3.1.20261116")
        for name in ("git", "make", "apt-get"):
            self.stub(name, "exit 0")
        self.stub("amneziawg-go", "echo amneziawg-go v3.0.20260805")
        artifact = tree / "amneziawg-go"
        artifact.write_text("#!/bin/sh\necho amneziawg-go v3.0.20260805\n")
        artifact.chmod(0o700)
        command = "set -euo pipefail\nlog(){ :; }; err(){ :; }; install_go3(){ :; }\n" + build + "\ninstall_awg3"
        self.assertNotEqual(subprocess.run(["bash", "-c", command], env=self.env).returncode, 0)
        self.assertFalse(candidate.exists())
        artifact.write_text("#!/bin/sh\necho amneziawg-go v3.1.20261116\n")
        subprocess.run(["bash", "-c", command], env=self.env, check=True)
        self.assertEqual(candidate.read_bytes(), artifact.read_bytes())


if __name__ == "__main__":
    unittest.main()
