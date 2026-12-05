"""Exercise the update gate with real signed archives and isolated service stubs."""
import os
from pathlib import Path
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
        self.fault = ""
        for mock in (patch.multiple(su, ETC=self.root / "etc", DEST=self.root / "opt",
                                    UNIT=self.root / "unit", LOCK=self.root / "lock",
                                    active=lambda name: True, run=self.command),
                     patch.multiple(ar, snapshot_extra=lambda folder: None,
                                    validate=lambda *args: {"wg": ("unit", 123, "vpn", "2")},
                                    verify_live=lambda *args: self.calls.append("live")),
                     patch.dict(os.environ, AWG_REPO_BRANCH="beta", BACKUP_PASS="",
                                AWG_BACKUP_DIR=str(self.root)), patch.object(os, "geteuid", return_value=0)):
            mock.start()
            self.addCleanup(mock.stop)
        su.ETC.mkdir()
        (su.ETC / "services.env").write_text("PORT=123\n")
        (su.DEST / "clients").mkdir(parents=True)
        (su.DEST / "clients/old.conf").write_text("original")
        su.UNIT.write_text("Environment=AWG_BOT_TOKEN=fake\nEnvironment=AWG_BOT_ADMINS=11,22\n")

    def command(self, *args, **kwargs):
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
            ar.include_legacy_bot(stage / ar.STATE, su.UNIT)
            key = su.DEST / ".backup-signing-key"
            ar.seal(stage, key)
            ar.publish(stage, args[3], False)
            if self.fault == "signature":
                key.write_bytes(os.urandom(32))
        elif args[2] == "--update":
            self.calls.append("update")
            if self.fault == "update":
                raise subprocess.CalledProcessError(1, args)
            for name, value in (("branch", "beta"), ("rev", "a" * 12)):
                (su.DEST / (su.PREFIX + name)).write_text(value)
            if not su.UNIT.exists():
                return
            su.UNIT.write_text("EnvironmentFile=bot.env\n")
            admins = "11" if self.fault == "admins" else "11,22"
            (su.DEST / "bot.env").write_text(f"AWG_BOT_TOKEN=fake\nAWG_BOT_ADMINS={admins}\n")
        else:
            self.assertEqual(args[1:], (su.DEST / "awg-doctor.sh", "--deep", "--strict"))
            self.calls.append("doctor")
            if self.fault == "doctor":
                raise subprocess.CalledProcessError(1, args)
            if self.fault == "client":
                (su.DEST / "clients/old.conf").write_text("modified")

    def test_success(self):
        su.main(ROOT)
        self.assertEqual(self.calls, ["backup", "update", "doctor", "live"])
        backup, = self.root.glob("*/backup.tar.gz")
        self.assertEqual(backup.stat().st_mode & 0o777, 0o600)
        self.assertEqual(backup.parent.stat().st_mode & 0o777, 0o700)

    def fails(self, fault, calls):
        self.fault = fault
        with self.assertRaises((RuntimeError, ValueError, subprocess.CalledProcessError)):
            su.main(ROOT)
        self.assertEqual(self.calls, calls)
        if fault != "backup":
            self.assertTrue(list(self.root.glob("*/backup.tar.gz")))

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

    def test_lost_admin(self):
        self.fails("admins", ["backup", "update"])

    def test_doctor_failure(self):
        self.fails("doctor", ["backup", "update", "doctor"])

    def test_changed_client(self):
        self.fails("client", ["backup", "update", "doctor"])


if __name__ == "__main__":
    unittest.main()
