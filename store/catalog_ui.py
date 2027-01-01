"""Private chat catalog. Stock payloads are excluded from catalog screens."""

from decimal import Decimal

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from store import subscription_ui
from store.access import Denied, roles
from store.modules import catalog as cat
from store.modules import inventory as inv
from store.modules import subscriptions
from store.modules.catalog import Invalid, number, query, require
from store.modules.orders import as_datetime, latest
from store.order_ui import HISTORY, METHOD, conditions, order_screen

HOME = ("خانه", "home")
ADMIN = ("مدیریت", "admin")
PAGE = 8
HELP = """برای ساخت یا ویرایش، الگوها را در پیام خصوصی بفرستید. عددهای نمونه را با شناسه‌های فهرست عوض کنید.

/category ابزار
/product 1 | ویرایشگر | توضیح و شرایط استفاده
/plan 1 | KEY30 | سی روزه | 30 | 90 | 5
/supplier تأمین نمونه

فقط مالک می‌تواند قبل از انتشار و ثبت اولین سفارش، پلن را اشتراکی کند.
/subscription 1 | month | 1
/subscription 2 | day | 30

ترتیب پلن، شناسه محصول، شناسه انگلیسی، عنوان، روز اعتبار (۰ برای بدون محدودیت)، قیمت به استارز و آستانه است.

/price 1 | 120 | 1
شناسه پلن، قیمت تازه، نسخه فعلی

/edit product | 1 | description | توضیح جدید
/edit plan | 1 | low_stock | 3

عنوان با title و وضعیت دسته، محصول یا تأمین‌کننده با active و مقدار ۰ یا ۱ تغییر می‌کند. نام‌ها category، product، plan و supplier هستند.

کد لایسنس را در چت نفرستید. پس از ورود محلی از بخش سری‌های خرید تأیید کنید."""


def page(title, rows, route, index=0, back=HOME):
    start = index * PAGE
    shown = rows[start : start + PAGE]
    if not shown:
        title += "\nموردی پیدا نشد."
    if index:
        shown.append(("صفحه قبل", f"{route}:{index - 1}"))
    if start + PAGE < len(rows):
        shown.append(("صفحه بعد", f"{route}:{index + 1}"))
    shown.append(back)
    return title, shown


def card(p, mode="off"):
    notice = {
        "off": "پرداخت و تحویل هنوز فعال نیست.",
        "test": "محیط آزمایشی تلگرام · تحویل آزمایشی",
        "live": "پرداخت با استارز",
    }[mode]
    duration = conditions(p)
    stock = f"{p.qty} عدد" if p.qty else "ناموجود"
    return (
        f"{p.category} / {p.product}\n{p.title}\n{p.description}\n\n"
        f"اعتبار مجوز · {duration}\nقیمت · {p.stars} ⭐\nموجودی · {stock}\n"
        f"نوع محصول · {METHOD[p.delivery_kind]}\n{notice}"
    )


def browse(c, user, route, key, index):
    if route == "show":
        rows = cat.plans(c, key=key)
        if not rows:
            raise Invalid("این پلن دیگر در دسترس نیست.")
        p = rows[0]
        buttons = (
            [("بررسی شرایط و رزرو", f"review:{p.id}")]
            if p.qty
            else [("تازه‌سازی موجودی", f"show:{p.id}")]
        )
        return card(p, c.get_execution_options().get("stars_mode", "off")), buttons + [
            HISTORY,
            ("پلن‌ها", f"product:{p.product_id}"),
            HOME,
        ]
    if route == "product":
        plans = cat.plans(c, product=key)
        if not plans:
            raise Invalid("محصول در دسترس نیست.")
        rows = [
            (
                f"{p.title} · {p.stars} ⭐" + ("" if p.qty else " · ناموجود"),
                f"show:{p.id}",
            )
            for p in plans
        ]
        return page(
            plans[0].product,
            rows,
            f"product:{key}",
            index,
            ("محصولات", f"category:{plans[0].category_id}"),
        )
    plans = cat.plans(c)
    if route == "category":
        products = {p.product_id: p.product for p in plans if p.category_id == key}
        return page(
            "محصولات",
            [(v, f"product:{k}") for k, v in products.items()],
            f"category:{key}",
            index,
        )
    categories = {p.category_id: p.category for p in plans}
    title = "دسته‌بندی محصولات" if categories else "فروشگاه در حال آماده‌سازی است."
    rows = [(v, f"category:{k}") for k, v in categories.items()]
    if roles(c, user) & {"owner", "admin"}:
        count = len(cat.plans(c, manager=user, low=True))
        rows.insert(0, (f"مدیریت · {count} هشدار موجودی", "admin"))
    recent = latest(c, user)
    if recent and (
        recent.state == "payment_pending"
        or (
            recent.state == "reserved" and as_datetime(recent.expires_at) > cat.clock(c)
        )
    ):
        rows.insert(0, (f"سفارش فعال · {recent.title}", f"order:{recent.id}"))
    if categories or recent:
        rows.insert(min(2, len(rows)), HISTORY)
    if c.get_execution_options().get("stars_mode", "off") != "off":
        rights = roles(c, user)
        rows.append(subscription_ui.MY)
        if rights & {"owner", "finance"}:
            rows.append(subscription_ui.REPORT)
        rows.extend([("پشتیبانی پرداخت", "paysupport"), ("تیکت‌های من", "tickets")])
        if rights & {"owner", "support", "finance"}:
            rows.append(("صف تیکت‌ها", "desk"))
        if rights & {"owner", "support"}:
            rows.append(("گزارش تحویل", "deliveries"))
        if rights & {"owner", "operator"}:
            rows.append(("کارهای دستی", "tasks"))
    if not rows:
        return title, []
    return page(title, rows, "home:0", index, ("تازه‌سازی", "home"))


def admin_plan(c, user, key):
    rows = cat.plans(c, manager=user, key=key)
    if not rows:
        raise Invalid("پلن پیدا نشد.")
    p = rows[0]
    state = "قابل مشاهده" if p.visible else "مخفی"
    title = (
        card(p, c.get_execution_options().get("stars_mode", "off"))
        + f"\n\n#{key} · {p.sku} · {state}\nنسخه قیمت {p.version} · آستانه {p.low_stock}\n/price {key} | {p.stars} | {p.version}"
    )
    return title, [
        (
            "توقف نمایش" if p.published else "انتشار در کاتالوگ",
            f"{'hide' if p.published else 'publish'}:{key}",
        ),
        ("واحدهای انبار", f"units:{key}"),
        ("تاریخچه قیمت", f"prices:{key}"),
        ("فهرست پلن‌ها", "plans"),
        ADMIN,
    ]


BATCH_STATUS = {
    "pending": "منتظر تأیید",
    "confirmed": "تأیید شده",
    "cancelled": "لغو شده",
}


def batch_page(c, user, key, index):
    b, errors = inv.summary(c, user, key)
    status = BATCH_STATUS[b.status]
    amount = Decimal(b.unit_cost_micros) / 1000000
    title = (
        f"سری #{key} · {status}\n{b.supplier} · {b.sku}\nمرجع خرید · {b.reference}\n"
        f"تاریخ خرید · {b.purchased_on}\nهزینه هر واحد · {amount} {b.currency}\n"
        f"منتظر ورود {b.pending} · ثبت شده {b.received} · رد شده {len(errors)}"
    )
    rows = []
    if b.status == "pending":
        rows.extend(
            [("تأیید ورود", f"approve:{key}"), ("لغو سری", f"cancelbatch:{key}")]
        )
    start = index * 20
    for n, reason in errors[start : start + 20]:
        title += f"\nردیف {n} · {inv.REASONS[reason]}"
    if index:
        rows.append(("خطاهای قبلی", f"batch:{key}:{index - 1}"))
    if start + 20 < len(errors):
        rows.append(("خطاهای بعدی", f"batch:{key}:{index + 1}"))
    return title, rows + [("سری‌های خرید", "batches"), ADMIN]


def manage(c, user, route, key, index):
    require(c, user)
    if route == "admin":
        pending = query(
            c, "SELECT count(*) FROM purchase_batches WHERE status='pending'"
        ).scalar()
        count = len(cat.plans(c, manager=user, low=True))
        return "مدیریت فروشگاه\nکد خام را در تلگرام ارسال نکنید.", [
            ("دسته‌ها", "categories"),
            ("محصولات", "products"),
            ("پلن‌ها و موجودی", "plans"),
            ("تأمین‌کنندگان", "suppliers"),
            (f"سری‌های خرید · {pending} منتظر تأیید", "batches"),
            (f"کمبود موجودی · {count}", "low"),
            ("راهنمای ثبت و ویرایش", "help"),
            HOME,
        ]
    if route == "help":
        return HELP, [ADMIN]
    if route in ("categories", "products", "suppliers"):
        rows = query(c, f"SELECT id,title,active FROM {route} ORDER BY id").all()
        return page(
            "برای تغییر وضعیت، یک ردیف را انتخاب کنید.",
            [
                (
                    f"#{x.id} · {x.title} · " + ("فعال" if x.active else "غیرفعال"),
                    f"toggle:{x.id}:{route}",
                )
                for x in rows
            ],
            f"{route}:0",
            index,
            ADMIN,
        )
    if route in ("plans", "low"):
        rows = cat.plans(c, manager=user, low=route == "low")
        return page(
            "پلن‌ها · موجودی / آستانه",
            [
                (
                    f"#{p.id} {p.sku} · {p.qty}/{p.low_stock}"
                    + (" ⚠️" if p.qty <= p.low_stock else ""),
                    f"plan:{p.id}",
                )
                for p in rows
            ],
            f"{route}:0",
            index,
            ADMIN,
        )
    if route == "plan":
        return admin_plan(c, user, key)
    if route == "prices":
        history = query(
            c,
            "SELECT version,stars,created_at FROM variant_prices WHERE variant_id=:id ORDER BY version DESC",
            id=key,
        ).all()
        return page(
            "نسخه‌های قیمت",
            [
                (
                    f"v{x.version} · {x.stars} ⭐ · {str(x.created_at)[:10]}",
                    f"plan:{key}",
                )
                for x in history
            ],
            f"prices:{key}",
            index,
            ("پلن", f"plan:{key}"),
        )
    if route == "batches":
        rows = query(
            c,
            """SELECT b.id,v.sku,b.status FROM purchase_batches b JOIN variants v ON b.variant_id=v.id
          ORDER BY (b.status='pending') DESC,b.id DESC""",
        )
        return page(
            "گزارش ورود و تأیید موجودی",
            [
                (f"#{b.id} · {b.sku} · {BATCH_STATUS[b.status]}", f"batch:{b.id}")
                for b in rows
            ],
            "batches:0",
            index,
            ADMIN,
        )
    if route == "batch":
        return batch_page(c, user, key, index)
    if route == "units":
        units = query(
            c,
            """SELECT i.id,i.batch_id,i.row_no,i.state,i.expires_on FROM inventory_items i
          JOIN purchase_batches b ON i.batch_id=b.id WHERE b.variant_id=:v ORDER BY i.id""",
            v=key,
        )
        rows = []
        for i in units:
            expired = i.expires_on and inv.parse_date(i.expires_on) <= cat.today()
            state = (
                "تخصیص قطعی"
                if i.state == "allocated"
                else "رزرو شده"
                if i.state == "reserved"
                else "منقضی"
                if expired
                else "قرنطینه"
                if i.state == "quarantined"
                else "آزاد"
            )
            rows.append(
                (
                    f"#{i.id} · سری {i.batch_id} ردیف {i.row_no} · {state}",
                    f"unit:{i.id}",
                )
            )
        return page(
            "واحدهای انبار", rows, f"units:{key}", index, ("پلن", f"plan:{key}")
        )
    if route == "unit":
        i = query(
            c,
            """SELECT i.state,i.expires_on,i.batch_id,i.row_no,b.variant_id FROM inventory_items i
         JOIN purchase_batches b ON i.batch_id=b.id WHERE i.id=:id""",
            id=key,
        ).first()
        if not i:
            raise Invalid("واحد پیدا نشد.")
        held = i.state == "quarantined"
        title = f"واحد #{key} · سری {i.batch_id} · ردیف {i.row_no}\nانقضا · {i.expires_on or 'ندارد'}"
        rows = (
            [("آزادسازی بعد از بررسی", f"release:{key}")]
            if held
            else [("قرنطینه · بررسی کیفیت", f"hold:{key}")]
        )
        if i.state in ("reserved", "allocated"):
            title += "\nدر رزرو مشتری" if i.state == "reserved" else "\nتخصیص قطعی"
            rows = []
        return title, rows + [("واحدهای انبار", f"units:{i.variant_id}"), ADMIN]
    raise Invalid("این گزینه دیگر فعال نیست.")


def command(engine, user, message):
    parts = message.strip().split(maxsplit=1)
    name = parts[0].split("@")[0].removeprefix("/")
    args = [x.strip() for x in parts[1].split("|")] if len(parts) > 1 else []
    arity = {
        "category": 1,
        "product": 3,
        "plan": 6,
        "supplier": 1,
        "price": 3,
        "edit": 4,
    }
    if name in ("orders", "subscriptions", "dashboard"):
        return name
    if name == "subscription":
        if len(args) != 3:
            raise Invalid("نمونه تنظیم اشتراک\n/subscription 12 | month | 1")
        subscriptions.configure(engine, user, *args)
        return f"plan:{number(args[0])}"
    if name not in arity:
        return "admin" if name == "admin" else "home"
    if len(args) != arity[name]:
        return "help"
    if name == "price":
        cat.reprice(engine, user, *args)
        return f"plan:{number(args[0])}"
    if name == "edit":
        cat.edit(engine, user, *args)
        return "plans" if args[0] == "plan" else cat.TABLES[args[0]]
    key = cat.create(engine, user, name, *args)
    return f"plan:{key}" if name == "plan" else cat.TABLES[name]


def render(engine, user, data=None, message=None):
    try:
        if message and message.startswith("/"):
            data = command(engine, user, message)
        route, raw, extra = ((data or "home").split(":") + ["", ""])[:3]
        if route in ("review", "confirm", "orders", "order", "cancelorder"):
            return order_screen(engine, user, data)
        result = subscription_ui.screen(engine, user, route, raw)
        if result is not None:
            return result
        key = number(raw or "0", 0)
        if route in ("publish", "hide"):
            cat.edit(engine, user, "plan", key, "published", int(route == "publish"))
            route = "plan"
        elif route in ("approve", "cancelbatch"):
            inv.decide(engine, user, key, route == "approve")
            route = "batch"
        elif route in ("hold", "release"):
            inv.quarantine(
                engine,
                user,
                key,
                route == "hold",
                "quality" if route == "hold" else "reviewed",
            )
            route = "unit"
        elif route in ("activate", "disable"):
            cat.edit(engine, user, extra, key, "active", int(route == "activate"))
            route, extra = cat.TABLES[extra], ""
        with engine.connect() as c:
            if route == "toggle":
                require(c, user)
                allowed = {v: k for k, v in cat.TABLES.items() if k != "plan"}
                if extra not in allowed:
                    raise Invalid("گزینه نامعتبر است.")
                row = query(
                    c, f"SELECT title,active FROM {extra} WHERE id=:key", key=key
                ).first()
                if not row:
                    raise Invalid("رکورد پیدا نشد.")
                action = "disable" if row.active else "activate"
                return row.title, [
                    (
                        "غیرفعال کردن" if row.active else "فعال کردن",
                        f"{action}:{key}:{allowed[extra]}",
                    ),
                    ("بازگشت", extra),
                ]
            index = number(extra or "0", 0, 10**7)
            if route in ("home", "category", "product", "show"):
                return browse(c, user, route, key, index)
            if route not in (
                "admin",
                "plans",
                "plan",
                "prices",
                "units",
                "unit",
                "categories",
                "products",
                "suppliers",
                "help",
                "batches",
                "batch",
                "low",
            ):
                return "این گزینه دیگر فعال نیست.", []
            return manage(c, user, route, key, index)
    except Denied:
        return "دسترسی ندارید.", [HOME]
    except Invalid as exc:
        return str(exc), [HOME]


def screen(engine, user, data=None, message=None):
    title, rows = render(engine, user, data, message)
    buttons = [[InlineKeyboardButton(text=t, callback_data=k)] for t, k in rows]
    return title, InlineKeyboardMarkup(inline_keyboard=buttons) if buttons else None
