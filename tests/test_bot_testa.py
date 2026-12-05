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


class TestA(unittest.TestCase):
    def test_original_packet(self):
        self.assertEqual(len(client_testa.INITIAL), 1200)
        self.assertEqual(hashlib.sha256(client_testa.INITIAL).hexdigest(),
                         "06a05662b20250c3deb761ae258fb6ae84948166c6a749c09e3882248aee1222")

    def test_choices(self):
        for svc in bot.SVC_TITLE:
            for ttl, preset in (("", "testa"), ("6h", "testa"), ("", "default")):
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
            if preset == "testa":
                cmd += ["--client-preset", preset]
            run.assert_called_once_with(cmd)
            send.assert_awaited_once_with(42, svc, "phone")

    def test_large_uri(self):
        with tempfile.TemporaryDirectory() as root, patch.object(bot, "CLIENT_DIR", root), \
                patch.object(bot.bot, "send_document", new_callable=AsyncMock) as send, \
                patch.object(bot, "FSInputFile") as file:
            path = Path(root) / "vpn/vpn-phone.vpn"
            path.parent.mkdir()
            path.write_text("vpn://" + "a" * 4500)
            asyncio.run(bot.send_awg_files(42, "vpn", "phone"))
            file.assert_called_once_with(str(path), filename="phone-vpn.txt")
            send.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
