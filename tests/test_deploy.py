import asyncio
from pathlib import Path
from unittest.mock import AsyncMock

import yaml
from aiogram import Bot
from aiogram.types import Update

from store.config import Settings
from store.main import dispatcher


def test_compose_gate():
    services = yaml.safe_load(Path("compose.yaml").read_text())["services"]
    assert services["migrate"]["depends_on"]["db"]["condition"] == "service_healthy"
    for name in ("bot", "owner", "check"):
        assert (
            services[name]["depends_on"]["migrate"]["condition"]
            == "service_completed_successfully"
        )
        assert not any(
            "MIGRATION" in str(val) for val in services[name]["environment"].values()
        )
    assert "ports" not in services["db"]
    assert "BOT_TOKEN" not in services["migrate"]["environment"]


def test_offline_telegram_callback(core):
    cfg = Settings(env="prod", url="postgresql+psycopg://localhost/unused")

    async def simulate():
        dp = dispatcher(cfg, core[0])
        user = {"id": 21, "is_bot": False, "first_name": "Demo"}
        msg = {
            "message_id": 1,
            "date": 1000000000,
            "chat": {"type": "private", "id": 21},
            "from": user,
            "text": "/start",
        }
        async with Bot("123456:offline_test") as bot:
            send = AsyncMock(return_value=True)
            bot.session.make_request = send
            await dp.feed_update(
                bot, Update.model_validate({"update_id": 4, "message": msg})
            )
            assert "آماده‌سازی" in send.await_args.args[1].text
            callback = {
                "message": msg,
                "from": user,
                "id": "old",
                "chat_instance": "a",
                "data": "issue:42",
            }
            await dp.feed_update(
                bot, Update.model_validate({"update_id": 5, "callback_query": callback})
            )
            assert send.await_count == 3
            assert send.await_args.args[1].text == "این گزینه دیگر فعال نیست."

    asyncio.run(simulate())
