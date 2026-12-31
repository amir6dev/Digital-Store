"""Authenticated payment events with synthetic data, no live Telegram calls."""

import time
from datetime import timedelta

import pytest
from sqlalchemy import event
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
