"""Authenticated payment events with synthetic data, no live Telegram calls."""

import time
from datetime import timedelta

import pytest
from sqlalchemy import event, text
from test_orders import race, reserve, scalar, seed

from store.access import Denied, change
from store.modules import inventory, orders
from store.modules import payments as pay
from store.modules.catalog import Invalid

BOT = 123456
USER = 30


@pytest.fixture
def shop(core):
    e = seed(core[0], ["internal-code", "internal-code-2"])
    pay.bind(e, BOT, True)
    return e


def offer(e):
    o = reserve(e, USER)
    assert pay.invoice(e, BOT, USER, o.id)
    with e.begin() as c:
        spec = pay.invoice_data(c, o.id, BOT)
    return o, dict(payload=spec["payload"], payer=USER, currency="XTR", amount=90)


def apply(e, n, kind, data):
    pay.record(e, BOT, n, kind, data)
    return pay.process(e, BOT, n)


def approve(e):
    o, data = offer(e)
    assert apply(e, 1, "checkout", dict(data, query_id="safe-id")) == "approve"
    return o, dict(data, charge="charge1", date=int(time.time()))


def test_private_invoice_and_checkout(shop):
    o, data = offer(shop)
    assert not pay.invoice(shop, BOT, USER, o.id)
    with pytest.raises(Denied):
        pay.invoice(shop, BOT, 99, o.id)
    with pytest.raises(RuntimeError):
        pay.bind(shop, BOT + 1, True)
    with pytest.raises(RuntimeError):
        pay.bind(shop, BOT, False)
    with shop.begin() as c:
        args = pay.invoice_data(c, o.id, BOT)
    assert args["chat_id"] == USER and args["prices"] == [
        dict(label="Month", amount=90)
    ]
    assert args["start_parameter"] and "internal-code" not in repr(args)
    assert args["currency"] == "XTR" and 32 <= len(data["payload"]) <= 128
    q = dict(data, query_id="a")
    for n, bad in enumerate(
        [{"payer": 42}, {"currency": "USD"}, {"amount": 89}, {"payload": "unknown"}], 1
    ):
        assert apply(shop, n, "checkout", q | bad) == "reject"
    assert apply(shop, 10, "checkout", q) == "approve"
    assert apply(shop, 10, "checkout", q) == "approve"
    assert apply(shop, 11, "checkout", q | {"query_id": "different"}) == "reject"
    with pytest.raises(Invalid):
        apply(shop, 10, "checkout", q | {"amount": 1})
    assert orders.cancel(shop, USER, o.id).state == "payment_pending"
    assert scalar(shop, "SELECT count(*) FROM ledger_entries") == 0


def test_duplicate_receipts_and_second_payment(shop):
    o, data = approve(shop)
    results = race([lambda n=n: apply(shop, n, "paid", data) for n in range(10, 15)])
    assert results.count("paid") == 1 and results.count("duplicate") == 4
    assert apply(shop, 20, "paid", dict(data, charge="different")) == "review"
    assert apply(shop, 21, "paid", dict(data, amount=1)) == "conflict"
    assert scalar(shop, "select count(*) from payments") == 2
    assert scalar(shop, "select count(*) from ledger_entries") == 2
    assert (
        scalar(shop, "select count(*) from inventory_items where state='allocated'")
        == 1
    )
    assert scalar(shop, "select count(*) from outbox where kind='deliver'") == 1
    assert orders.detail(shop, USER, o.id).state == "paid"
    with pytest.raises(Invalid):
        inventory.quarantine(shop, 10, 1, True, "quality")


@pytest.mark.parametrize(
    "bad",
    [dict(payer=77), dict(amount=1), dict(currency="USD"), dict(payload="missing")],
)
def test_mismatched_receipt_is_preserved(shop, bad):
    o, data = approve(shop)
    assert apply(shop, 2, "paid", data | bad) == "review"
    assert scalar(shop, "SELECT credit FROM ledger_entries") == "suspense"
    assert scalar(shop, "SELECT count(*) FROM outbox WHERE kind='deliver'") == 0
    assert orders.detail(shop, USER, o.id).state != "paid"


def test_late_payment_after_reallocation(shop):
    o, data = offer(shop)
    orders.cancel(shop, USER, o.id)
    other = reserve(shop, 31)
    assert apply(shop, 1, "checkout", dict(data, query_id="late")) == "reject"
    assert (
        apply(shop, 2, "paid", dict(data, charge="late", date=int(time.time())))
        == "review"
    )
    assert orders.detail(shop, 31, other.id).state == "reserved"
    assert scalar(shop, "SELECT count(*) FROM outbox WHERE kind='deliver'") == 0


def test_approved_delayed_receipt(shop, monkeypatch):
    o, data = approve(shop)
    now = orders.as_datetime(o.expires_at) + timedelta(seconds=5)
    monkeypatch.setattr(orders, "clock", lambda c: now)
    monkeypatch.setattr(pay, "clock", lambda c: now)
    assert orders.expire_due(shop) == 0
    assert apply(shop, 2, "paid", data) == "paid"


def test_crash_recovers_from_inbox(shop):
    o, data = approve(shop)
    pay.record(shop, BOT, 2, "paid", data)

    def fail(conn, cursor, stmt, params, ctx, many):
        if "INSERT INTO outbox" in stmt:
            raise RuntimeError("interrupted")

    event.listen(shop, "before_cursor_execute", fail)
    try:
        with pytest.raises(RuntimeError, match="interrupted"):
            pay.process(shop, BOT, 2)
    finally:
        event.remove(shop, "before_cursor_execute", fail)
    assert scalar(shop, "SELECT count(*) FROM payments") == 0
    assert scalar(shop, "SELECT count(*) FROM ledger_entries") == 0
    assert orders.detail(shop, USER, o.id).state == "payment_pending"
    shop.dispose()
    assert pay.process(shop, BOT, 2) == "paid"
    assert pay.process(shop, BOT, 2) == "paid"
    assert scalar(shop, "SELECT count(*) FROM payments") == 1


def test_finance_confirmation_and_reverse_journal(shop):
    o, data = approve(shop)
    apply(shop, 2, "paid", data)
    pid = scalar(shop, "SELECT id FROM payments")
    change(shop, 10, "grant_admin", 33)
    with pytest.raises(Denied):
        pay.draft_refund(shop, 33, pid, "test")
    change(shop, 10, "grant_finance", 44)
    _, token = pay.draft_refund(shop, 44, pid, "request")
    with pytest.raises(Invalid):
        pay.confirm_refund(shop, 10, token)
    change(shop, 10, "revoke_finance", 44)
    with pytest.raises(Denied):
        pay.confirm_refund(shop, 44, token)
    _, token = pay.draft_refund(shop, 10, pid, "request")
    pay.confirm_refund(shop, 10, token)
    with pytest.raises(Invalid):
        pay.confirm_refund(shop, 10, token)
    assert scalar(shop, "SELECT status FROM outbox WHERE kind='deliver'") == "blocked"
    assert apply(shop, 4, "refund", data) == "refunded"
    assert apply(shop, 5, "refund", data) == "duplicate"
    assert orders.detail(shop, USER, o.id).state == "refunded"
    assert scalar(shop, "SELECT count(*) FROM ledger_entries") == 2
    assert (
        scalar(
            shop,
            "SELECT sum(case when debit='telegram' then amount else -amount end) FROM ledger_entries",
        )
        == 0
    )
    assert scalar(shop, "SELECT count(*) FROM outbox WHERE kind='notify'") == 1
    assert scalar(shop, "SELECT state FROM inventory_items WHERE id=1") == "allocated"


def queued_refund(shop):
    o, data = approve(shop)
    apply(shop, 2, "paid", data)
    pid = scalar(shop, "SELECT id FROM payments")
    _, token = pay.draft_refund(shop, 10, pid, "buyer request")
    pay.confirm_refund(shop, 10, token)
    return o, data


def fake_bot():
    from unittest.mock import AsyncMock

    bot = AsyncMock()
    bot.id = BOT
    return bot


def test_invoice_worker(shop):
    import asyncio

    from store.workers.billing import send_one

    o, _ = offer(shop)
    bot = fake_bot()
    assert asyncio.run(send_one(shop, bot))
    assert not asyncio.run(send_one(shop, bot))
    bot.send_invoice.assert_awaited_once()
    assert bot.send_invoice.await_args.kwargs["chat_id"] == USER
    assert orders.detail(shop, USER, o.id).state == "reserved"


def test_api_confirmation_refunds_once(shop):
    import asyncio

    from store.workers.billing import send_one

    o, data = queued_refund(shop)
    bot = fake_bot()
    bot.refund_star_payment.return_value = True
    for _ in range(5):
        asyncio.run(send_one(shop, bot))
    bot.refund_star_payment.assert_awaited_once_with(
        user_id=USER, telegram_payment_charge_id="charge1"
    )
    bot.send_message.assert_awaited_once()
    assert apply(shop, 3, "refund", data) == "duplicate"
    assert scalar(shop, "SELECT count(*) FROM ledger_entries") == 2
    assert orders.detail(shop, USER, o.id).state == "refunded"


def test_timeout_never_retries_refund_and_daily_report(shop):
    import asyncio
    from datetime import datetime, timezone

    from aiogram.types import StarAmount, StarTransactions

    from store.modules.reconciliation import reconcile
    from store.workers.billing import send_one

    o, data = queued_refund(shop)
    bot = fake_bot()
    bot.refund_star_payment.side_effect = TimeoutError
    for _ in range(5):
        asyncio.run(send_one(shop, bot))
    bot.refund_star_payment.assert_awaited_once()
    assert scalar(shop, "SELECT state FROM refunds") == "unknown"
    assert scalar(shop, "SELECT count(*) FROM ledger_entries") == 1
    assert scalar(shop, "SELECT status FROM outbox WHERE kind='deliver'") == "blocked"
    partner = dict(
        type="user",
        transaction_type="invoice_payment",
        user={"id": USER, "is_bot": False, "first_name": "Demo"},
        invoice_payload=data["payload"],
    )
    item = dict(id=data["charge"], date=data["date"], amount=90)
    bot.get_star_transactions.return_value = StarTransactions(
        transactions=[dict(item, source=partner), dict(item, receiver=partner)]
    )
    bot.get_my_star_balance.return_value = StarAmount(amount=0)
    day = datetime.fromtimestamp(data["date"], timezone.utc).date()
    report = asyncio.run(reconcile(shop, bot, day))
    assert report["received"] == report["refunded"] == 90
    assert (
        report["balance_difference_nano"] == report["net"] == 0 and not report["issues"]
    )
    assert scalar(shop, "SELECT state FROM refunds") == "confirmed"
    assert scalar(shop, "SELECT count(*) FROM ledger_entries") == 2
    assert orders.detail(shop, USER, o.id).state == "refunded"
    assert asyncio.run(reconcile(shop, bot, day)) == report
    assert scalar(shop, "SELECT count(*) FROM daily_reports") == 1


def test_worker_death_after_claim_is_not_a_retry(shop):
    from store.workers.billing import claim

    queued_refund(shop)
    assert claim(shop, BOT) == ()
    job, _, _ = claim(shop, BOT)
    assert job.kind == "refund"
    with shop.begin() as c:
        c.execute(
            text("UPDATE outbox SET available_at='2001-01-01' WHERE kind='refund'")
        )
    assert claim(shop, BOT) == ()
    assert claim(shop, BOT) is None
    assert scalar(shop, "SELECT state FROM refunds") == "unknown"


def test_refund_received_first(shop):
    o, data = approve(shop)
    assert apply(shop, 2, "refund", data) == "unmatched_refund"
    assert apply(shop, 3, "paid", data) == "paid"
    assert orders.detail(shop, USER, o.id).state == "refunded"
    assert (
        scalar(
            shop, "SELECT count(*) FROM outbox WHERE kind='deliver' AND status='ready'"
        )
        == 0
    )
    assert scalar(shop, "SELECT count(*) FROM ledger_entries") == 2
    assert apply(shop, 4, "refund", data) == "duplicate"


def test_external_refund_wrong_payer_and_review_quarantine(shop):
    o, data = approve(shop)
    bad = dict(data, amount=80)
    assert apply(shop, 2, "paid", bad) == "review"
    assert apply(shop, 3, "refund", dict(bad, payer=97)) == "conflict"
    assert orders.detail(shop, USER, o.id).state == "review"
    assert apply(shop, 4, "refund", bad) == "refunded"
    assert scalar(shop, "SELECT state FROM inventory_items WHERE id=1") == "quarantined"
    assert (
        scalar(shop, "SELECT count(*) FROM allocations WHERE released_at IS NULL") == 0
    )


def test_core003_upgrade_with_active_reservation(url):
    from alembic import command
    from alembic.config import Config

    from store.config import Settings
    from store.infra.db import database, migrate

    cfg = Settings(env="test", url=url)
    engine = database(cfg)
    try:
        alembic = Config()
        alembic.set_main_option("script_location", "migrations_core")
        with engine.begin() as c:
            alembic.attributes.update(connection=c, environment="test")
            command.upgrade(alembic, "core003")
        seed(engine, ["preupgrade"])
        order = reserve(engine, USER)
        migrate(engine, cfg)
        migrate(engine, cfg)
        assert orders.detail(engine, USER, order.id) == order
        assert scalar(engine, "SELECT count(*) FROM inventory_movements") == 2
        pay.bind(engine, BOT, True)
        assert pay.invoice(engine, BOT, USER, order.id)
        assert orders.cancel(engine, USER, order.id).state == "cancelled"
        assert reserve(engine, USER).id != order.id
    finally:
        engine.dispose()


def test_daily_discrepancies_and_pagination(shop):
    import asyncio
    from datetime import datetime, timezone

    from aiogram.types import StarAmount, StarTransactions

    from store.modules.reconciliation import reconcile

    _, data = approve(shop)
    apply(shop, 2, "paid", data)
    bot = fake_bot()
    partner = dict(
        type="user",
        transaction_type="invoice_payment",
        user={"id": USER, "is_bot": False, "first_name": "Demo"},
    )
    item = dict(id=data["charge"], date=data["date"], amount=91)
    page = [dict(item, source=partner, id=f"other{i}") for i in range(100)]
    bot.get_star_transactions.side_effect = [
        StarTransactions(transactions=page),
        StarTransactions(transactions=[dict(item, source=partner)]),
    ]
    bot.get_my_star_balance.return_value = StarAmount(amount=90, nanostar_amount=25)
    day = datetime.fromtimestamp(data["date"], timezone.utc).date()
    report = asyncio.run(reconcile(shop, bot, day))
    assert len(report["issues"]) == 101
    assert [data["charge"], "receipt", "mismatch"] in report["issues"]
    assert report["balance_difference_nano"] == 25
    assert bot.get_star_transactions.await_args.kwargs["offset"] == 100


def test_reconciliation_details_are_private(shop):
    import json

    from store.billing_ui import dashboard, discrepancies
    from store.modules.catalog import clock, query

    current = approve(shop)[1]
    apply(shop, 2, "paid", current)
    with shop.begin() as c:
        report = dict(
            day="2026-12-30",
            received=90,
            refunded=0,
            net=90,
            issues=[["charge1", "receipt", "local_only"]],
            duplicates=0,
            unrelated=0,
            balance_difference_nano=0,
        )
        query(
            c,
            "INSERT INTO daily_reports(day,result,checked_at) VALUES(:day,:result,:now)",
            day=clock(c).date(),
            result=json.dumps(report),
            now=clock(c),
        )
    with pytest.raises(Denied):
        discrepancies(shop, USER, 0)
    assert ("جزئیات مغایرت‌ها", "issues:0") in dashboard(shop, 10, 0)[1]
    assert "پرداخت #1" in discrepancies(shop, 10, 0)[0]


def test_hidden_variant_prevents_new_checkout(shop):
    from store.modules import catalog

    _, data = offer(shop)
    catalog.edit(shop, 10, "plan", 1, "published", 0)
    assert apply(shop, 1, "checkout", dict(data, query_id="closed")) == "reject"


def test_repeated_invoice_worker_failure_is_bounded(shop):
    import asyncio

    from store.workers.billing import send_one

    offer(shop)
    bot = fake_bot()
    bot.send_invoice.side_effect = TimeoutError()
    for _ in range(7):
        asyncio.run(send_one(shop, bot))
        with shop.begin() as c:
            c.execute(text("UPDATE outbox SET available_at='2001-01-01'"))
    assert bot.send_invoice.await_count == 5
    assert scalar(shop, "SELECT status FROM outbox") == "failed"
