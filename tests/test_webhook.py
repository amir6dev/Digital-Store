"""Loopback HTTP test, using real Telegram Update models and a fake bot session."""

import asyncio
import time
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot
from aiohttp.test_utils import TestClient, TestServer
from test_orders import reserve, scalar, seed
from test_payments import BOT, USER

from store.config import Settings
from store.main import build_view
from store.modules import payments
from store.webhook import HEADER, application
from store.workers.billing import send_one

SECRET = "s" * 40
TOKEN = f"{BOT}:offline_test"
OPTIONS = dict(
    stars_mode="test",
    webhook_secret=SECRET,
    webhook_url="https://billing.example/telegram",
    support="@payments_team",
    token=TOKEN,
)


def test_authenticated_webhook_flow(core):
    e, base = core
    cfg = Settings(env="test", url=base.url, **OPTIONS)
    engine = e.execution_options(stars_mode="test")
    seed(engine, ["fake-key"])
    payments.bind(engine, BOT, True)
    o = reserve(engine, USER)
    view = build_view(cfg, engine)
    title, kb = view(USER, f"order:{o.id}")
    assert (
        "آزمایشی" in title and kb.inline_keyboard[0][0].callback_data == f"pay:{o.id}"
    )
    assert "دسترسی ندارید" in view(USER + 1, f"pay:{o.id}")[0]
    assert "در صف" in view(USER, f"pay:{o.id}")[0]
    assert "@payments_team" in view(USER, message="/paysupport")[0]
    assert "دسترسی ندارید" in view(USER, message="/finance")[0]

    async def simulate():
        async with Bot(TOKEN) as bot:
            send = AsyncMock(return_value=True)
            bot.session.make_request = send
            await send_one(engine, bot)
            method = send.await_args.args[1]
            assert method.__api_method__ == "sendInvoice"
            assert (
                method.currency == "XTR"
                and len(method.prices) == 1
                and method.prices[0].amount == 90
            )
            assert method.payload and "fake-key" not in repr(method)
            sender = {"id": USER, "is_bot": False, "first_name": "Demo"}
            chat = {"type": "private", "id": USER}
            fields = {
                "currency": "XTR",
                "total_amount": 90,
                "invoice_payload": method.payload,
            }
            q = {
                "update_id": 4,
                "pre_checkout_query": {"id": "q1", "from": sender, **fields},
            }
            receipt = {
                **fields,
                "telegram_payment_charge_id": "ch",
                "provider_payment_charge_id": "",
            }
            msg = {
                "date": int(time.time()),
                "from": sender,
                "chat": chat,
                "message_id": 12,
            }
            success = {"update_id": 5, "message": dict(msg, successful_payment=receipt)}
            headers = {HEADER: SECRET}
            async with TestClient(TestServer(application(cfg, engine, bot))) as client:

                async def post(obj):
                    return (
                        await client.post("/telegram", json=obj, headers=headers)
                    ).status

                assert (await client.post("/telegram", json=q)).status == 403
                assert (
                    await client.post("/telegram", json=q, headers={HEADER: "wrong"})
                ).status == 403
                assert await post({"body": "x" * 300000}) == 413
                assert await post({"junk": "bad"}) == 400
                assert scalar(engine, "SELECT count(*) FROM inbox") == 0
                assert await post(q) == 200
                response = send.await_args.args[1]
                assert (
                    response.__api_method__ == "answerPreCheckoutQuery" and response.ok
                )
                assert scalar(engine, "SELECT count(*) FROM payments") == 0
                assert await post(success) == 200
                assert await post(success) == 200
                assert await post({**success, "update_id": 6}) == 200
                assert scalar(engine, "SELECT count(*) FROM payments") == 1
                assert (
                    scalar(engine, "SELECT count(*) FROM outbox WHERE kind='deliver'")
                    == 1
                )
                normal = {"update_id": 7, "message": dict(msg, text="/orders")}
                assert await post(normal) == 200
                count = send.await_count
                assert await post(normal) == 200 and send.await_count == count
                assert "پرداخت شده" in view(USER, f"order:{o.id}")[0]
                assert "تخصیص قطعی" in view(10, "unit:1")[0]
                assert "امور مالی" in view(10, message="/finance")[0]
                title, buttons = view(10, message="/refund 1 | درخواست مشتری")
                assert "استرداد کامل" in title
                assert (
                    "در صف" in view(10, buttons.inline_keyboard[0][0].callback_data)[0]
                )
                assert (
                    await post(
                        {"update_id": 8, "message": dict(msg, refunded_payment=receipt)}
                    )
                    == 200
                )
                assert "برگشت" in view(USER, f"order:{o.id}")[0]
                assert scalar(engine, "SELECT count(*) FROM ledger_entries") == 2
                assert (
                    scalar(
                        engine, "SELECT count(*) FROM inbox WHERE completed_at IS NULL"
                    )
                    == 0
                )

    asyncio.run(simulate())


@pytest.mark.parametrize(
    "changes",
    [
        {"demo": True},
        {"stars_mode": "live"},
        {"webhook_url": "http://example.org/telegram"},
        {"webhook_secret": "unsafe"},
        {"support": ""},
        {"webhook_url": "https://example.org/random"},
    ],
)
def test_bad_billing_settings(changes):
    with pytest.raises(ValueError):
        Settings(env="dev", url="sqlite:///test.db", **(OPTIONS | changes))


def test_disabled_polling_never_invoices(core):
    e, cfg = core
    o = reserve(seed(e, ["sample"]), USER)
    view = build_view(cfg, e)
    assert "pay:" not in repr(view(USER, f"order:{o.id}"))
    assert "فعال نیست" in view(USER, f"pay:{o.id}")[0]
    assert scalar(e, "SELECT count(*) FROM invoices") == 0
