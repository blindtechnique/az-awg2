"""SIGKILL a real worker. With --systemd run recovery via a private test timer.

Only the timer and its service are registered with the host. The fixture
redirects AWG paths and tunnel commands to an isolated temporary installation.
Run the systemd variant on a disposable Linux runner as root.
"""
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time
import unittest

if sys.argv[1:2] == ["--resume"]:
    sys.path.insert(0, str(Path(sys.argv[2]) / "journal/bin"))
    import safe_update  # load the journal copy before importing the fixture

import test_safe_update as fixture
su = fixture.su


def resume(root):
    case = fixture.Update()
    case.root, case.calls, case.ctl = root, [], []
    case.local, case.system = root / "bin", root / "systemd" / "units"
    case.enabled, case.running, case.fault = set(), {"unit", "awg-bot"}, ""
    su.JOURNAL, su.ETC, su.DEST = root / "journal", root / "etc", root / "opt"
    assert su.BIN == su.JOURNAL / "bin"
    su.UNIT, su.LOCK = case.system / "awg-bot.service", root / "lock"
    su.rollback.LOCAL, su.rollback.SYSTEM = case.local, case.system
    su.rollback.enabled = case.enabled.__contains__
    su.archive.AZ = root / "az"
    su.archive.validate = lambda *a: {"wg": ("unit", 123, "vpn", "2")}
    su.archive.verify_live = lambda *a: None
    su.active, su.run = case.running.__contains__, case.command
    try:
        # Mirror the non-root fixture only in the isolated unit test.
        from unittest.mock import patch
        with patch.object(os, "geteuid", return_value=0):
            su.main("--automatic")
    except su.UpdateFailure as exc:
        if exc.code != 2:
            raise
    (root / "recovered").touch()


class Kill(unittest.TestCase):
    def test_sigkill(self):
        case = fixture.Update()
        case.setUp()
        self.addCleanup(case.doCleanups)
        root = case.root
        su.WATCH = "awg-test-" + root.name
        pending = su.JOURNAL / "pending.json"
        system = "--systemd" in sys.argv
        unit = su.WATCH + ".service"
        timer = su.WATCH + ".timer"
        runner = [sys.executable, str(Path(__file__).resolve()), "--resume", str(root)]
        if system:
            self.assertEqual(os.geteuid(), 0)
            self.assertTrue(Path("/run/systemd/system").is_dir())
            # Register the generated timer before the crash, just as arm() does.
            # Only replace ExecStart to inject fixture paths and simulated peers.
            runtime = Path("/run/systemd/system")
            def clean():
                subprocess.run(["systemctl", "stop", timer, unit], check=False)
                for name in (unit, timer):
                    (runtime / name).unlink(missing_ok=True)
                subprocess.run(["systemctl", "daemon-reload"], check=True)
            self.addCleanup(clean)
        def invoke(*args, **kw):
            if system and args == ("systemctl", "enable", "--now", timer):
                service = (case.system / unit).read_text()
                cmd = f"/usr/bin/python3 -EsB {su.JOURNAL}/bin/safe_update.py --automatic"
                self.assertIn("ExecStart=" + cmd, service)
                import shlex
                (runtime / unit).write_text(service.replace(cmd, shlex.join(runner)))
                shutil.copyfile(case.system / timer, runtime / timer)
                subprocess.run(["systemctl", "daemon-reload"], check=True)
                subprocess.run(["systemctl", "start", timer], check=True)
            result = case.command(*args, **kw)
            if args[2:3] == ("--update",):
                (su.ETC / "services.env").write_text("damaged")
                os.kill(os.getpid(), signal.SIGKILL)
            return result
        pid = os.fork()
        if not pid:
            try:
                su.run = invoke
                su.main(fixture.ROOT)
            finally:
                os._exit(1)
        self.assertEqual(os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]), -signal.SIGKILL)
        self.assertTrue(pending.exists())
        if not system:
            subprocess.run(runner, check=True)
        deadline = time.monotonic() + 110
        while not (root / "recovered").exists() and time.monotonic() < deadline:
            time.sleep(1)
        self.assertTrue((root / "recovered").exists())
        self.assertFalse(pending.exists())
        self.assertEqual((su.ETC / "services.env").read_text(), "PORT=123\n")
        self.assertEqual((su.DEST / "awg-doctor.sh").read_text(), "old doctor")
        self.assertEqual(os.readlink(case.local / "awg-client"), "previous")
        self.assertFalse((case.local / "amneziawg-go").exists())


if __name__ == "__main__":
    if sys.argv[1:2] == ["--resume"]:
        resume(Path(sys.argv[2]))
    else:
        unittest.main(argv=sys.argv[:1])
