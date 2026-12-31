"""Crash and replay tests. All stock and Telegram responses are synthetic."""

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter
from aiogram.methods import SendMessage
from alembic import command
from alembic.config import Config
from test_orders import race, scalar, seed
from test_payments import BOT, USER, apply, approve

from store.access import Denied, change
from store.config import Settings
from store.infra.db import database, migrate
from store.modules import catalog, orders
from store.modules import delivery as d
from store.modules import payments as p
from store.modules.catalog import Invalid, clock, query
from store.workers import delivery as w

KEYS = w.keyring("1=" + (b"X" * 32).hex())


def bot():
    b = AsyncMock()
    b.id = BOT
    b.send_message.return_value = b.send_document.return_value = SimpleNamespace(
        message_id=98
    )
    return b


def paid(e):
    p.bind(e, BOT, True)
    o, data = approve(e)
    assert apply(e, 2, "paid", data) == "paid"
    return o, data


@pytest.fixture
def sale(core):
    e = seed(core[0], ["internal-code", "second-code"])
    o, data = paid(e)
    return e, o, data


def send(e, b, keys=KEYS):
    return asyncio.run(w.send_one(e, b, keys))


def due(e):
    with e.begin() as c:
        query(
            c,
            "UPDATE outbox SET available_at=:now WHERE kind='deliver'",
            now=clock(c) - timedelta(seconds=5),
        )


def test_upgrade_paid_queue_and_restart(url):
    cfg = Settings(env="test", url=url)
    e = database(cfg)
    try:
        alembic = Config()
        alembic.set_main_option("script_location", "migrations_core")
        with e.begin() as c:
            alembic.attributes.update(connection=c, environment="test")
            command.upgrade(alembic, "core004")
        seed(e, ["fake-legacy"])
        o, _ = paid(e)
        e.dispose()
        e = database(cfg)
        migrate(e, cfg)
        migrate(e, cfg)
        assert orders.history(e, USER)[0].id == o.id
        b = bot()
        assert send(e, b)
        assert "fake-legacy" in b.send_message.await_args.kwargs["text"]
        assert d.progress(e, USER, o.id).status == "done"
        assert not send(e, b)
    finally:
        e.dispose()


def test_resend_authorization_and_same_item(sale):
    e, o, _ = sale
    b = bot()
    assert send(e, b)
    assert b.send_message.await_args.kwargs == dict(
        chat_id=USER,
        protect_content=True,
        text=f"سفارش {o.public_id}\nکد مجوز شما\ninternal-code",
    )
    for staff in (False, True):
        with pytest.raises(Denied):
            d.resend(e, 99, o.id, "bad", staff=staff)
    assert d.progress(e, 99, o.id) is None
    results = race([lambda n=n: d.resend(e, USER, o.id, str(n)) for n in range(4)])
    assert sum(results) == 1
    assert send(e, b)
    assert b.send_message.await_args_list[0] == b.send_message.await_args_list[1]
    assert scalar(e, "SELECT count(DISTINCT item_id) FROM delivery_attempts") == 1
    assert (
        scalar(e, "SELECT count(*) FROM inventory_items WHERE state='available'") == 1
    )
    with pytest.raises(Invalid):
        d.resend(e, USER, o.id, "again")


def test_lease_fencing(sale):
    e, o, _ = sale
    claims = race([lambda: w.claim(e, BOT) for _ in range(4)])
    (old,) = filter(bool, claims)
    due(e)
    assert send(e, bot())
    w.finish(e, *old, "temporary")
    assert d.progress(e, USER, o.id).status == "done"
    assert (
        scalar(e, "SELECT count(*) FROM delivery_attempts WHERE outcome='unknown'") == 1
    )
    assert w.payload(e, BOT, *old, KEYS) is None


def test_block_then_return(sale, caplog):
    e, o, _ = sale
    b = bot()
    b.send_message.side_effect = TelegramForbiddenError(
        method=SendMessage(chat_id=USER, text="fake"), message="internal-code"
    )
    assert send(e, b)
    due(e)
    assert not send(e, b)
    assert d.progress(e, USER, o.id).status == "blocked"
    assert "internal-code" not in caplog.text
    assert d.resend(e, USER, o.id, "return")
    b.send_message.side_effect = None
    assert send(e, b)
    assert b.send_message.await_args_list[0] == b.send_message.await_args_list[1]
    assert (
        scalar(e, "SELECT count(*) FROM inventory_movements WHERE action='allocate'")
        == 1
    )


def test_keys_and_support_resend(sale):
    e, o, _ = sale
    b = bot()
    assert send(e, b, w.keyring("1=" + "ad" * 32))
    assert send(e, b) is False
    b.send_message.assert_not_called()
    assert scalar(e, "SELECT outcome FROM delivery_attempts") == "invalid_asset"
    change(e, 10, "grant_support", 77)
    assert d.queue(e, 77)[0].status == "failed"
    assert d.resend(e, 77, o.id, "staff", staff=True)
    assert send(e, b)
    assert b.send_message.await_args.kwargs["chat_id"] == USER
    assert not d.queue(e, 77)
    change(e, 10, "revoke_support", 77)
    with pytest.raises(Denied):
        d.queue(e, 77)


def test_refund_stops_leased_delivery(sale):
    e, o, _ = sale
    job = w.claim(e, BOT)
    _, token = p.draft_refund(e, 10, 1, "test")
    p.confirm_refund(e, 10, token)
    assert w.payload(e, BOT, *job, KEYS) is None
    w.finish(e, *job, "temporary")
    with pytest.raises(Denied):
        d.resend(e, USER, o.id, "return")
    assert not send(e, bot())
    assert d.progress(e, USER, o.id).reversing


def test_retry_delay_and_limit(sale, caplog):
    e, o, _ = sale
    b = bot()
    b.send_message.side_effect = TelegramRetryAfter(
        method=SendMessage(chat_id=USER, text="fake"), message="fake", retry_after=120
    )
    assert send(e, b) and not send(e, b)
    with e.connect() as c:
        assert orders.as_datetime(
            query(c, "SELECT available_at FROM outbox WHERE kind='deliver'").scalar()
        ) > clock(c) + timedelta(seconds=110)
    b.send_message.side_effect = TimeoutError("internal-code")
    for i in range(w.MAX_TRIES - 1):
        due(e)
        assert send(e, b)
    due(e)
    assert not send(e, b)
    assert d.progress(e, USER, o.id).status == "failed"
    assert "internal-code" not in caplog.text


def special(e, kind):
    from store.modules import inventory

    change(e, 10, "bootstrap", 10)
    catalog.create(e, 10, "category", "Tools")
    catalog.create(e, 10, "product", 1, "Editor", "One device")
    catalog.create(e, 10, "plan", 1, "L30", "Month", 30, 90, 1)
    d.configure(e, 10, 1, kind, "file_1" if kind == "file" else None)
    catalog.create(e, 10, "supplier", "Vendor")
    batch = inventory.stage(
        e,
        10,
        inventory.Vault(b"X" * 32, b"Y" * 32, 1),
        1,
        1,
        "INV",
        "1.25",
        "USD",
        ["capacity-token"],
    )
    inventory.decide(e, 10, batch, True)
    catalog.edit(e, 10, "plan", 1, "published", 1)
    return e


def test_file_version_snapshot(core):
    e = special(core[0], "file")
    q = orders.prepare(e, USER, 1)
    catalog.edit(e, 10, "plan", 1, "published", 0)
    assert d.configure(e, 10, 1, "file", "file_2") == 2
    catalog.edit(e, 10, "plan", 1, "published", 1)
    assert orders.reserve(e, USER, q.token).status == "changed"
    o, _ = paid(e)
    catalog.edit(e, 10, "plan", 1, "published", 0)
    assert d.configure(e, 10, 1, "file", "file_3") == 3
    with pytest.raises(Invalid):
        d.configure(e, 10, 1, "license")
    b = bot()
    assert send(e, b, {})
    assert d.resend(e, USER, o.id, "get")
    assert send(e, b, {})
    assert b.send_document.await_args_list[0] == b.send_document.await_args_list[1]
    assert not b.send_document.await_args.kwargs["protect_content"]
    assert b.send_document.await_args.kwargs["document"] == "file_2"
    assert b.send_document.await_args.kwargs["chat_id"] == USER
    b.send_message.assert_not_called()


def test_manual_claim_activation_alert(core):
    e = special(core[0], "manual")
    o, _ = paid(e)
    b = bot()
    assert not send(e, b)
    with pytest.raises(Denied):
        d.resend(e, USER, o.id, "early")
    with e.begin() as c:
        query(
            c,
            "UPDATE manual_tasks SET due_at=:past,alert_after=:past",
            past=clock(c) - timedelta(minutes=1),
        )
    asyncio.run(w.alert_one(e, b))
    assert b.send_message.await_args.kwargs["chat_id"] == 10
    assert w.overdue(e) is None
    for actor in [40, 41]:
        change(e, 10, "grant_operator", actor)
    d.manual(e, 40, o.id)
    assert not d.queue(e, 41, tasks=True)
    assert d.queue(e, 40, tasks=True)[0].assigned_sku == "L30"
    with pytest.raises(Denied):
        d.manual(e, 41, o.id, proof="proof1")
    d.manual(e, 10, o.id, assign=41)
    with pytest.raises(Denied):
        d.manual(e, 40, o.id, proof="proof1")
    d.manual(e, 41, o.id, proof="proof1")
    assert send(e, b, {})
    assert "فعال شد" in b.send_message.await_args.kwargs["text"]
    assert "proof1" not in str(b.send_message.await_args)
    assert d.progress(e, USER, o.id).activated_at
    assert not d.queue(e, 10, tasks=True)


def test_worker_key_versions_checked_before_claim(sale):
    e, o, _ = sale
    for raw in ["1=" + "bb" * 32, "2=" + "aa" * 32]:
        with pytest.raises(ValueError):
            w.keyring(raw, e)
    assert d.progress(e, USER, o.id).status == "ready"
    keys = w.keyring("1=" + (b"X" * 32).hex() + ",2=" + "ad" * 32, e)
    assert send(e, bot(), keys)


def test_tampered_ciphertext_never_sent(sale):
    e, o, _ = sale
    with e.begin() as c:
        query(
            c,
            "UPDATE inventory_items SET ciphertext=(SELECT ciphertext FROM inventory_items WHERE state='available') WHERE state='allocated'",
        )
    b = bot()
    assert send(e, b)
    assert d.progress(e, USER, o.id).status == "failed"
    b.send_message.assert_not_called()
