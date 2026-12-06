"""Offline tests of update callbacks, restart-independent reporting and terminal menus."""
import asyncio
import os
from pathlib import Path
import pty
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import aiogram_stub

ROOT = Path(__file__).resolve().parents[1]
AZ = (ROOT / "overlay").is_dir()
aiogram_stub.install()
sys.path.insert(0, str(ROOT / "bot"))
os.environ.update(AWG_BOT_TOKEN="test-secret", AWG_BOT_ADMINS="11,22")
import awg_bot as b


class UpdateUI(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cli = self.root / "update"
        self.log = self.root / "job.log"
        self.status = self.root / "status"
        (self.root / "bot.env").touch()
        self.sent = AsyncMock()
        for mock in (patch.multiple(b, UPDATE_ROOT=self.root, UPDATE_CLI=str(self.cli),
                                    UPDATE_LOG=str(self.log), UPDATE_STATUS=str(self.status),
                                    INSTALL_SH_URL=b.OFFICIAL + "main/install.sh"),
                     patch.object(b.bot, "send_message", self.sent)):
            mock.start()
            self.addCleanup(mock.stop)
        (self.root / (".layer-branch" if AZ else ".branch")).write_text("beta\n")

    def script(self, text):
        self.cli.write_text("#!/bin/bash\n" + text)
        self.cli.chmod(0o700)

    def test_outcomes_survive_restart(self):
        for phase, rc in b.FINAL_CODES.items():
            self.sent.reset_mock()
            self.script('[[ $1 == beta && -z $AWG_BOT_TOKEN ]] || exit 88\n'
                        'echo \'{"phase":"' + phase + '","backup":"/root/a&b.enc"}\' > "$AWG_UPDATE_RESULT"\n'
                        f'exit {rc}\n')
            self.assertEqual(asyncio.run(b.update_worker()), rc)
            self.assertEqual(b.read_update()["phase"], phase)
            self.assertEqual(self.status.stat().st_mode & 0o777, 0o600)
            self.assertEqual({c.args[0] for c in self.sent.await_args_list}, {11, 22})
            self.assertIn("/root/a&amp;b.enc", self.sent.await_args.args[1])

    def test_no_false_success_or_rollback(self):
        for rc in (0, 2, 3):
            b.save_update({"phase": "ok"})
            self.script(f"exit {rc}\n")
            self.assertEqual(asyncio.run(b.update_worker()), 1)
            self.assertEqual(b.read_update()["phase"], "unknown")

    def test_unsupported_mirror_and_download_error(self):
        def download(args, **kw):
            Path(args[args.index("-o") + 1]).write_text("# --safe-update without rollback support\nexit 0")
            return SimpleNamespace(returncode=0)
        with patch.object(b, "INSTALL_SH_URL", "https://example.invalid/custom"):
            with patch.object(b.subprocess, "run", side_effect=download) as cmd:
                self.assertEqual(b.run_update(), 1)
                self.assertEqual(cmd.call_count, 1)
            with patch.object(b.subprocess, "run", return_value=SimpleNamespace(returncode=22)):
                self.assertEqual(b.run_update(), 1)

    def test_compatible_mirror_uses_safe_mode(self):
        def download(args, **kw):
            if args[0] == "curl":
                Path(args[args.index("-o") + 1]).write_text("# AWG_SAFE_UPDATE_API=1\n")
            return SimpleNamespace(returncode=0)
        with patch.object(b, "INSTALL_SH_URL", "https://example.invalid/custom"):
            with patch.object(b.subprocess, "run", side_effect=download) as cmd:
                self.assertEqual(b.run_update(), 0)
                self.assertEqual(cmd.call_args.args[0][-1], "--safe-update")

    def test_retry_only_missing_admin(self):
        seen = []
        async def deliver(admin, *args, **kwargs):
            seen.append(admin)
            if admin == 22 and seen.count(22) == 1:
                raise OSError("offline")
        self.sent.side_effect = deliver
        with patch.object(b.asyncio, "sleep", AsyncMock()):
            asyncio.run(b.notify_update("done"))
        self.assertEqual(sorted(seen), [11, 22, 22])

    def test_detached_job_and_duplicate(self):
        with patch.object(b, "unit_active", return_value=False), patch.object(b, "run", return_value=(0, "", "")) as run:
            b.start_update()
            args = run.call_args.args[0]
            self.assertEqual(args[0], "systemd-run")
            self.assertIn(f"EnvironmentFile={self.root}/bot.env", args)
            self.assertEqual(args[-1], "--update-worker")
            self.assertNotIn("test-secret", str(args))
            self.assertEqual(self.log.stat().st_mode & 0o777, 0o600)
        with patch.object(b, "unit_active", return_value=True), patch.object(b, "run") as run:
            self.assertIn("уже", b.start_update())
            run.assert_not_called()

    def test_admin_and_confirmation(self):
        self.script("exit 0")
        c = SimpleNamespace(data="updawg:safe", answer=AsyncMock(),
                            message=SimpleNamespace(chat=SimpleNamespace(id=999)))
        with patch.object(b, "show", AsyncMock()) as show, patch.object(b, "start_update", return_value="started") as start:
            asyncio.run(b.on_cb(c, None))
            start.assert_not_called()
            c.message.chat.id = 11
            for c.data in ("upd:awg", "updawg:go"):
                asyncio.run(b.on_cb(c, None))
                self.assertEqual(show.await_args.args[2].inline_keyboard[0][0].callback_data, "updawg:safe")
                start.assert_not_called()
            c.data = "updawg:safe"
            asyncio.run(b.on_cb(c, None))
            start.assert_called_once()

    def test_legacy_layer_without_safe_updater(self):
        c = SimpleNamespace(data="updawg:safe", answer=AsyncMock(),
                            message=SimpleNamespace(chat=SimpleNamespace(id=11)))
        with patch.object(b, "show", AsyncMock()) as show, patch.object(b, "start_update") as start:
            asyncio.run(b.on_cb(c, None))
            start.assert_not_called()
            self.assertIn("нет команды безопасного обновления", show.await_args.args[1])

    def test_installer_menu_propagates_rollback(self):
        name = "menu_existing" if AZ else "menu_installed"
        text = (ROOT / "install.sh").read_text()
        fn = text[text.index(name + "() {"):].split("\n}", 1)[0] + "\n}"
        (self.root / "update.sh").write_text('[[ $1 == beta ]] && exit 2\nexit 99\n')
        master, slave = pty.openpty()
        try:
            os.write(master, b"4\n")
            cmd = 'ask_pick() { c=1; }\n' + fn + "\n" + name
            result = subprocess.run(["bash", "-c", cmd], stdin=slave, timeout=5, capture_output=True,
                                    env=dict(os.environ, REPO_DIR=str(self.root), REPO_BRANCH="beta"))
            self.assertEqual(result.returncode, 2, result.stderr)
        finally:
            os.close(master)
            os.close(slave)


if __name__ == "__main__":
    unittest.main()
