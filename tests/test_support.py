import pytest
from test_delivery import bot, paid, send
from test_orders import race, scalar, seed
from test_payments import USER
from test_webhook import OPTIONS

from store.access import Denied, change
from store.config import Settings
from store.main import build_view
from store.modules import payments
from store.modules import support as s
from store.modules.catalog import Invalid
from store.workers.delivery import keyring


@pytest.fixture
def case(core):
    e = seed(core[0], ["private-stock"]).execution_options(stars_mode="test")
    o, _ = paid(e)
    change(e, 10, "grant_support", 77)
    change(e, 10, "grant_finance", 88)
    cfg = Settings(env="test", url=core[1].url, **OPTIONS)
    return e, o, build_view(cfg, e)


def test_customer_history_and_ticket(case):
    e, o, view = case
    b = bot()
    assert send(e, b)
    title, kb = view(USER, f"order:{o.id}")
    assert "ارسال شد" in title and "private-stock" not in title
    button = kb.inline_keyboard[0][0].callback_data
    assert "دسترسی ندارید" in view(99, button, "cb1")[0]
    assert "در صف" in view(USER, button, "cb2")[0]
    assert send(e, b)
    assert b.send_message.await_args_list[0] == b.send_message.await_args_list[1]
    title, kb = view(USER, message="/paysupport")
    assert "@payments_team" in title
    button = kb.inline_keyboard[0][0].callback_data
    assert "دسترسی ندارید" in view(99, button, "cb3")[0]
    assert "مالی" in view(USER, button, "cb4")[0]
    assert "مالی" in view(USER, button, "cb5")[0]
    assert scalar(e, "SELECT count(*) FROM tickets") == 1
    assert "پیام تست" in view(USER, request="m1", message="/reply 1 پیام تست")[0]
    assert "تیکت" in view(77, message="/desk")[0]
    assert "دسترسی ندارید" in view(88, "ticket:1")[0]
    assert "دسترسی ندارید" in view(77, message="/finance")[0]
    assert "دسترسی ندارید" in view(USER, "handle:1:close", "cb6")[0]
    assert "در حال رسیدگی" in view(77, "handle:1:take", "cb7")[0]
    assert "ارجاع شد" in view(77, "handle:1:escalate", "cb8")[0]
    assert "دسترسی ندارید" in view(77, "ticket:1")[0]
    assert "پیام تست" in view(88, "ticket:1")[0]
    for user in (USER, 77, 88, 10):
        assert "private-stock" not in repr(view(user, "ticket:1"))


def test_access_and_lifecycle(case):
    e, o, _ = case

    def create(i):
        return s.create(e, USER, o.id, "delivery", str(i))

    assert len(set(race([lambda n=n: create(n) for n in range(5)]))) == 1
    tid = create(8)
    assert len(s.listing(e, USER)) == 1 and not s.listing(e, 99)
    assert not s.listing(e, 88, staff=True)
    with pytest.raises(Denied):
        s.listing(e, USER, staff=True)
    with pytest.raises(Denied):
        s.update(e, 99, tid, "reply", "msg1", "text")
    with pytest.raises(Denied):
        payments.draft_refund(e, 77, 1, "not allowed")
    with pytest.raises(Invalid):
        s.update(e, 77, tid, "wait", "cb1")
    s.update(e, 77, tid, "take", "cb2")
    s.update(e, 77, tid, "reply", "msg2", "Please confirm")
    s.update(e, 77, tid, "wait", "cb3")
    assert s.detail(e, USER, tid)[0].state == "waiting"
    s.update(e, USER, tid, "reply", "msg3", "Confirmed")
    with pytest.raises(Invalid):
        s.update(e, USER, tid, "reply", "msg3", "Confirmed")
    assert s.detail(e, 77, tid)[0].state == "working"
    change(e, 10, "revoke_support", 77)
    with pytest.raises(Denied):
        s.update(e, 77, tid, "close", "cb4")
    s.update(e, 10, tid, "close", "cb5")
    assert s.detail(e, USER, tid)[0].state == "closed"
    assert len(s.detail(e, USER, tid, 1)[1]) == 1
    with pytest.raises(Invalid):
        s.update(e, USER, tid, "reply", "msg4", "no")
    assert create(99) != tid
    assert scalar(e, "SELECT count(*) FROM audit_logs WHERE reason='Confirmed'") == 0


def test_private_delivery_commands(case):
    e, o, view = case
    assert "دسترسی ندارید" in view(USER, message="/deliveries")[0]
    assert o.public_id in view(77, message="/deliveries")[0]
    assert "دسترسی ندارید" in view(77, message="/tasks")[0]
    assert "دسترسی ندارید" in view(77, message="/file 1", document="test_file")[0]
    assert "دسترسی ندارید" in view(77, message="/manual 1")[0]
    assert "دسترسی ندارید" in view(88, f"retry:{o.id}", "cb")[0]
    assert "دسترسی ندارید" in view(99, message="/reply 1 message", request="m")[0]


def test_worker_environment(monkeypatch):
    for name, value in dict(
        APP_ENV="dev",
        DATABASE_URL="sqlite:///test.db",
        STARS_MODE="test",
        BOT_TOKEN="123:abc",
        DELIVERY_KEYS="1=" + "aa" * 32,
    ).items():
        monkeypatch.setenv(name, value)
    settings = Settings.load("deliver")
    assert (
        settings.delivery_keys
        and not settings.webhook_secret
        and "aa" * 32 not in repr(settings)
    )
    assert Settings.load("check").delivery_keys is None
    monkeypatch.setenv("STARS_MODE", "live")
    with pytest.raises(ValueError):
        Settings.load("deliver")
    monkeypatch.setenv("STARS_MODE", "off")
    with pytest.raises(ValueError):
        Settings.load("deliver")
    for value in ["", "1=abc", "0=" + "ab" * 32, "1=" + "aa" * 32 + ",1=" + "bb" * 32]:
        with pytest.raises(ValueError):
            keyring(value)


def test_private_dispatch_and_replayed_updates(case):
    import asyncio
    import time
    from unittest.mock import AsyncMock

    from aiogram import Bot
    from aiogram.types import Update
    from test_webhook import TOKEN

    from store.main import dispatcher
    from store.webhook import dispatch

    e, o, _ = case
    cfg = Settings(
        env="test", url=e.url.render_as_string(hide_password=False), **OPTIONS
    )
    dp = dispatcher(cfg, e)

    async def simulate():
        async with Bot(TOKEN) as b:
            b.session.make_request = AsyncMock(return_value=True)
            sender = {"id": USER, "is_bot": False, "first_name": "Demo"}
            chat = {"id": USER, "type": "private"}
            msg = {
                "from": sender,
                "chat": chat,
                "date": int(time.time()),
                "message_id": 50,
            }

            def event(uid, **data):
                return Update.model_validate(
                    dict(update_id=uid, **data), context={"bot": b}
                )

            async def submit(uid, actor, chat, data):
                callback = {
                    "id": str(uid),
                    "from": actor,
                    "chat_instance": "demo",
                    "data": data,
                    "message": {**msg, "chat": chat},
                }
                await dispatch(event(uid, callback_query=callback), e, b, dp)

            await submit(
                80, sender, {"id": -5, "type": "group"}, f"newticket:{o.id}:delivery"
            )
            await submit(
                81, sender, {"id": 91, "type": "private"}, f"newticket:{o.id}:delivery"
            )
            assert scalar(e, "SELECT count(*) FROM tickets") == 0
            await submit(82, sender, chat, f"newticket:{o.id}:delivery")
            assert scalar(e, "SELECT count(*) FROM tickets") == 1
            reply = event(83, message={**msg, "text": "/reply 1 awaiting delivery"})
            await dispatch(reply, e, b, dp)
            await dispatch(reply, e, b, dp)
            assert (
                scalar(e, "SELECT count(*) FROM ticket_events WHERE action='buyer'")
                == 1
            )
            assert "awaiting delivery" in b.session.make_request.await_args.args[1].text
            assert (
                scalar(
                    e,
                    "SELECT count(*) FROM inbox WHERE body LIKE '%awaiting delivery%'",
                )
                == 0
            )

    asyncio.run(simulate())
