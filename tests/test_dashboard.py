"""Private Telegram screens, report boundaries and exact cost arithmetic."""

import pytest
from test_delivery import bot, send
from test_orders import scalar, seed
from test_payments import BOT, USER, apply
from test_subscriptions import buy, setup
from test_webhook import OPTIONS

from store.access import Denied, change
from store.config import Settings
from store.main import build_view
from store.modules import catalog, dashboard, inventory, payments
from store.modules import subscriptions as sub


def view_for(core):
    e, cfg = core
    return build_view(
        Settings(env="test", url=cfg.url, **OPTIONS),
        e.execution_options(stars_mode="test"),
    )


def buttons(kb):
    return [b.callback_data for row in kb.inline_keyboard for b in row]


def test_customer_renewal_uses_new_price_and_own_order(core):
    e = setup(core[0])
    view = view_for(core)
    assert "subscriptions" in buttons(view(USER, "home")[1])
    assert "اشتراک 30 روز" in view(USER, "show:1")[0]
    o, _ = buy(e, 1)
    assert send(e, bot())
    title, kb = view(USER, message="/subscriptions")
    sid = buttons(kb)[0]
    assert sid == "sub:1" and "فعال" in str(kb)
    assert sid in buttons(view(USER, f"order:{o.id}")[1])
    assert "پایان اعتبار" in view(USER, sid)[0]
    for action in (sid, "renew:1", "mute:1", "unmute:1"):
        assert "دسترسی ندارید" in view(44, action)[0]
    assert "خاموش" in view(USER, "mute:1")[0]
    assert "روشن" in view(USER, "unmute:1")[0]
    old = sub.detail(e, USER, 1)
    catalog.reprice(e, 10, 1, 125, 1)
    text, kb = view(USER, "renew:1")
    assert "تمدید خودکار نیست" in text and "125 ⭐" in text
    confirm = buttons(kb)[0]
    assert "معتبر نیست" in view(44, confirm)[0]
    text, actions = view(USER, confirm)
    assert "اشتراک 30 روز" in text and "pay:2" in buttons(actions)
    assert view(USER, confirm)[0] == text
    assert scalar(e, "SELECT count(*) FROM orders") == 2
    assert sub.detail(e, USER, 1).ends_at == old.ends_at


def test_subscription_command_and_inactive_plan(core):
    e = seed(core[0], ["one-code"])

    payments.bind(e, BOT, True)
    view = view_for(core)
    catalog.edit(e, 10, "plan", 1, "published", 0)
    assert "دسترسی ندارید" in view(USER, message="/subscription 1 | month | 2")[0]
    assert "2 ماه تقویمی" in view(10, message="/subscription 1 | month | 2")[0]
    catalog.edit(e, 10, "plan", 1, "published", 1)
    buy(e, 1)
    assert send(e, bot())
    catalog.edit(e, 10, "plan", 1, "published", 0)
    assert "فعلاً" in view(USER, "sub:1")[0]
    assert "renew:1" not in buttons(view(USER, "sub:1")[1])
    assert "دسترس نیست" in view(USER, "renew:1")[0]


def test_report_exact_costs_and_permissions(core):
    e = setup(core[0])
    view = view_for(core)
    change(e, 10, "grant_finance", 80)
    change(e, 10, "grant_support", 81)
    change(e, 10, "grant_admin", 82)
    for actor in (USER, 81, 82):
        with pytest.raises(Denied):
            dashboard.summary(e, actor)
        for route in ["dashboard", "purchases", "sales", "shortages"]:
            assert "دسترسی ندارید" in view(actor, route)[0]
    assert "dashboard" in buttons(view(80, "home")[1])
    _, data = buy(e, 1)
    assert dashboard.summary(e, 10)[2].pending == 1
    assert send(e, bot())
    assert apply(e, 12, "paid", data) == "duplicate"
    assert apply(e, 13, "paid", dict(data, charge="duplicate-payment")) == "review"
    vault = inventory.Vault(b"X" * 32, b"Y" * 32, 1)
    eur = inventory.stage(
        e,
        10,
        vault,
        1,
        1,
        "EUR-1",
        "1.000001",
        "EUR",
        ["additional", "additional", "extra"],
    )
    inventory.decide(e, 10, eur, True)
    inventory.stage(e, 10, vault, 1, 1, "IGNORED", "1", "GBP", ["unapproved"])
    sales, costs, counts = dashboard.summary(e, 80)
    assert sales.sold == 1 and sales.gross == 90 and sales.refunded == 0
    assert counts.active == 1 and counts.pending == 0 and counts.review == 1
    assert set(costs) == {"EUR", "USD"}
    assert costs["EUR"] == dashboard.Cost(2, 2000002, 0)
    assert costs["USD"] == dashboard.Cost(4, 5000000, 1250000)
    title, kb = view(10, message="/dashboard")
    assert "سود" not in title and "2.000002" in title and "1.25" in title
    assert all(x in title for x in ("EUR", "USD", "90 ⭐"))
    assert not any(x in title for x in ("fake-key", "additional", "GBP"))
    assert "2.000002 EUR" in view(80, "purchases")[0]
    assert "L30" in view(80, "sales")[0]
    assert apply(e, 14, "refund", data) == "refunded"
    sales, after, counts = dashboard.summary(e, 80)
    assert sales.refunded == 90 and after == costs and not counts.active
    assert "فروش پس از استرداد · 0 ⭐" in view(80, "dashboard")[0]
    change(e, 10, "revoke_finance", 80)
    assert "دسترسی ندارید" in view(80, "dashboard")[0]


def test_threshold_and_held_stock(core):
    e = setup(core[0])
    assert not dashboard.breakdown(e, 10, "shortages")
    catalog.edit(e, 10, "plan", 1, "low_stock", 3)
    inventory.quarantine(e, 10, 1, True, "quality")
    assert dashboard.summary(e, 10)[2].low == 1
    (item,) = dashboard.breakdown(e, 10, "shortages")
    assert item.qty == item.low_stock == 3
    assert "آستانه 3" in view_for(core)(10, "shortages")[0]
    inventory.quarantine(e, 10, 1, False, "reviewed")
    assert not dashboard.summary(e, 10)[2].low


def test_large_purchase_exact_total(core):
    e = seed(core[0], ["one-code"])
    batch = inventory.stage(
        e,
        10,
        inventory.Vault(b"X" * 32, b"Y" * 32, 1),
        1,
        1,
        "BIG",
        "999999999999.999999",
        "IRR",
        [f"unit-{n}" for n in range(12)],
    )
    inventory.decide(e, 10, batch, True)
    assert dashboard.summary(e, 10)[1]["IRR"].purchased == 12 * (10**18 - 1)
    assert "11,999,999,999,999.999988" in view_for(core)(10, "dashboard")[0]


def test_pending_excludes_orders_reversing_payment(core):
    e = setup(core[0])
    buy(e, 1)
    _, token = payments.draft_refund(e, 10, 1, "requested")
    assert dashboard.summary(e, 10)[2].pending == 1
    payments.confirm_refund(e, 10, token)
    sales, _, counts = dashboard.summary(e, 10)
    assert counts.pending == 0
    assert sales.gross == 90 and sales.refunded == 0
    assert not send(e, bot())
