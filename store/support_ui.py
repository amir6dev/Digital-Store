"""Buyer and staff workflows. Only the isolated worker sends products."""

from store.modules import delivery, orders, support
from store.modules.catalog import Invalid, number
from store.order_ui import DELIVERY_STATUS, HISTORY, HOME, STATUS, local_time

STATE = {
    "open": "باز",
    "working": "در حال رسیدگی",
    "waiting": "منتظر مشتری",
    "closed": "بسته",
}
EVENT = {
    "open": "ثبت شد",
    "take": "شروع رسیدگی",
    "wait": "منتظر مشتری",
    "close": "بسته شد",
    "escalate": "ارجاع به مالی",
    "agent": "پشتیبان",
    "buyer": "مشتری",
}
TOPIC = {"delivery": "تحویل", "financial": "مالی"}
MINE = ("تیکت‌های من", "tickets")
TEAM = ("صف تیکت‌ها", "desk")


def pages(rows, route, page, more):
    if page:
        rows.append(("صفحه قبل", f"{route}:{page - 1}"))
    if more:
        rows.append(("صفحه بعد", f"{route}:{page + 1}"))
    return rows + [HOME]


def ticket(engine, user, tid, page=0):
    t, history = support.detail(engine, user, tid, page)
    lines = [
        f"تیکت {t.id} · {TOPIC[t.topic]} · {STATE[t.state]}",
        f"سفارش {t.public_id} · {STATUS[t.order_state]}",
        "واحد مالی" if t.team == "finance" else "واحد پشتیبانی",
    ]
    if t.delivery_state and t.order_state == "paid":
        lines.append(DELIVERY_STATUS[t.delivery_state])
    rows = []
    for event in reversed(history[:5]):
        lines.append(
            f"{EVENT[event.action]} · {local_time(event.created_at)}\n{event.body}".strip()
        )
    if t.state != "closed":
        lines.append(
            f"برای پاسخ، پیام زیر را با متن خودتان بفرستید. کد، رمز یا اطلاعات حساس نفرستید.\n/reply {t.id} متن پاسخ"
        )
        if not t.mine:
            for action, (allowed, _) in support.TRANSITIONS.items():
                if t.state in allowed and not (
                    action == "escalate" and t.team == "finance"
                ):
                    rows.append((EVENT[action], f"handle:{t.id}:{action}"))
            if (
                t.order_state == "paid"
                and t.team == "support"
                and t.delivery_state in ("done", "blocked", "failed", "unknown")
            ):
                rows.append(("ارسال مجدد به خریدار", f"retry:{t.order_id}"))
    rows.extend([("تازه‌سازی", f"ticket:{t.id}"), MINE if t.mine else TEAM])
    return "\n".join(lines), pages(rows, f"ticket:{t.id}", page, len(history) > 5)


def queue(engine, user, route, page):
    tasks = route == "tasks"
    jobs = delivery.queue(engine, user, page, tasks=tasks)
    lines = ["فعال‌سازی دستی" if tasks else "سفارش‌های تحویل‌نشده"]
    rows = []
    for j in jobs[:10]:
        waiting = j.delivery == "manual" and not j.activated_at
        status = DELIVERY_STATUS[j.status]
        if waiting:
            status = "دستی · مهلت گذشته" if j.overdue else "منتظر فعال‌سازی"
            status += f" · {local_time(j.due_at)}"
        lines.append(f"#{j.id} · {j.public_id} · {status} · {j.attempts} تلاش")
        if not tasks:
            lines.append(f"پرداخت · {local_time(j.paid_at)}")
        if tasks:
            if j.operator_id is None:
                rows.append((f"قبول کار #{j.id}", f"claim:{j.id}"))
            elif j.operator_id == user:
                lines.append(
                    f"{j.assigned_sku} · پس از انجام، مرجع را ثبت کنید\n/activate {j.id} REF"
                )
            else:
                lines.append(f"مسئول · {j.operator_id}")
        elif not waiting and j.status in ("failed", "blocked", "unknown"):
            rows.append((f"ارسال به خریدار #{j.id}", f"retry:{j.id}"))
    if not jobs:
        lines.append("سفارشی در این صفحه نیست.")
    return "\n".join(lines), pages(rows, route, page, len(jobs) > 10)


def action(settings, engine, user, callback, message, request, document):
    cmd = (message or "").strip().split(maxsplit=2)
    name = cmd[0].split("@")[0] if cmd else ""
    route, arg, extra = ((callback or "").split(":") + ["", ""])[:3]
    if name in (
        "/paysupport",
        "/support",
        "/tickets",
        "/desk",
        "/deliveries",
        "/tasks",
    ):
        route = name[1:]
    if route in ("paysupport", "support"):
        page = number(arg or 0, 0, 10**7)
        data = orders.history(engine, user, page)
        topic = "financial" if route == "paysupport" else "delivery"
        rows = [
            (f"{o.public_id} · {o.title[:28]}", f"newticket:{o.id}:{topic}")
            for o in data[:10]
        ]
        intro = (
            "سفارش را برای ثبت یا پیگیری تیکت انتخاب کنید."
            if data
            else "سفارشی در این صفحه نیست."
        )
        return (
            f"پشتیبانی {TOPIC[topic]} · {settings.support}\n{intro}\nکد یا رمز نفرستید.",
            pages(rows + [MINE], route, page, len(data) > 10),
        )
    if route == "newticket":
        return ticket(
            engine, user, support.create(engine, user, number(arg), extra, request)
        )
    if route in ("tickets", "desk"):
        page = number(arg or 0, 0, 10**7)
        data = support.listing(engine, user, page, staff=route == "desk")
        rows = [
            (
                f"#{t.id} · {TOPIC[t.topic]} · {STATE[t.state]} · {t.public_id}",
                f"ticket:{t.id}",
            )
            for t in data[:10]
        ]
        return ("تیکت‌ها" if rows else "تیکتی در این صفحه نیست."), pages(
            rows, route, page, len(data) > 10
        )
    if route == "ticket":
        return ticket(engine, user, number(arg), number(extra or 0, 0, 10**7))
    if name == "/reply":
        if len(cmd) != 3:
            raise Invalid("نمونه پاسخ\n/reply 12 متن پیام")
        tid = number(cmd[1])
        support.update(engine, user, tid, "reply", request, cmd[2])
        return ticket(engine, user, tid)
    if route == "handle":
        if extra not in support.TRANSITIONS:
            raise Invalid("عملیات معتبر نیست.")
        support.update(engine, user, number(arg), extra, request)
        if extra == "escalate":
            return "تیکت برای بررسی به واحد مالی ارجاع شد.", [TEAM, HOME]
        return ticket(engine, user, number(arg))
    if route in ("resend", "retry"):
        queued = delivery.resend(
            engine, user, number(arg), request, staff=route == "retry"
        )
        return (
            "ارسال به خریدار در صف قرار گرفت."
            if queued
            else "درخواست قبلاً ثبت شده است."
        ), [HISTORY if route == "resend" else TEAM, HOME]
    if route in ("deliveries", "tasks"):
        return queue(engine, user, route, number(arg or 0, 0, 10**7))
    if route == "claim":
        delivery.manual(engine, user, number(arg))
        return queue(engine, user, "tasks", 0)
    if name in ("/activate", "/assign"):
        if len(cmd) != 3:
            raise Invalid("شماره سفارش و مرجع فعال‌سازی یا شناسه اپراتور لازم است.")
        if name == "/assign":
            delivery.manual(engine, user, number(cmd[1]), assign=number(cmd[2]))
        else:
            delivery.manual(engine, user, number(cmd[1]), proof=cmd[2])
        return "ثبت شد.", [("کارهای دستی", "tasks"), HOME]
    if name in ("/manual", "/file"):
        if len(cmd) != 2 or (name == "/file" and not document):
            raise Invalid(
                "شناسه پلن را وارد کنید. برای فایل، دستور را در توضیح سند بفرستید."
            )
        version = delivery.configure(
            engine,
            user,
            number(cmd[1]),
            name[1:],
            document if name == "/file" else None,
        )
        return (f"نسخه {version} ثبت شد." if version else "تحویل دستی ثبت شد."), [HOME]
    return None
