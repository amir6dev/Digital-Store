"""Stars-only actions. Actor IDs come from Telegram, never from button data."""

import json

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from store.access import Denied
from store.modules import payments
from store.modules.catalog import Invalid, number, query
from store.order_ui import HISTORY, HOME


def dashboard(engine, user, page):
    with engine.connect() as c:
        payments.finance(c, user)
        rows = query(
            c,
            """SELECT p.id,p.amount,p.currency,p.disposition,p.reason,o.public_id,r.state
           FROM payments p LEFT JOIN orders o ON p.order_id=o.id
           LEFT JOIN refunds r ON r.payment_id=p.id ORDER BY p.id DESC LIMIT 11 OFFSET :n""",
            n=page * 10,
        ).all()
        report = query(
            c, "SELECT result FROM daily_reports ORDER BY day DESC LIMIT 1"
        ).scalar()
        pending = query(
            c, "SELECT count(*) FROM orders WHERE state='payment_pending'"
        ).scalar()
        failed = query(
            c, "SELECT count(*) FROM outbox WHERE status IN ('failed','unknown')"
        ).scalar()
    lines = [
        "امور مالی",
        f"در انتظار نتیجه پرداخت · {pending} | کارهای نیازمند بررسی · {failed}",
    ]
    if report:
        r = json.loads(report)
        lines.extend(
            [
                f"گزارش {r['day']} به وقت UTC",
                f"دریافت {r['received']} · برگشت {r['refunded']} · خالص {r['net']} ⭐",
                f"مغایرت تراکنش‌ها · {len(r['issues'])} | اختلاف موجودی به نانو‌استار · {r['balance_difference_nano']}",
            ]
        )
    lines.append(
        "برای ثبت درخواست استرداد، شماره پرداخت و دلیل را بفرستید. نمونه\n/refund 12 | درخواست مشتری"
    )
    for p in rows[:10]:
        lines.append(
            f"#{p.id} · {p.public_id or 'بدون سفارش'} · {p.amount} {p.currency} · {p.reason} · {p.state or '—'}"
        )
    actions = []
    if page:
        actions.append(("قبلی", f"finance:{page - 1}"))
    if len(rows) > 10:
        actions.append(("بعدی", f"finance:{page + 1}"))
    return "\n".join(lines), actions + [HOME]


def action(settings, engine, user, callback, message):
    cmd = (message or "").strip().split(maxsplit=1)
    name = cmd[0].split("@")[0] if cmd else ""
    route, _, arg = (callback or "").partition(":")
    if name == "/paysupport":
        return (
            f"برای پیگیری پرداخت، شماره سفارش را برای {settings.support} بفرستید. کد مجوز یا رمز نفرستید.",
            [HISTORY, HOME],
        )
    if name == "/terms":
        return (
            "شرایط هر محصول و مبلغ نهایی پیش از رزرو نمایش داده می‌شود. برای پیگیری پرداخت یا استرداد از /paysupport استفاده کنید.",
            [HOME],
        )
    if name == "/finance" or route == "finance":
        return dashboard(engine, user, number(arg or 0, 0, 10**7))
    if name == "/refund":
        if len(cmd) != 2 or "|" not in cmd[1]:
            raise Invalid("الگوی درخواست\n/refund 12 | دلیل استرداد")
        pid, reason = cmd[1].split("|", 1)
        p, token = payments.draft_refund(engine, user, number(pid.strip()), reason)
        return (
            f"استرداد کامل پرداخت #{p.id} · {p.amount} ⭐\n"
            f"سفارش {p.public_id or 'بدون سفارش'}\nدلیل · {reason.strip()}\n"
            "تأیید تا ۵ دقیقه اعتبار دارد. با تأیید، درخواست بازگشت وجه به پرداخت‌کننده ارسال می‌شود.",
            [("تأیید استرداد کامل", f"refundok:{token}"), ("بازگشت", "finance")],
        )
    if route == "refundok":
        payments.confirm_refund(engine, user, arg)
        return "درخواست در صف است. نتیجه را از پنل مالی بررسی کنید.", [
            ("امور مالی", "finance")
        ]
    if route == "pay":
        fresh = payments.invoice(
            engine,
            int(settings.token.get_secret_value().split(":")[0]),
            user,
            number(arg),
        )
        return (
            "فاکتور در صف ارسال است."
            if fresh
            else "فاکتور قبلاً ثبت شده است. پیام فاکتور یا وضعیت سفارش را بررسی کنید."
        ), [HISTORY, HOME]
    return None


def billing_screen(settings, engine, user, callback, message):
    try:
        result = action(settings, engine, user, callback, message)
        if result is None:
            return None
        title, buttons = result
    except Denied:
        title, buttons = "دسترسی ندارید.", [HOME]
    except Invalid as exc:
        title, buttons = str(exc), [HOME]
    return title, InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=t, callback_data=k)] for t, k in buttons
        ]
    )
