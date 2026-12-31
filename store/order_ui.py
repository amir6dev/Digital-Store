"""Private buyer screens. The server owns the quote, price and order owner."""

from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from store.modules import orders
from store.modules.catalog import Invalid, number

HOME = ("خانه", "home")
HISTORY = ("سفارش‌های من", "orders")
STATUS = {
    "reserved": "رزرو شده",
    "cancelled": "لغو شده",
    "expired": "منقضی شده",
    "payment_pending": "در انتظار نتیجه پرداخت",
}


def local_time(value):
    dt = datetime.fromisoformat(value) if isinstance(value, str) else value
    try:
        return (
            dt.astimezone(ZoneInfo("Asia/Tehran")).strftime("%Y-%m-%d %H:%M:%S")
            + " به وقت تهران"
        )
    except ZoneInfoNotFoundError:
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def validity(days):
    return f"{days} روز" if days else "بدون محدودیت زمانی"


def order_card(o, existing=False):
    lines = []
    if existing and o.state in ("reserved", "payment_pending"):
        lines.append(
            "یک سفارش فعال دارید. برای ثبت سفارش دیگر، ابتدا وضعیت این سفارش را بررسی کنید."
        )
    lines.extend(
        [
            f"سفارش {o.public_id} · {STATUS[o.state]}",
            f"{o.product} / {o.title}",
            f"{o.stars} ⭐ · کد لایسنس یکتا · {validity(o.duration_days)}",
            o.description,
            f"ثبت · {local_time(o.created_at)}",
        ]
    )
    rows = []
    if o.state == "reserved":
        lines.extend(
            [
                f"پایان رزرو · {local_time(o.expires_at)}",
                "پرداخت و تحویل هنوز فعال نیست. با پایان مهلت، کد آزاد می‌شود.",
            ]
        )
        rows.extend(
            [("تازه‌سازی وضعیت", f"order:{o.id}"), ("لغو رزرو", f"cancelorder:{o.id}")]
        )
    elif o.state in ("expired", "cancelled"):
        rows.append(("بررسی دوباره پلن", f"show:{o.variant_id}"))
    return "\n".join(lines), rows + [HISTORY, HOME]


def order_screen(engine, user, data):
    route, _, arg = data.partition(":")
    if route == "orders":
        page = number(arg or 0, 0, 10**7)
        history = orders.history(engine, user, page)
        rows = [
            (
                f"{o.product[:22]} · {o.title[:22]} · {STATUS[o.state]} · {o.public_id}",
                f"order:{o.id}",
            )
            for o in history[:10]
        ]
        if page:
            rows.append(("صفحه قبل", f"orders:{page - 1}"))
        if len(history) > 10:
            rows.append(("صفحه بعد", f"orders:{page + 1}"))
        return ("سفارش‌های من" if history else "سفارشی در این صفحه نیست."), rows + [HOME]
    if route == "order":
        return order_card(orders.detail(engine, user, number(arg)))
    if route == "cancelorder":
        return order_card(orders.cancel(engine, user, number(arg)))
    if route == "review":
        result = orders.prepare(engine, user, number(arg))
    elif route == "confirm":
        result = orders.reserve(engine, user, arg)
    else:
        raise Invalid("دکمه معتبر نیست.")
    if result.order:
        return order_card(result.order, result.status == "existing")
    if result.status == "quote":
        p = result.plan
        minutes = engine.get_execution_options().get("reservation_minutes", 10)
        return (
            f"تأیید شرایط رزرو · نسخه {orders.TERMS_VERSION}\n"
            f"{p.product} / {p.title}\n{p.description}\n"
            f"یک کد لایسنس یکتا · {validity(p.duration_days)}\n"
            f"قیمت نهایی · {p.stars} ⭐\n\n"
            f"بعد از تأیید، کد برای {minutes} دقیقه رزرو می‌شود. تا پایان مهلت می‌توانید رزرو را لغو کنید. "
            "در این مرحله پرداخت و تحویل فعال نیست.\n"
            f"این پیشنهاد تا {int(orders.QUOTE_TTL.total_seconds() // 60)} دقیقه قابل تأیید است.",
            [
                ("شرایط را می‌پذیرم و رزرو می‌کنم", f"confirm:{result.token}"),
                ("بازگشت", f"show:{p.id}"),
                HOME,
            ],
        )
    message = {
        "changed": "قیمت یا شرایط تغییر کرده است. پیش از رزرو، دوباره شرایط را تأیید کنید.",
        "sold_out": "موجودی آزاد پیدا نشد. کمی بعد دوباره بررسی کنید.",
        "unavailable": "این پلن دیگر در دسترس نیست.",
        "stale": "این پیشنهاد معتبر نیست. پلن را دوباره انتخاب کنید.",
    }[result.status]
    rows = [HISTORY, HOME]
    if result.variant_id and result.status in ("changed", "sold_out", "stale"):
        rows.insert(0, ("بررسی مجدد پلن", f"review:{result.variant_id}"))
    return message, rows
