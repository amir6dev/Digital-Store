"""Core reservation acceptance tests, run identically on SQLite and PostgreSQL."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import event, text

from store.access import Denied, change
from store.config import Settings
from store.infra.db import check_schema, database, migrate
from store.modules import catalog as cat
from store.modules import inventory as inv
from store.modules import orders


def seed(e, lines):
    change(e, 10, "bootstrap", 10)
    cat.create(e, 10, "category", "Tools")
    cat.create(e, 10, "product", 1, "Editor", "One device")
    cat.create(e, 10, "plan", 1, "L30", "Month", 30, 90, 1)
    cat.create(e, 10, "supplier", "Vendor")
    vault = inv.Vault(b"X" * 32, b"Y" * 32, 1)
    batch = inv.stage(e, 10, vault, 1, 1, "INV", "1.25", "USD", lines, fmt="csv")
    inv.decide(e, 10, batch, True)
    cat.edit(e, 10, "plan", 1, "published", 1)
    return e


@pytest.fixture
def shop(core):
    return seed(core[0], ["secret1", "secret2"])


def scalar(e, sql):
    with e.connect() as c:
        return c.scalar(text(sql))


def reserve(e, user):
    return orders.reserve(e, user, orders.prepare(e, user, 1).token).order


def race(calls):
    gate = Barrier(len(calls))

    def run(f):
        gate.wait(timeout=10)
        return f()

    with ThreadPoolExecutor(len(calls)) as pool:
        return list(pool.map(run, calls))


def test_twenty_buyers_one_code(core):
    e = seed(core[0], ["only"])
    tokens = {i: orders.prepare(e, i, 1).token for i in range(100, 120)}
    results = race([lambda i=i: orders.reserve(e, i, tokens[i]) for i in tokens])
    assert [r.status for r in results].count("reserved") == 1
    assert [r.status for r in results].count("sold_out") == 19
    assert scalar(e, "SELECT count(*) FROM orders") == 1
    assert scalar(e, "SELECT count(*) FROM allocations WHERE released_at IS NULL") == 1
    assert (
        scalar(e, "SELECT count(*) FROM inventory_movements WHERE action='reserve'")
        == 1
    )
    assert scalar(e, "SELECT count(*) FROM order_events") == 1
    winner = next(r.order for r in results if r.order)
    assert orders.as_datetime(winner.expires_at) - orders.as_datetime(
        winner.created_at
    ) == timedelta(minutes=10)
    for i, r in zip(tokens, results):
        assert orders.reserve(e, i, tokens[i]) == r


def test_repeated_confirmation_and_cancellation(shop):
    token = orders.prepare(shop, 20, 1).token
    other = orders.prepare(shop, 20, 1).token
    results = race(
        [lambda: orders.reserve(shop, 20, token)] * 5
        + [lambda: orders.reserve(shop, 20, other)]
    )
    assert len({r.order.id for r in results}) == 1
    order = results[0].order
    assert orders.prepare(shop, 20, 1).order == order
    assert orders.reserve(shop, 21, token).status == "stale"
    assert not orders.history(shop, 21)
    for f in (orders.detail, orders.cancel):
        with pytest.raises(Denied):
            f(shop, 21, order.id)
    with pytest.raises(cat.Invalid):
        inv.quarantine(shop, 10, 1, True, "quality")
    assert orders.cancel(shop, 20, order.id).state == "cancelled"
    assert orders.cancel(shop, 20, order.id).state == "cancelled"
    for old in (token, other):
        assert orders.reserve(shop, 20, old).order.state == "cancelled"
    assert scalar(shop, "SELECT count(*) FROM orders") == 1
    assert scalar(shop, "SELECT count(*) FROM order_events") == 2
    assert (
        scalar(shop, "SELECT count(*) FROM inventory_items WHERE state='available'")
        == 2
    )
    assert reserve(shop, 20).id != order.id


def test_snapshot_and_fresh_consent(shop):
    order = reserve(shop, 21)
    old = orders.prepare(shop, 22, 1)
    cat.reprice(shop, 10, 1, 120, 1)
    assert orders.reserve(shop, 22, old.token).status == "changed"
    fresh = orders.prepare(shop, 22, 1)
    cat.edit(shop, 10, "product", 1, "description", "New terms")
    assert orders.reserve(shop, 22, fresh.token).status == "changed"
    assert orders.detail(shop, 21, order.id) == order
    assert (
        order.stars == 90
        and order.price_version == 1
        and order.description == "One device"
    )
    assert order.sku == "L30" and order.duration_days == 30 and order.currency == "XTR"
    assert order.terms_version == 1 and order.delivery == "license"
    updated = reserve(shop, 22)
    assert (
        updated.stars == 120
        and updated.price_version == 2
        and updated.description == "New terms"
    )
    assert scalar(shop, "SELECT count(*) FROM orders") == 2


def test_visibility_and_quarantine_rechecked(shop):
    quote = orders.prepare(shop, 22, 1)
    cat.edit(shop, 10, "plan", 1, "published", 0)
    assert orders.reserve(shop, 22, quote.token).status == "unavailable"
    cat.edit(shop, 10, "plan", 1, "published", 1)
    new = orders.prepare(shop, 22, 1)
    for i in [1, 2]:
        inv.quarantine(shop, 10, i, True, "quality")
    assert orders.reserve(shop, 22, new.token).status == "sold_out"
    inv.quarantine(shop, 10, 1, False, "reviewed")
    assert orders.reserve(shop, 22, new.token).status == "sold_out"
    assert scalar(shop, "SELECT count(*) FROM orders") == 0


def test_expiry_restart_and_pending_payment(shop, monkeypatch):
    a = reserve(shop, 20)
    b = reserve(shop, 21)
    with shop.begin() as c:
        c.execute(
            text("UPDATE orders SET state='payment_pending' WHERE id=:i"), {"i": b.id}
        )
    shop.dispose()
    monkeypatch.setattr(
        orders,
        "clock",
        lambda c: orders.as_datetime(b.expires_at) + timedelta(seconds=1),
    )
    counts = race([lambda: orders.expire_due(shop)] * 3)
    assert sum(counts) == 1
    assert orders.cancel(shop, 20, a.id).state == "expired"
    assert orders.cancel(shop, 21, b.id).state == "payment_pending"
    assert orders.prepare(shop, 21, 1).order.id == b.id
    assert (
        scalar(shop, "SELECT count(*) FROM inventory_items WHERE state='available'")
        == 1
    )
    assert (
        scalar(shop, "SELECT count(*) FROM inventory_movements WHERE action='expire'")
        == 1
    )
    assert (
        scalar(shop, "SELECT count(*) FROM allocations WHERE released_at IS NULL") == 1
    )


def test_expiry_boundary_and_abandoned_quote(shop, monkeypatch):
    a = reserve(shop, 20)
    q = orders.prepare(shop, 21, 1)
    monkeypatch.setattr(orders, "clock", lambda c: orders.as_datetime(a.expires_at))
    assert orders.cancel(shop, 20, a.id).state == "expired"
    monkeypatch.setattr(
        orders, "clock", lambda c: orders.as_datetime(a.expires_at) + timedelta(days=1)
    )
    orders.expire_due(shop)
    assert orders.reserve(shop, 21, q.token).status == "stale"
    assert scalar(shop, "SELECT count(*) FROM orders") == 1


def test_rollback_all_writes(shop):
    key = orders.prepare(shop, 22, 1).token

    def fail(conn, cursor, stmt, params, ctx, many):
        if "INSERT INTO order_events" in stmt:
            raise RuntimeError("interrupt")

    event.listen(shop, "before_cursor_execute", fail)
    try:
        with pytest.raises(RuntimeError, match="interrupt"):
            orders.reserve(shop, 22, key)
    finally:
        event.remove(shop, "before_cursor_execute", fail)
    for table in ("orders", "order_items", "allocations", "order_events"):
        assert scalar(shop, f"SELECT count(*) FROM {table}") == 0
    assert scalar(shop, "SELECT count(*) FROM inventory_movements") == 2
    assert (
        scalar(shop, "SELECT count(*) FROM inventory_items WHERE state='available'")
        == 2
    )
    assert orders.reserve(shop, 22, key).status == "reserved"


def test_fefo_and_configured_deadline(core):
    e = core[0].execution_options(reservation_minutes=1440)

    def line(days):
        return f"key{days}," + str(cat.today() + timedelta(days=days))

    seed(e, ["never", line(1), line(3), line(2)])
    with e.connect() as c:
        assert cat.plans(c)[0].qty == 3
    a = reserve(e, 55)
    assert orders.as_datetime(a.expires_at) - orders.as_datetime(
        a.created_at
    ) == timedelta(days=1)
    assert scalar(e, "SELECT item_id FROM allocations") == 4


def test_existing_core002_stock_upgrade(url):
    cfg = Settings(env="test", url=url)
    engine = database(cfg)
    try:
        alembic = Config()
        alembic.set_main_option("script_location", "migrations_core")
        with engine.begin() as c:
            alembic.attributes.update(connection=c, environment="test")
            command.upgrade(alembic, "core002")
        seed(engine, ["secretA", "secretB"])
        inv.quarantine(engine, 10, 1, True, "quality")
        with engine.connect() as c:
            old = c.execute(text("SELECT * FROM inventory_items ORDER BY id")).all()
        migrate(engine, cfg)
        migrate(engine, cfg)
        with engine.connect() as c:
            check_schema(c, cfg)
            assert (
                old
                == c.execute(text("SELECT * FROM inventory_items ORDER BY id")).all()
            )
            assert c.scalar(text("SELECT count(*) FROM inventory_movements")) == 3
        assert reserve(engine, 21).stars == 90
        assert scalar(engine, "SELECT item_id FROM allocations") == 2
    finally:
        engine.dispose()


def test_private_reservation_ui_and_admin_stock(shop):
    from store.catalog_ui import render, screen

    def button(user, route):
        title, markup = screen(shop, user, route)
        assert "secret" not in repr((title, markup))
        buttons = [row[0].callback_data for row in markup.inline_keyboard]
        assert all(len(key.encode()) <= 64 for key in buttons)
        return title, buttons

    quote, actions = button(30, "review:1")
    assert "90 ⭐" in quote and "10 دقیقه" in quote
    token = actions[0]
    assert "معتبر نیست" in button(31, token)[0]
    cat.reprice(shop, 10, 1, 125, 1)
    changed, retry = button(30, token)
    assert "تغییر" in changed
    quote, actions = button(30, retry[0])
    assert "125 ⭐" in quote
    title, links = button(30, actions[0])
    assert button(30, "home")[1][0] == links[0]
    assert "پایان رزرو" in title and "125 ⭐" in title
    assert "سفارش فعال" in button(30, "review:1")[0]
    assert "1 عدد" in button(30, "show:1")[0]
    assert "رزرو شده" in render(shop, 10, "units:1")[1][0][0]
    assert "در رزرو مشتری" in button(10, "unit:1")[0]
    assert "hold:1" not in button(10, "unit:1")[1]
    assert "دسترسی ندارید" in button(31, links[1])[0]
    assert "دسترسی ندارید" in button(31, links[0])[0]
    cat.edit(shop, 10, "plan", 1, "published", 0)
    assert "orders" in button(30, "home")[1]
    assert render(shop, 30, message="/orders")[1][0][1] == links[0]
    assert title == button(30, links[0])[0]
    assert "لغو شده" in button(30, links[1])[0]
    assert "لغو شده" in button(30, actions[0])[0]


def test_dispatcher_order_callbacks(shop):
    import asyncio
    from unittest.mock import AsyncMock

    from aiogram import Bot
    from aiogram.types import Update

    from store.main import dispatcher

    async def simulate():
        dp = dispatcher(Settings(env="test", url="sqlite:///unused.db"), shop)
        user = {"id": 37, "is_bot": False, "first_name": "Demo"}
        msg = {
            "date": 1760000000,
            "message_id": 12,
            "chat": {"type": "private", "id": 37},
            "text": "Demo",
            "from": user,
        }
        async with Bot("123456:offline_test") as bot:
            send = AsyncMock(return_value=True)
            bot.session.make_request = send

            async def click(i, key):
                payload = {
                    "id": str(i),
                    "message": msg,
                    "from": user,
                    "chat_instance": "test",
                    "data": key,
                }
                await dp.feed_update(
                    bot,
                    Update.model_validate({"update_id": i, "callback_query": payload}),
                )
                return send.await_args.args[1]

            quote = await click(1, "review:1")
            confirm = quote.reply_markup.inline_keyboard[0][0].callback_data
            order = await click(2, confirm)
            assert "رزرو شده" in order.text
            assert (await click(3, confirm)).text == order.text
            cancel = order.reply_markup.inline_keyboard[1][0].callback_data
            assert "لغو شده" in (await click(4, cancel)).text
            assert "سفارش‌های من" in (await click(5, "orders")).text
            assert "secret" not in repr(send.await_args_list)

    asyncio.run(simulate())


def test_background_expiry(shop, monkeypatch):
    import asyncio

    from store.workers import expiry

    order = reserve(shop, 26)
    monkeypatch.setattr(orders, "clock", lambda c: orders.as_datetime(order.expires_at))

    async def simulate():
        stop = asyncio.Event()
        task = asyncio.create_task(expiry.run(shop, stop, interval=0.02))
        try:
            async with asyncio.timeout(5):
                while scalar(shop, "SELECT state FROM orders") != "expired":
                    await asyncio.sleep(0.02)
        finally:
            stop.set()
            await task

    asyncio.run(simulate())
    assert scalar(shop, "SELECT count(*) FROM order_events WHERE event='expired'") == 1


def test_order_history_page_boundaries(shop):
    from store.catalog_ui import render

    for _ in range(11):
        o = reserve(shop, 35)
        orders.cancel(shop, 35, o.id)
    first = render(shop, 35, "orders")[1]
    second = render(shop, 35, "orders:1")[1]
    assert first[0][1] == f"order:{o.id}"
    assert ("صفحه بعد", "orders:1") in first
    assert second[0][1] == "order:1" and ("صفحه قبل", "orders:0") in second


def test_row_lock_skips_busy_first_item(shop):
    if shop.dialect.name == "postgresql":
        q = orders.prepare(shop, 41, 1)
        with shop.begin() as locker:
            locker.execute(text("SELECT id FROM inventory_items WHERE id=1 FOR UPDATE"))
            with ThreadPoolExecutor(1) as pool:
                future = pool.submit(orders.reserve, shop, 41, q.token)
                try:
                    assert future.result(timeout=5).status == "reserved"
                finally:
                    locker.rollback()
        assert scalar(shop, "SELECT item_id FROM allocations") == 2
    else:
        inv.quarantine(shop, 10, 1, True, "quality")
        reserve(shop, 41)
        assert scalar(shop, "SELECT item_id FROM allocations") == 2


def test_inactive_member_cannot_confirm(shop):
    q = orders.prepare(shop, 45, 1)
    with shop.begin() as c:
        c.execute(
            text(
                "UPDATE memberships SET active=false WHERE user_id=(SELECT id FROM users WHERE telegram_id=45)"
            )
        )
    with pytest.raises(Denied):
        orders.reserve(shop, 45, q.token)
    assert scalar(shop, "SELECT count(*) FROM orders") == 0


def test_cancel_races_expiry_exactly_once(shop, monkeypatch):
    item = reserve(shop, 100)
    monkeypatch.setattr(orders, "clock", lambda c: orders.as_datetime(item.expires_at))
    race([lambda: orders.cancel(shop, 100, item.id), lambda: orders.expire_due(shop)])
    assert orders.detail(shop, 100, item.id).state == "expired"
    assert scalar(shop, "SELECT count(*) FROM order_events") == 2
    assert (
        scalar(shop, "SELECT count(*) FROM inventory_movements WHERE action='expire'")
        == 1
    )
    assert (
        scalar(shop, "SELECT count(*) FROM allocations WHERE released_at IS NULL") == 0
    )


def test_stock_reallocated_without_replaying_old_button(shop):
    token = orders.prepare(shop, 100, 1).token
    first = orders.reserve(shop, 100, token).order
    orders.cancel(shop, 100, first.id)
    second = reserve(shop, 101)
    assert scalar(shop, "SELECT count(DISTINCT item_id) FROM allocations") == 1
    assert orders.reserve(shop, 100, token).order.state == "cancelled"
    assert orders.cancel(shop, 100, first.id).state == "cancelled"
    assert orders.detail(shop, 101, second.id).state == "reserved"
    assert (
        scalar(shop, "SELECT count(*) FROM allocations WHERE released_at IS NULL") == 1
    )


def test_no_silent_repricing_same_amount(shop):
    q = orders.prepare(shop, 111, 1)
    cat.reprice(shop, 10, 1, 125, 1)
    cat.reprice(shop, 10, 1, 90, 2)
    assert orders.reserve(shop, 111, q.token).status == "changed"
    assert scalar(shop, "SELECT count(*) FROM orders") == 0
    assert reserve(shop, 111).price_version == 3


def test_invalid_duration_rejected(monkeypatch):
    monkeypatch.setenv("APP_ENV", "test")
    monkeypatch.setenv("DATABASE_URL", "sqlite:///unused.db")
    for value in ("0", "1441", "-1", "unknown"):
        monkeypatch.setenv("RESERVATION_MINUTES", value)
        with pytest.raises(ValueError):
            Settings.load("check")
