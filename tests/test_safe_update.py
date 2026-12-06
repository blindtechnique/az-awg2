"""Exercise the update gate with real signed archives and isolated service stubs."""
import fcntl
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str((ROOT / "overlay" if (ROOT / "overlay").exists() else ROOT) / "bin"))
import safe_update as su

ar = su.archive


class Update(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.calls = []
        self.ctl = []
        self.enabled = set()
        self.running = {"unit", "awg-bot"}
        self.local = self.root / "bin"
        self.local.mkdir()
        self.system = self.root / "systemd" / "units"
        self.system.mkdir(parents=True)
        if su.rollback.AZ:
            az = patch.object(ar, "AZ", self.root / "az")
            az.start()
            self.addCleanup(az.stop)
        self.fault = ""
        for mock in (patch.multiple(su, JOURNAL=self.root / "journal", ETC=self.root / "etc", DEST=self.root / "opt",
                                    UNIT=self.system / "awg-bot.service", LOCK=self.root / "lock",
                                    active=self.running.__contains__, run=self.command),
                     patch.multiple(su.rollback, LOCAL=self.local, SYSTEM=self.system, enabled=self.enabled.__contains__),
                     patch.multiple(ar, snapshot_extra=lambda folder: None,
                                    validate=lambda *args: {"wg": ("unit", 123, "vpn", "2")},
                                    verify_live=lambda *args: self.calls.append("live")),
                     patch.dict(os.environ, AWG_REPO_BRANCH="beta", BACKUP_PASS="", AWG_LOCK=str(self.root / "lock"),
                                AWG_UPDATE_RESULT=str(self.root / "result.json"),
                                AWG_BACKUP_DIR=str(self.root)), patch.object(os, "geteuid", return_value=0)):
            mock.start()
            self.addCleanup(mock.stop)
        su.ETC.mkdir()
        (su.ETC / "services.env").write_text("PORT=123\n")
        (su.DEST / "clients").mkdir(parents=True)
        (su.DEST / "clients/old.conf").write_text("original")
        (su.DEST / "awg-doctor.sh").write_text("old doctor")
        (su.DEST / "awg-doctor.sh").chmod(0o751)
        (su.DEST / (su.PREFIX + "rev")).write_text("old revision")
        (self.local / "awg-client").symlink_to("previous")
        su.UNIT.write_text("Environment=AWG_BOT_TOKEN=fake\nEnvironment=AWG_BOT_ADMINS=11,22\n")

    def command(self, *args, **kwargs):
        if args[0] == "systemctl":
            self.ctl.append(args[1:])
            if args[1] == "restart" and self.fault == "restart":
                raise subprocess.CalledProcessError(1, args)
            if args[1] in ("restart", "start"):
                self.running.add(args[2])
            if args[1] == "enable" and "--now" not in args:
                self.enabled.add(args[2])
            if args[1] == "disable" and "--now" not in args:
                self.enabled.discard(args[2])
            if args[1] == "stop":
                self.running.discard(args[2])
            return
        if args[0] == "git":
            value = "beta" if "branch" in args else "a" * (12 if "--short=12" in args else 40)
            return subprocess.CompletedProcess(args, 0, value)
        if args[2] == "backup":
            self.calls.append("backup")
            self.assertIn("--include-legacy-bot", args)
            if self.fault == "backup":
                raise subprocess.CalledProcessError(1, args)
            stage = self.root / "snapshot"
            ar.snapshot(stage, su.ETC, su.DEST)
            self.assertIn("--for-update", args)
            su.rollback.capture(stage / ar.STATE, su.DEST)
            ar.include_legacy_bot(stage / ar.STATE, su.UNIT)
            key = su.DEST / ".backup-signing-key"
            ar.seal(stage, key)
            ar.publish(stage, args[3], bool(os.environ.get("BACKUP_PASS")))
            if self.fault == "signature":
                key.write_bytes(os.urandom(32))
        elif args[2] == "--update":
            self.calls.append("update")
            with su.LOCK.open("a") as lock:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            (su.DEST / "awg-doctor.sh").write_text("new doctor")
            (su.DEST / "awg-doctor.sh").chmod(0o755)
            (self.local / "awg-client").unlink()
            (self.local / "awg-client").symlink_to("new")
            (self.local / "amneziawg-go").write_text("new binary")
            if self.fault == "settings":
                self.running.add("awg-expire.timer")
                self.enabled.add("awg-expire.timer")
                (su.ETC / "services.env").write_text("PORT=999")
                (su.DEST / "expiry.tsv").unlink()
                with sqlite3.connect(su.DEST / "stats.db") as db:
                    db.execute("DELETE FROM traffic")
            if self.fault == "update":
                raise subprocess.CalledProcessError(1, args)
            for name, value in (("branch", "beta"), ("rev", "a" * 12)):
                (su.DEST / (su.PREFIX + name)).write_text(value)
            if self.fault == "revision":
                (su.DEST / (su.PREFIX + "rev")).write_text("wrong")
            if not su.UNIT.exists():
                return
            su.UNIT.write_text("EnvironmentFile=bot.env\n")
            admins = "11" if self.fault == "admins" else "11,22"
            (su.DEST / "bot.env").write_text(f"AWG_BOT_TOKEN=fake\nAWG_BOT_ADMINS={admins}\n")
        elif args[1] == su.BIN / "awg-doctor.sh":
            self.assertEqual(kwargs["env"]["AWG_DOCTOR_AWG_ONLY"], "1")
            self.calls.append("recheck")
            self.assertEqual(args[2:], ("--deep", "--strict"))
            if self.fault == "recheck":
                raise subprocess.CalledProcessError(1, args)
        else:
            self.assertEqual(args[1:], (su.DEST / "awg-doctor.sh", "--deep", "--strict"))
            self.assertEqual(kwargs["env"]["AWG_DOCTOR_AWG_ONLY"], "1")
            self.calls.append("doctor")
            if self.fault in ("doctor", "recheck", "restart"):
                raise subprocess.CalledProcessError(1, args)
            if self.fault == "client":
                (su.DEST / "clients/old.conf").write_text("modified")

    def test_revocation_on_success(self):
        self.cross_deadline(False)

    def test_revocation_on_rollback(self):
        self.cross_deadline(True)

    def cross_deadline(self, fail):
        # Timer is inactive. Only the update transaction can revoke this key.
        server = su.ETC / "wg.conf"
        server.write_text("[Interface]\nPrivateKey = server\n[Peer]\nPublicKey = pub-phone\n")
        client = su.DEST / "clients/vpn/vpn-phone-am.conf"
        client.parent.mkdir()
        client.write_text("[Interface]\nPrivateKey = phone\n")
        for ext in (".vpn", ".conf.png", ".vpn.png"):
            client.with_name("vpn-phone" + ext).write_text("private")
        ledger = su.DEST / "expiry.tsv"
        ledger.write_text("phone\tvpn\t2000000000\n")
        now = [1999999999]

        def command(*args, **kw):
            if args[1] == su.DEST / "awg-doctor.sh":
                now[0] += 2
            if args[1:3] == ("restart", "unit"):
                self.assertNotIn("pub-phone", server.read_text())
            return self.command(*args, **kw)

        with patch.object(su.time, "time", side_effect=lambda: now[0]), \
             patch.object(ar, "pubkey", lambda data: "pub-" + ar.field(data, "PrivateKey")), \
             patch.object(su, "run", command):
            if fail:
                self.fault = "doctor"
                with self.assertRaises(su.UpdateFailure) as result:
                    su.main(ROOT)
                self.assertEqual(result.exception.code, 2)
            else:
                su.main(ROOT)
        self.assertIn(("restart", "unit"), self.ctl)
        self.assertFalse(list(client.parent.iterdir()))
        self.assertFalse(ledger.read_text().strip())
        self.assertNotIn("pub-phone", server.read_text())

    def interrupt(self):
        def crash(*args, **kw):
            result = self.command(*args, **kw)
            if args[2:3] == ("--update",):
                (su.ETC / "services.env").write_text("damaged")
                raise SystemExit(137)
            return result
        with patch.object(su, "run", crash), self.assertRaises(SystemExit):
            su.main(ROOT)
        self.assertTrue((su.JOURNAL / "pending.json").exists())
        self.assertEqual((su.JOURNAL / "pending.json").stat().st_mode & 0o777, 0o600)
        for suffix in (".service", ".timer"):
            self.assertEqual((self.system / (su.WATCH + suffix)).stat().st_mode & 0o777, 0o644)
        self.assertTrue((su.JOURNAL / "bin/safe_update.py").exists())
        self.assertIn(("enable", "--now", su.WATCH + ".timer"), self.ctl)

    def test_resume_after_crash_and_second_interruption(self):
        self.interrupt()
        with self.assertRaisesRegex(RuntimeError, "завершите откат"):
            su.main(ROOT)
        with patch.object(su.rollback, "restore", side_effect=SystemExit(137)), self.assertRaises(SystemExit):
            su.main("--automatic")
        with self.assertRaises(su.UpdateFailure) as result:
            su.main("--automatic")
        self.assertEqual(result.exception.code, 2)
        self.assertEqual((su.ETC / "services.env").read_text(), "PORT=123\n")
        self.assertEqual((su.DEST / "awg-doctor.sh").read_text(), "old doctor")
        self.assertFalse((su.JOURNAL / "pending.json").exists())
        su.main("--automatic")
        self.assertEqual(self.calls.count("recheck"), 1)

    def test_encrypted_resume_waits_for_password(self):
        os.environ["BACKUP_PASS"] = "only-in-memory"
        self.interrupt()
        self.assertNotIn("only-in-memory", (su.JOURNAL / "pending.json").read_text())
        with self.assertRaises(su.UpdateFailure) as result:
            su.main("--automatic")
        self.assertEqual(result.exception.code, 3)
        self.assertTrue((su.JOURNAL / "manual").exists())
        su.main("--automatic")
        self.assertNotIn(("restart", "unit"), self.ctl)
        os.environ["BACKUP_PASS"] = "wrong"
        with self.assertRaises(su.UpdateFailure) as result:
            su.main("--recover")
        self.assertEqual(result.exception.code, 3)
        os.environ["BACKUP_PASS"] = "only-in-memory"
        with self.assertRaises(su.UpdateFailure) as result:
            su.main("--recover")
        self.assertEqual(result.exception.code, 2)
        self.assertFalse((su.JOURNAL / "manual").exists())

    def test_recovery_waits_for_update_lock(self):
        self.interrupt()
        with su.LOCK.open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with self.assertRaises(BlockingIOError):
                su.main("--automatic")
        self.assertNotIn(("restart", "unit"), self.ctl)

    def test_resume_rejects_changed_archive(self):
        self.interrupt()
        backup, = self.root.glob("*/backup.tar.gz")
        backup.write_bytes(b"wrong")
        with self.assertRaises(su.UpdateFailure) as result:
            su.main("--recover")
        self.assertEqual(result.exception.code, 3)
        self.assertNotIn(("restart", "unit"), self.ctl)

    def test_unknown_new_files_not_deleted_or_reported_clean(self):
        self.interrupt()
        extra = su.ETC / "foreign.env"
        extra.write_text("other service")
        with self.assertRaises(su.UpdateFailure) as result:
            su.main("--automatic")
        self.assertEqual(result.exception.code, 3)
        self.assertTrue((su.JOURNAL / "pending.json").exists())
        self.assertEqual(extra.read_text(), "other service")
        extra.unlink()
        with self.assertRaises(su.UpdateFailure) as result:
            su.main("--recover")
        self.assertEqual(result.exception.code, 2)

    def test_signal_waits_for_child_then_rolls_back(self):
        def stop(*args, **kw):
            if args[2:3] == ("--update",):
                su.request_stop(15, None)
            return self.command(*args, **kw)
        with patch.object(su, "run", stop), self.assertRaises(su.UpdateFailure) as result:
            su.main(ROOT)
        self.assertEqual(result.exception.code, 2)
        self.assertEqual(self.calls, ["backup", "update", "recheck", "live"])


    def test_success(self):
        su.main(ROOT)
        self.assertEqual(self.calls, ["backup", "update", "doctor", "live"])
        backup, = self.root.glob("*/backup.tar.gz")
        outcome = json.loads((self.root / "result.json").read_text())
        self.assertEqual(outcome["phase"], "ok")
        self.assertEqual(outcome["backup"], str(backup))
        self.assertEqual(backup.stat().st_mode & 0o777, 0o600)
        self.assertEqual(backup.parent.stat().st_mode & 0o777, 0o700)

    def fails(self, fault, calls):
        self.fault = fault
        if fault in ("backup", "signature"):
            with self.assertRaises((ValueError, subprocess.CalledProcessError)):
                su.main(ROOT)
            self.assertFalse(self.ctl)
            self.assertFalse((self.root / "result.json").exists())
        else:
            with self.assertRaises(su.UpdateFailure) as result:
                su.main(ROOT)
            self.assertEqual(result.exception.code, 3 if fault in ("restart", "recheck") else 2)
            outcome = json.loads((self.root / "result.json").read_text())
            self.assertEqual(outcome["phase"], "rolled_back" if result.exception.code == 2 else "recovery_failed")
            self.assertTrue(Path(outcome["backup"]).is_file())
            if fault != "restart":
                calls.append("recheck")
                if fault != "recheck":
                    calls.append("live")
            self.assertIn(("restart", "unit"), self.ctl)
            self.assertEqual((su.DEST / "awg-doctor.sh").read_text(), "old doctor")
            self.assertEqual((su.DEST / "awg-doctor.sh").stat().st_mode & 0o777, 0o751)
            self.assertEqual((su.DEST / (su.PREFIX + "rev")).read_text(), "old revision")
            self.assertEqual(os.readlink(self.local / "awg-client"), "previous")
            self.assertFalse((self.local / "amneziawg-go").exists())
            self.assertEqual((su.DEST / "clients/old.conf").read_text(), "original")
            self.assertIn("Environment=AWG_BOT_ADMINS=11,22", su.UNIT.read_text())
            self.assertFalse((su.DEST / "bot.env").exists())
        self.assertEqual(self.calls, calls)
        if fault != "backup":
            self.assertTrue(list(self.root.glob("*/backup.tar.gz*")))

    def test_settings_stats_expiry_and_timers(self):
        self.running.add("awg-stats.timer")
        self.enabled.add("awg-stats.timer")
        with sqlite3.connect(su.DEST / "stats.db") as db:
            db.execute("CREATE TABLE traffic (bytes INTEGER)")
            db.execute("INSERT INTO traffic VALUES (123)")
        (su.DEST / "expiry.tsv").write_text("phone\tvpn\t2000000000\n")
        self.fails("settings", ["backup", "update"])
        self.assertEqual((su.ETC / "services.env").read_text(), "PORT=123\n")
        self.assertEqual((su.DEST / "expiry.tsv").read_text(), "phone\tvpn\t2000000000\n")
        with sqlite3.connect(su.DEST / "stats.db") as db:
            self.assertEqual(db.execute("SELECT bytes FROM traffic").fetchone(), (123,))
        self.assertEqual(self.enabled, {"awg-stats.timer"})
        self.assertIn("awg-stats.timer", self.running)
        self.assertNotIn("awg-expire.timer", self.running)

    def test_failed_restart(self):
        self.fails("restart", ["backup", "update", "doctor"])

    def test_failed_recheck_does_not_loop(self):
        self.fails("recheck", ["backup", "update", "doctor"])

    def test_preserve_stopped_bot(self):
        self.running.discard("awg-bot")
        self.fails("doctor", ["backup", "update", "doctor"])
        self.assertNotIn(("start", "awg-bot"), self.ctl)

    def test_without_bot(self):
        su.UNIT.unlink()
        su.main(ROOT)
        self.assertFalse(su.UNIT.exists())
        self.assertFalse((su.DEST / "bot.env").exists())

    def test_stopped_bot(self):
        with patch.object(su, "active", lambda name: name != "awg-bot"):
            su.main(ROOT)
        self.assertIn("live", self.calls)

    def test_backup_failure(self):
        self.fails("backup", ["backup"])

    def test_invalid_signature(self):
        self.fails("signature", ["backup"])

    def test_update_failure(self):
        self.fails("update", ["backup", "update"])

    def test_wrong_revision(self):
        self.fails("revision", ["backup", "update"])

    def test_lost_admin(self):
        self.fails("admins", ["backup", "update"])

    def test_doctor_failure(self):
        self.fails("doctor", ["backup", "update", "doctor"])

    def test_changed_client(self):
        self.fails("client", ["backup", "update", "doctor"])


if __name__ == "__main__":
    unittest.main()
