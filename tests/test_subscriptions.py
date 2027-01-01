"""Lifecycle and reminder acceptance on both database engines, with a fake bot."""

import asyncio
import time
from datetime import datetime, timedelta, timezone

import pytest
from alembic import command
from alembic.config import Config
from test_delivery import bot, send, special
from test_orders import race, scalar, seed
from test_payments import BOT, USER, apply, offer

from store.access import Denied, change
from store.config import Settings
from store.infra.db import database, migrate
from store.modules import catalog, delivery, orders, payments
from store.modules import subscriptions as sub
from store.modules.catalog import Invalid
from store.modules.orders import as_datetime
from store.workers import delivery as worker
from store.workers import reminders

DAY = timedelta(days=1)


def setup(e, kind="license", unit="day", count=30):
    if kind == "license":
        seed(e, ["fake-key-1", "fake-key-2", "fake-key-3", "fake-key-4"])
    else:
        special(e, kind)
    catalog.edit(e, 10, "plan", 1, "published", 0)
    sub.configure(e, 10, 1, unit, count)
    catalog.edit(e, 10, "plan", 1, "published", 1)
    payments.bind(e, BOT, True)
    return e


def buy(e, n):
    o, data = offer(e)
    assert apply(e, n * 10, "checkout", dict(data, query_id=f"query{n}")) == "approve"
    receipt = dict(data, date=int(time.time()), charge=f"charge-{n}")
    assert apply(e, n * 10 + 1, "paid", receipt) == "paid"
    return o, receipt


@pytest.fixture
def shop(core):
    return setup(core[0])


@pytest.mark.parametrize(
    "day,months,expected",
    [
        ("2028-01-31", 1, "2028-02-29"),
        ("2027-01-31", 1, "2027-02-28"),
        ("2028-02-29", 12, "2029-02-28"),
        ("2027-12-31", 4, "2028-04-30"),
    ],
)
def test_calendar(day, months, expected):
    start = datetime.fromisoformat(day + "T14:35:12+00:00")
    assert sub.advance(start, "month", months) == datetime.fromisoformat(
        expected + "T14:35:12+00:00"
    )


def test_opt_in_and_upgrade(url):
    cfg = Settings(env="test", url=url)
    e = database(cfg)
    try:
        alembic = Config()
        alembic.set_main_option("script_location", "migrations_core")
        with e.begin() as c:
            alembic.attributes.update(connection=c, environment="test")
            command.upgrade(alembic, "core005")
        seed(e, ["old-key", "second-key"])
        quote = orders.prepare(e, 99, 1)
        payments.bind(e, BOT, True)
        buy(e, 1)
        migrate(e, cfg)
        migrate(e, cfg)
        assert orders.reserve(e, 99, quote.token).status == "reserved"
        assert send(e, bot())
        assert not sub.listing(e, USER)
        catalog.edit(e, 10, "plan", 1, "published", 0)
        with pytest.raises(Invalid):
            sub.configure(e, 10, 1, "day", 20)
    finally:
        e.dispose()


def test_early_renewal_duplicate_and_stale_offer(shop):
    e = shop
    o, receipt = buy(e, 1)
    assert not sub.listing(e, USER)
    assert orders.prepare(e, USER, 1).order.id == o.id
    assert send(e, bot())
    (s,) = sub.listing(e, USER)
    end = as_datetime(s.ends_at)
    assert s.active and end - as_datetime(s.starts_at) == 30 * DAY
    assert scalar(e, "SELECT count(*) FROM reminders") == 4
    assert apply(e, 12, "paid", receipt) == "duplicate"
    assert delivery.resend(e, USER, o.id, "again")
    assert send(e, bot())
    assert sub.detail(e, USER, s.id).ends_at == s.ends_at
    old = orders.prepare(e, USER, 1)
    o2, _ = buy(e, 2)
    assert o.id != o2.id and send(e, bot())
    assert orders.reserve(e, USER, old.token).status == "changed"
    assert as_datetime(sub.detail(e, USER, s.id).ends_at) == end + 30 * DAY
    assert scalar(e, "SELECT count(*) FROM renewals") == 2
    assert scalar(e, "SELECT count(*) FROM reminders WHERE status='cancelled'") == 4
    assert scalar(e, "SELECT count(*) FROM reminders WHERE status='ready'") == 4
    assert not sub.listing(e, 98)
    assert not sub.order_info(e, 98, o.id)
    with pytest.raises(Denied):
        sub.preference(e, 98, s.id, False)
    with pytest.raises(Denied):
        sub.detail(e, 98, s.id)


def test_late_renewal_month_and_refund(core, monkeypatch):
    e = setup(core[0], unit="month", count=1)
    import calendar

    year = datetime.now(timezone.utc).year + 1
    while not calendar.isleap(year):
        year += 1
    first = datetime(year, 1, 31, 9, tzinfo=timezone.utc)
    monkeypatch.setattr(worker, "clock", lambda c: first)
    buy(e, 1)
    assert send(e, bot())
    (s,) = sub.listing(e, USER)
    assert as_datetime(s.ends_at) == first.replace(month=2, day=29)
    later = first.replace(month=4, day=7)
    monkeypatch.setattr(worker, "clock", lambda c: later)
    monkeypatch.setattr(sub, "clock", lambda c: later)
    assert not sub.detail(e, USER, s.id).active
    _, receipt = buy(e, 2)
    assert send(e, bot())
    current = sub.detail(e, USER, s.id)
    assert as_datetime(current.starts_at) == later
    assert as_datetime(current.ends_at) == later.replace(month=5)
    assert apply(e, 22, "refund", receipt) == "refunded"
    assert sub.detail(e, USER, s.id).ends_at == s.ends_at


def test_refund_earlier_period_and_remove_last(shop):
    e = shop
    _, one = buy(e, 1)
    assert send(e, bot())
    o2, two = buy(e, 2)
    assert send(e, bot())
    assert apply(e, 22, "refund", one) == "refunded"
    (s,) = sub.listing(e, USER)
    assert as_datetime(s.ends_at) == as_datetime(s.starts_at) + 30 * DAY
    assert apply(e, 23, "refund", one) == "duplicate"
    assert apply(e, 24, "refund", two) == "refunded"
    assert not sub.listing(e, USER)
    assert scalar(e, "SELECT count(*) FROM reminders WHERE status='ready'") == 0
    assert orders.detail(e, USER, o2.id).state == "refunded"


def test_manual_starts_at_activation(core):
    e = setup(core[0], "manual")
    o, _ = buy(e, 1)
    change(e, 10, "grant_operator", 40)
    delivery.manual(e, 40, o.id)
    assert not sub.listing(e, USER)
    delivery.manual(e, 40, o.id, proof="ref-20")
    (s,) = sub.listing(e, USER)
    assert s.starts_at == delivery.progress(e, USER, o.id).activated_at
    assert send(e, bot())
    assert scalar(e, "SELECT count(*) FROM renewals") == 1


def test_blocked_or_failed_send_does_not_start(shop):
    e = shop
    o, _ = buy(e, 1)
    assert send(e, bot(), {})
    assert not sub.listing(e, USER)
    assert delivery.resend(e, USER, o.id, "retry")
    assert send(e, bot())
    assert len(sub.listing(e, USER)) == 1


def test_cancel_after_claim_and_return(shop, monkeypatch):
    e = shop
    buy(e, 1)
    assert send(e, bot())
    (s,) = sub.listing(e, USER)
    end = as_datetime(s.ends_at)
    monkeypatch.setattr(reminders, "clock", lambda c: end - 7 * DAY)
    claims = race([lambda: reminders.claim(e) for _ in range(3)])
    (job,) = filter(bool, claims)
    assert reminders.payload(e, BOT, *job)["chat_id"] == USER
    assert reminders.payload(e, BOT + 1, *job) is None
    sub.preference(e, USER, s.id, False)
    assert not reminders.payload(e, BOT, *job)
    reminders.finish(e, *job, "sent")
    assert scalar(e, "SELECT count(*) FROM reminders WHERE status='sent'") == 0
    assert not reminders.claim(e)
    sub.preference(e, USER, s.id, True)
    assert scalar(e, "SELECT count(*) FROM reminders") == 4
    b = bot()
    assert asyncio.run(reminders.send_one(e, b))
    assert b.send_message.await_args.kwargs["chat_id"] == USER
    assert not asyncio.run(reminders.send_one(e, b))
    sub.preference(e, USER, s.id, False)
    sub.preference(e, USER, s.id, True)
    assert not reminders.claim(e)


def test_renewal_invalidates_leased_reminder(shop, monkeypatch):
    e = shop
    buy(e, 1)
    assert send(e, bot())
    (s,) = sub.listing(e, USER)
    monkeypatch.setattr(reminders, "clock", lambda c: as_datetime(s.ends_at) - 7 * DAY)
    old = reminders.claim(e)
    assert old
    buy(e, 2)
    assert send(e, bot())
    assert reminders.payload(e, BOT, *old) is None
    assert not reminders.claim(e)
    sub.preference(e, USER, s.id, False)
    buy(e, 3)
    assert send(e, bot())
    assert not sub.detail(e, USER, s.id).reminders
    assert scalar(e, "SELECT count(*) FROM reminders WHERE status='ready'") == 0


def test_expiry_skips_obsolete_jobs(shop, monkeypatch):
    e = shop
    buy(e, 1)
    b = bot()
    assert send(e, b)
    (s,) = sub.listing(e, USER)
    monkeypatch.setattr(reminders, "clock", lambda c: as_datetime(s.ends_at))
    for _ in range(4):
        assert asyncio.run(reminders.send_one(e, b))
    assert b.send_message.await_count == 2
    assert "به پایان رسید" in b.send_message.await_args.kwargs["text"]
    assert not reminders.claim(e)


def test_owner_only_and_snapshot(core):
    e = seed(core[0], ["key"])
    quote = orders.prepare(e, USER, 1)
    with pytest.raises(Invalid):
        sub.configure(e, 10, 1, "day", 4)
    catalog.edit(e, 10, "plan", 1, "published", 0)
    change(e, 10, "grant_admin", 55)
    with pytest.raises(Denied):
        sub.configure(e, 55, 1, "day", 4)
    sub.configure(e, 10, 1, "day", 4)
    catalog.edit(e, 10, "plan", 1, "published", 1)
    assert orders.reserve(e, USER, quote.token).status == "changed"


def test_short_plan_no_immediate_reminder_and_retry(core, monkeypatch):
    e = setup(core[0], count=3)
    buy(e, 1)
    b = bot()
    assert send(e, b)
    (s,) = sub.listing(e, USER)
    assert scalar(e, "SELECT count(*) FROM reminders") == 2
    assert not reminders.claim(e)
    now = as_datetime(s.ends_at) - DAY
    monkeypatch.setattr(reminders, "clock", lambda c: now)
    b.send_message.side_effect = TimeoutError()
    assert asyncio.run(reminders.send_one(e, b))
    assert not reminders.claim(e)
    now += timedelta(seconds=31)
    b.send_message.side_effect = None
    assert asyncio.run(reminders.send_one(e, b))
    assert (
        scalar(e, "SELECT count(*) FROM reminders WHERE status='sent' AND attempts=2")
        == 1
    )
    assert not reminders.claim(e)


def test_lost_worker_cannot_ack_reclaimed_notice(shop, monkeypatch):
    e = shop
    buy(e, 1)
    assert send(e, bot())
    (s,) = sub.listing(e, USER)
    now = as_datetime(s.ends_at) - 7 * DAY
    monkeypatch.setattr(reminders, "clock", lambda c: now)
    first = reminders.claim(e)
    now += timedelta(seconds=91)
    next_job = reminders.claim(e)
    assert next_job[1] != first[1]
    reminders.finish(e, *first, "sent")
    assert reminders.payload(e, BOT, *first) is None
    assert reminders.payload(e, BOT, *next_job)["chat_id"] == USER
    reminders.finish(e, *next_job, "sent")
    assert scalar(e, "SELECT count(*) FROM reminders WHERE status='sent'") == 1
