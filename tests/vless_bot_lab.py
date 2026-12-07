"""Drive the bot's confirmation flow against the installed CLI, without Telegram."""
import asyncio
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch


def confirm(action, name, value=None):
    import aiogram_stub
    root = Path(__file__).resolve().parents[1]
    with patch.dict(sys.modules, {}), patch.object(sys, "path", [str(root / "bot"), *sys.path]), patch.dict(
            os.environ, AWG_BOT_TOKEN="123456:AAstub", AWG_BOT_ADMINS="42", AWG_SERVICES_ENV="/nonexistent"):
        aiogram_stub.install()
        import awg_bot as bot
        admin = SimpleNamespace(id=42, type="private")
        msg = SimpleNamespace(chat=admin, from_user=admin, text=value, answer=AsyncMock())
        cb = SimpleNamespace(message=msg, from_user=admin)
        state = AsyncMock()

        async def drive():
            with patch.object(bot, "show", AsyncMock()) as show:
                await bot.vl_menu(cb, state, action + ":" + name)
                if value is not None:
                    state.get_data.return_value = state.update_data.await_args.kwargs
                    await bot.vl_access_input(msg, state)
                    keys = msg.answer.await_args.kwargs["reply_markup"]
                else:
                    keys = show.await_args.args[2]
                ticket = keys.inline_keyboard[0][0].callback_data
                assert ticket.startswith("vl:confirm:")
                await bot.vl_menu(cb, state, ticket[3:])
                assert "Изменения сохранены" in show.await_args.args[1]

        asyncio.run(drive())
