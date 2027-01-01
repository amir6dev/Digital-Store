"""Private buyer screens. The server owns the quote, price and order owner."""

from datetime import timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from store.modules import delivery, orders, subscriptions
from store.modules.catalog import Invalid, number

HOME = ("خانه", "home")
HISTORY = ("سفارش‌های من", "orders")
METHOD = {
    "license": "کد لایسنس یکتا",
    "manual": "فعال‌سازی دستی تا ۲۴ ساعت",
    "file": "فایل دیجیتال",
}
DELIVERY_STATUS = {
    "manual": "منتظر فعال‌سازی",
    "ready": "در صف تحویل",
    "sending": "در حال ارسال",
    "blocked": "ارسال متوقف شده",
    "failed": "ارسال ناموفق",
    "unknown": "نتیجه ارسال نامعلوم",
    "done": "ارسال شد",
}
STATUS = {
    "reserved": "رزرو شده",
    "cancelled": "لغو شده",
    "expired": "منقضی شده",
    "paid": "پرداخت شده",
    "review": "در بررسی مالی",
    "refunded": "مبلغ برگشت داده شده",
    "payment_pending": "در انتظار نتیجه پرداخت",
}


def local_time(value):
    dt = orders.as_datetime(value)
    try:
        return (
            dt.astimezone(ZoneInfo("Asia/Tehran")).strftime("%Y-%m-%d %H:%M:%S")
            + " به وقت تهران"
        )
    except ZoneInfoNotFoundError:
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def validity(days):
    return f"{days} روز" if days else "بدون محدودیت زمانی"


def period(count, unit):
    return f"{count} ماه تقویمی" if unit == "month" else f"{count} روز"


def conditions(p):
    if not p.get("term_unit"):
        return validity(p.duration_days)
    start = (
        "ثبت فعال‌سازی توسط اپراتور"
        if p.delivery_kind == "manual"
        else "اولین ارسال موفق"
    )
    return (
        f"اشتراک {period(p.term_count, p.term_unit)} · شروع از {start}\n"
        "خرید دوباره همین پلن، اشتراک فعال را از پایان اعتبار و اشتراک منقضی را از فعال‌سازی جدید تمدید می‌کند. تمدید خودکار نیست."
    )


def order_card(o, existing=False, mode="off", progress=None, term=None):
    lines = []
    if existing and o.state in ("reserved", "payment_pending"):
        lines.append(
            "یک سفارش فعال دارید. برای ثبت سفارش دیگر، ابتدا وضعیت این سفارش را بررسی کنید."
        )
    duration = (
        f"اشتراک {period(term.term_count, term.term_unit)}"
        if term
        else validity(o.duration_days)
    )
    lines.extend(
        [
            f"سفارش {o.public_id} · {STATUS[o.state]}",
            f"{o.product} / {o.title}",
            f"{o.stars} ⭐ · {METHOD[o.delivery]} · {duration}",
            o.description,
            f"ثبت · {local_time(o.created_at)}",
        ]
    )
    rows = []
    if term and term.subscription_id and o.state == "paid":
        rows.append(("جزئیات اشتراک", f"sub:{term.subscription_id}"))
    if o.state == "reserved":
        lines.extend(
            [
                f"پایان رزرو · {local_time(o.expires_at)}",
                "پرداخت و تحویل هنوز فعال نیست. با پایان مهلت، موجودی آزاد می‌شود."
                if mode == "off"
                else "پرداخت و تحویل در محیط آزمایشی تلگرام انجام می‌شود."
                if mode == "test"
                else "برای پیگیری پرداخت از /paysupport استفاده کنید.",
            ]
        )
        if mode != "off":
            rows.append(
                (
                    "پرداخت آزمایشی ⭐" if mode == "test" else "پرداخت با استارز ⭐",
                    f"pay:{o.id}",
                )
            )
        rows.extend(
            [("تازه‌سازی وضعیت", f"order:{o.id}"), ("لغو رزرو", f"cancelorder:{o.id}")]
        )
    elif o.state in ("expired", "cancelled"):
        rows.append(("بررسی دوباره پلن", f"show:{o.variant_id}"))
    elif o.state in ("payment_pending", "paid", "review"):
        if progress and mode != "off":
            if progress.reversing:
                lines.append("استرداد در حال بررسی است. ارسال متوقف شده است.")
            elif progress.due_at and not progress.activated_at:
                lines.append(f"منتظر فعال‌سازی · مهلت {local_time(progress.due_at)}")
            else:
                if progress.version:
                    lines.append(f"نسخه خریداری‌شده · {progress.version}")
                if progress.activated_at:
                    lines.append(f"فعال‌سازی · {local_time(progress.activated_at)}")
                lines.append(DELIVERY_STATUS[progress.status])
                if progress.status not in ("ready", "sending"):
                    rows.append(("دریافت مجدد", f"resend:{o.id}"))
            rows.append(("پیگیری تحویل", f"newticket:{o.id}:delivery"))
        lines.append("دوباره پرداخت نکنید. برای پیگیری از /paysupport استفاده کنید.")
        rows.append(("تازه‌سازی وضعیت", f"order:{o.id}"))
    return "\n".join(lines), rows + [HISTORY, HOME]


def order_screen(engine, user, data):
    mode = engine.get_execution_options().get("stars_mode", "off")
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

    def show(o, existing=False):
        info = delivery.progress(engine, user, o.id) if o.state == "paid" else None
        term = subscriptions.order_info(engine, user, o.id)
        return order_card(o, existing, mode, info, term)

    if route == "order":
        return show(orders.detail(engine, user, number(arg)))
    if route == "cancelorder":
        return show(orders.cancel(engine, user, number(arg)))
    if route == "review":
        result = orders.prepare(engine, user, number(arg))
    elif route == "confirm":
        result = orders.reserve(engine, user, arg)
    else:
        raise Invalid("دکمه معتبر نیست.")
    if result.order:
        return show(result.order, result.status == "existing")
    if result.status == "quote":
        p = result.plan
        notice = {
            "off": "در این مرحله پرداخت و تحویل فعال نیست.",
            "test": "پرداخت و تحویل آزمایشی است.",
            "live": "پرداخت با استارز است. شرایط را بررسی کنید. پشتیبانی پرداخت /paysupport",
        }[mode]
        minutes = engine.get_execution_options().get("reservation_minutes", 10)
        return (
            f"تأیید شرایط رزرو · نسخه {orders.TERMS_VERSION}\n"
            f"{p.product} / {p.title}\n{p.description}\n"
            f"{METHOD[p.delivery_kind]} · {conditions(p)}\n"
            f"قیمت نهایی · {p.stars} ⭐\n\n"
            f"بعد از تأیید، موجودی برای {minutes} دقیقه رزرو می‌شود. تا پایان مهلت می‌توانید رزرو را لغو کنید. "
            f"{notice}\n"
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
