"""End-to-end polling against a loopback Telegram Bot API stub only."""

import asyncio
from unittest.mock import patch

import pytest
from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.methods import GetMe
from aiohttp import web
from sqlalchemy import text

from store import main
from store.access import change
from store.config import Settings
from store.infra.db import database, migrate


@pytest.mark.parametrize("demo", [False, True], ids=["core", "demo"])
def test_polling(url, demo):
    cfg = Settings(env="test", url=url, demo=demo, token="123456:offline_fake")
    engine = database(cfg)
    try:
        migrate(engine, cfg)
        asyncio.run(poll_locally(cfg, engine))
    finally:
        engine.dispose()


async def poll_locally(cfg, engine):
    demo = cfg.demo
    identity = {
        "id": 123456,
        "is_bot": True,
        "first_name": "Offline",
        "username": "local_demo_bot",
    }
    customer = {"id": 35, "is_bot": False, "first_name": "Test"}
    msg = {"date": 1760000000, "chat": {"id": 35, "type": "private"}, "message_id": 7}

    def cb(n, data):
        return {
            "update_id": n,
            "callback_query": {
                "id": str(n),
                "from": customer,
                "chat_instance": "1",
                "message": dict(msg, **{"from": identity}),
                "data": data,
            },
        }

    feed = [{"update_id": 1, "message": {**msg, "from": customer, "text": "/start"}}]
    if demo:
        feed.extend(
            [
                cb(2, "catalog"),
                cb(3, "reserve:1"),
                cb(4, "issue:1"),
                cb(5, "issue:1"),
                cb(6, "history"),
                cb(7, "detail:1"),
            ]
        )
    else:
        change(engine, 80, "bootstrap", 80)
        feed.append(cb(2, "issue:42"))
        owner = {**customer, "id": 80}
        for n, cmd in enumerate(
            [
                "/category Tools",
                "/product 1 | Example | Details",
                "/plan 1 | TEST30 | Standard | 30 | 90 | 2",
            ],
            3,
        ):
            feed.append(
                {
                    "update_id": n,
                    "message": {
                        **msg,
                        "chat": {"type": "private", "id": 80},
                        "from": owner,
                        "text": cmd,
                    },
                }
            )
        publish = cb(6, "publish:1")
        publish["callback_query"]["from"] = owner
        publish["callback_query"]["message"]["chat"] = {"id": 80, "type": "private"}
        feed.extend(
            [
                publish,
                cb(7, "category:1"),
                cb(8, "product:1"),
                cb(9, "show:1"),
                cb(10, "hide:1"),
            ]
        )
    done = asyncio.Event()
    calls = []
    responses = []

    async def api(req):
        method = req.match_info["method"]
        form = await req.post()
        calls.append(method)
        if method == "getMe":
            result = {
                **{
                    k: False
                    for k, f in GetMe.__returning__.model_fields.items()
                    if f.is_required()
                },
                **identity,
            }
        elif method == "getUpdates":
            offset = int(form.get("offset", 0))
            result = [m for m in feed if m["update_id"] >= offset][:1]
            if not result:
                done.set()
                await asyncio.sleep(0.2)
        elif method == "sendMessage":
            responses.append(form["text"])
            result = {**msg, "from": identity, "text": form["text"]}
        elif method == "answerCallbackQuery":
            result = True
        else:
            raise ValueError(method)
        return web.json_response({"ok": True, "result": result})

    server = web.Application()
    server.router.add_post("/bot{fake}/{method}", api)
    runner = web.AppRunner(server, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    base = "http://127.0.0.1:" + str(runner.addresses[0][1])

    def local_bot(token):
        return Bot(token, session=AiohttpSession(api=TelegramAPIServer.from_base(base)))

    dp = main.dispatcher(cfg, engine)
    try:
        with (
            patch("aiogram.Bot", local_bot),
            patch.object(main, "dispatcher", return_value=dp),
        ):
            task = asyncio.create_task(main.poll(cfg, engine))
            try:
                await asyncio.wait_for(done.wait(), 12)
                await asyncio.wait_for(dp.stop_polling(), 5)
                await asyncio.wait_for(task, 5)
            finally:
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        assert len(responses) == len(feed), (calls, responses)
        assert calls.count("answerCallbackQuery") == sum(
            "callback_query" in u for u in feed
        )
        if demo:
            assert "انتخاب پلن" in responses[1]
            assert "رزرو شده" in responses[2]
            assert "سفارش اخیر" in responses[5]
            assert (
                "DEMO-" in responses[3] and responses[3] == responses[4] == responses[6]
            ), responses
            with engine.connect() as c:
                assert (
                    c.scalar(text("select count(*) from orders where state='issued'"))
                    == 1
                )
        else:
            assert "آماده‌سازی" in responses[0]
            assert "فعال نیست" in responses[1]
            assert "قابل مشاهده" in responses[5]
            assert "Details" in responses[8] and "90 ⭐" in responses[8]
            assert "دسترسی ندارید" in responses[9]
            assert not any("DEMO-" in m for m in responses)
    finally:
        await runner.cleanup()
