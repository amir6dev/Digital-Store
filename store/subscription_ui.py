"""Customer subscription cards and private store reports."""

from store.modules import dashboard, subscriptions
from store.modules.catalog import number
from store.order_ui import HISTORY, HOME, local_time, order_screen, period

MY = ("اشتراک‌های من", "subscriptions")
REPORT = ("داشبورد فروشگاه", "dashboard")
SECTIONS = {
    "sales": "فروش هر پلن",
    "purchases": "سری‌های خرید",
    "shortages": "کمبود موجودی",
}


def _pages(route, page, more):
    rows = []
    if page:
        rows.append(("صفحه قبل", f"{route}:{page - 1}"))
    if more:
        rows.append(("صفحه بعد", f"{route}:{page + 1}"))
    return rows


def _amount(micros):
    return f"{micros // 1000000:,}.{micros % 1000000:06d}".rstrip("0").rstrip(".")


def report(engine, user, page):
    sales, costs, counts = dashboard.summary(engine, user)
    lines = [
        "داشبورد فروشگاه · از ابتدا تاکنون",
        f"فروش تأییدشده · {sales.sold} سفارش · {sales.gross:,} ⭐",
        f"استرداد قطعی فروش · {sales.reversals} سفارش · {sales.refunded:,} ⭐",
        f"فروش پس از استرداد · {sales.gross - sales.refunded:,} ⭐",
        f"پرداخت در بررسی · {counts.review} | تحویل معطل · {counts.pending}",
        f"اشتراک فعال · {counts.active} | تیکت باز · {counts.tickets}",
        f"پلن در آستانه کمبود یا پایین‌تر · {counts.low}",
        "هزینه تأمین به تفکیک ارز",
    ]
    start = page * 10
    for currency, cost in list(costs.items())[start : start + 10]:
        lines.append(
            f"{currency} · خرید {cost.units} واحد، {_amount(cost.purchased)} · هزینه واحدهای تخصیص‌یافته {_amount(cost.allocated)}"
        )
    if not costs:
        lines.append("خرید تأییدشده‌ای ثبت نشده است.")
    lines.append("هزینه‌های تأمین از فروش استارزی کم نشده‌اند.")
    return "\n".join(lines), [
        (title, route) for route, title in SECTIONS.items()
    ] + _pages("dashboard", page, len(costs) > start + 10) + [
        ("تازه‌سازی", "dashboard"),
        HOME,
    ]


def section(engine, user, route, page):
    data = dashboard.breakdown(engine, user, route, page)
    lines = [SECTIONS[route]]
    for r in data[:10]:
        if route == "sales":
            lines.append(
                f"{r.sku} · {r.sold} سفارش · فروش {r.gross:,} ⭐ · استرداد {r.refunded:,} ⭐"
            )
        elif route == "shortages":
            lines.append(f"{r.sku} · {r.title} · موجودی {r.qty} · آستانه {r.low_stock}")
        else:
            lines.append(
                f"#{r.id} · {r.purchased_on} · {r.supplier} · {r.sku}\n{r.units} واحد · {_amount(r.units * r.unit_cost_micros)} {r.currency}"
            )
    if not data:
        lines.append("موردی در این صفحه نیست.")
    return "\n".join(lines), _pages(route, page, len(data) > 10) + [REPORT, HOME]


def screen(engine, user, route, arg):
    if route in SECTIONS:
        return section(engine, user, route, number(arg or 0, 0, 10**7))
    if route == "dashboard":
        return report(engine, user, number(arg or 0, 0, 10**7))
    if route == "subscriptions":
        page = number(arg or 0, 0, 10**7)
        data = subscriptions.listing(engine, user, page)
        buttons = [
            (
                f"{s.product[:20]} · {s.title[:20]} · {'فعال' if s.active else 'منقضی'}",
                f"sub:{s.id}",
            )
            for s in data[:10]
        ]
        return (
            "اشتراک‌های من" if data else "اشتراکی در این صفحه ندارید."
        ), buttons + _pages(route, page, len(data) > 10) + [HISTORY, HOME]
    if route not in ("sub", "renew", "mute", "unmute"):
        return None
    sid = number(arg)
    if route in ("mute", "unmute"):
        subscriptions.preference(engine, user, sid, route == "unmute")
    s = subscriptions.detail(engine, user, sid)
    if route == "renew":
        return order_screen(engine, user, f"review:{s.variant_id}")
    status = "فعال" if s.active else "منقضی"
    lines = [
        f"{s.product} / {s.title} · {status}",
        f"شروع دوره · {local_time(s.starts_at)}",
        f"پایان اعتبار · {local_time(s.ends_at)}",
        f"مدت هر تمدید · {period(s.term_count, s.term_unit)}",
        "تمدید با سفارش و پرداخت جدید انجام می‌شود.",
        "یادآوری روشن است." if s.reminders else "یادآوری خاموش است.",
    ]
    rows = []
    if s.published:
        rows.append(("بررسی قیمت و تمدید", f"renew:{sid}"))
    else:
        lines.append("تمدید این پلن فعلاً در دسترس نیست.")
    rows.append(
        ("لغو یادآوری", f"mute:{sid}")
        if s.reminders
        else ("فعال کردن یادآوری", f"unmute:{sid}")
    )
    return "\n".join(lines), rows + [MY, HISTORY, HOME]
