"""Stars-only actions. Actor IDs come from Telegram, never from button data."""

import json

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from store.access import Denied
from store.modules import payments
from store.modules.catalog import Invalid, number, query
from store.order_ui import HISTORY, HOME

REASONS = {
    "valid": "ثبت شده",
    "second_payment": "پرداخت دوم",
    "amount_or_currency": "مغایرت مبلغ یا ارز",
    "payer": "مغایرت پرداخت‌کننده",
    "late": "دیرهنگام",
    "unmatched": "فاقد فاکتور",
    "not_approved": "بدون تأیید اولیه",
    "allocation": "مغایرت انبار",
    "inactive": "غیرفعال",
}
REFUNDS = {
    "draft": "پیش‌نویس",
    "queued": "در صف",
    "sending": "در حال ارسال",
    "unknown": "نتیجه نامعلوم",
    "confirmed": "مسترد شد",
}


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
        conflicts = query(
            c,
            "SELECT count(*) FROM inbox WHERE result IN ('unmatched_refund','conflict')",
        ).scalar()
        failed = query(
            c, "SELECT count(*) FROM outbox WHERE status IN ('failed','unknown')"
        ).scalar()
    lines = [
        "امور مالی",
        f"در انتظار نتیجه پرداخت · {pending} | کارهای نیازمند بررسی · {failed}",
    ]
    if conflicts:
        lines.append(f"رویدادهای متعارض یا استرداد بدون رسید · {conflicts}")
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
            f"رکورد تکراری · {r['duplicates']} | سایر تراکنش‌ها · {r['unrelated']}"
        )
    lines.append(
        "برای ثبت درخواست استرداد، شماره پرداخت و دلیل را بفرستید. نمونه\n/refund 12 | درخواست مشتری"
    )
    for p in rows[:10]:
        lines.append(
            f"#{p.id} · {p.public_id or 'بدون سفارش'} · {p.amount} {p.currency} · {REASONS.get(p.reason, 'نیاز به بررسی')} · {REFUNDS.get(p.state, '—')}"
        )
    actions = []
    if report and r["issues"]:
        actions.append(("جزئیات مغایرت‌ها", "issues:0"))
    if page:
        actions.append(("قبلی", f"finance:{page - 1}"))
    if len(rows) > 10:
        actions.append(("بعدی", f"finance:{page + 1}"))
    return "\n".join(lines), actions + [HOME]


def discrepancies(engine, user, page):
    with engine.connect() as c:
        payments.finance(c, user)
        data = query(
            c, "SELECT result FROM daily_reports ORDER BY day DESC LIMIT 1"
        ).scalar()
        if not data:
            raise Invalid("گزارشی موجود نیست.")
        report = json.loads(data)
        issues = report["issues"]
        lines = [f"مغایرت‌های {report['day']} · UTC"]
        for charge, kind, reason in issues[page * 10 : page * 10 + 10]:
            pid = query(
                c, "SELECT id FROM payments WHERE charge=:id", id=charge
            ).scalar()
            label = f"پرداخت #{pid}" if pid else f"شناسه تلگرام …{charge[-10:]}"
            status = {
                "local_only": "فقط دفتر داخلی",
                "telegram_only": "فقط تلگرام",
                "mismatch": "مغایرت مشخصات",
            }[reason]
            direction = "دریافت" if kind == "receipt" else "استرداد"
            lines.append(f"{label} · {direction} · {status}")
    actions = []
    if page:
        actions.append(("قبلی", f"issues:{page - 1}"))
    if (page + 1) * 10 < len(issues):
        actions.append(("بعدی", f"issues:{page + 1}"))
    return "\n".join(lines), actions + [("امور مالی", "finance")]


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
    if route == "issues":
        return discrepancies(engine, user, number(arg, 0, 10**7))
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
