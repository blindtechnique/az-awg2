"""Run with python3 tests/test_release.py. All files and keys are disposable."""
import os
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
AZ = (ROOT / "overlay").exists()
sys.path.insert(0, str((ROOT / "overlay" if AZ else ROOT) / "bin"))
import awg_archive as ar
import awg_state as state


class Release(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.src = self.root / "src"
        self.src.mkdir()
        (self.src / "MANIFEST").write_text(ar.PROJECT + " backup old\n")
        self.file = self.root / "backup.tar.gz"

    def test_expiry(self):
        for bad in ("", "typo", "0s", "-2d", "1+1h", "999999999999d"):
            with self.assertRaises(ValueError):
                state.deadline(bad)
        self.assertGreater(state.deadline("08h"), 0)
        ledger = self.root / "expiry"
        state.set_expiry(ledger, "a.b", "vpn", "1")
        state.set_expiry(ledger, "axb", "vpn", "2")
        state.set_expiry(ledger, "a.b", "vpn", "")
        self.assertEqual(ledger.read_text(), "axb\tvpn\t2\n")

    def test_atomic_failure(self):
        self.file.write_bytes(b"previous")
        with patch.dict(os.environ, PATH="/missing"), self.assertRaises(OSError):
            ar.publish(self.src, self.file, False)
        self.assertEqual(self.file.read_bytes(), b"previous")
        self.file.unlink()
        with patch.dict(os.environ, BACKUP_PASS="test"), patch.object(ar, "cipher", side_effect=OSError):
            with self.assertRaises(OSError):
                ar.publish(self.src, self.file, True)
        self.assertEqual(list(self.root.iterdir()), [self.src])

    def test_authenticated_and_legacy(self):
        with patch.dict(os.environ, BACKUP_PASS="test"):
            out = ar.publish(self.src, self.file, True)
            self.assertFalse(self.file.exists())
            self.assertEqual(out.stat().st_mode & 0o777, 0o600)
            ar.unpack(out, self.root / "good")
            data = bytearray(out.read_bytes())
            data[-1] ^= 1
            out.write_bytes(data)
            with self.assertRaises(SystemExit):
                ar.unpack(out, self.root / "bad")
            ar.publish(self.src, self.file, False)
            ar.cipher(self.file, out, False)
            ar.unpack(out, self.root / "legacy")

    def test_unsafe_archive(self):
        for name in ("../escape", "/etc/passwd", "clients/symlink"):
            with tarfile.open(self.file, "w:gz") as tar:
                item = tarfile.TarInfo(name)
                if name.endswith("symlink"):
                    item.type = tarfile.SYMTYPE
                    item.linkname = "/"
                tar.addfile(item)
            with self.assertRaises(ValueError):
                ar.unpack(self.file, self.root / name.split("/")[-1])

    def test_wrong_project_and_shell(self):
        (self.src / "MANIFEST").write_text("other backup old")
        ar.publish(self.src, self.file, False)
        with self.assertRaises(ValueError):
            ar.unpack(self.file, self.root / "wrong")
        path = self.src / "services.env"
        for value in ("A=$(id)", "A=1;id", "PATH=/tmp", 'A="\x60id\x60"'):
            path.write_text(value)
            with self.assertRaises(ValueError):
                ar.env(path)

    def test_primary_and_extra(self):
        (self.src / "obfuscation3.env").write_text("AWG_RandomTrailers='on'\n")
        self.assertEqual(ar.layers(self.src, dict(LAYER2="1", LAYER3="1")), {"2":"2", "3":"31"})
        (self.src / "obfuscation3.env").write_text("")
        self.assertEqual(ar.layers(self.src, dict(LAYER2="1", LAYER3="1", LAYER31="1")),
                         {"2":"2", "3":"3", "31":"31"})


if __name__ == "__main__":
    unittest.main()
