import asyncio
import os
from aiogram import Bot, Dispatcher, F
from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    CallbackQuery,
)
from sqlalchemy import create_engine
from store.service import Store

STATUS = {
    "issued": "صادر شده",
    "cancelled": "لغو شده",
    "held": "رزرو شده",
    "expired": "منقضی",
}
HOME = ("خانه", "home")


def view(store, user, data, request=None):
    action, _, raw = data.partition(":")
    key = int(raw) if raw.isdecimal() and len(raw) < 10 else 0
    admin = user in store.admins
    if action == "home":
        rows = [("🛍 مشاهده محصولات", "catalog"), ("📦 سفارش‌های من", "history")]
        if admin:
            rows.append(("📊 مدیریت موجودی", "admin"))
        return "فروشگاه آزمایشی\nهمه کدها ساختگی‌اند و پرداختی انجام نمی‌شود.", rows
    if action in ("admin", "add") and not admin:
        return "دسترسی ندارید.", [HOME]
    if action in ("admin", "add", "catalog"):
        note = "انتخاب پلن · قیمت‌ها به استارز و صرفاً نمونه هستند."
        if action != "catalog":
            note = "برای افزودن یک کد آزمایشی روی پلن بزنید."
            if action == "add" and store.run(user, "add", key):
                note = "یک کد اضافه شد. " + note
        target = "reserve" if action == "catalog" else "add"
        return note, [
            (f"{p.title} · {p.stars} ⭐ · موجودی {p.available}", f"{target}:{p.id}")
            for p in store.run(user)
        ] + [HOME]
    if action == "history":
        orders = store.run(user, "history")
        return ("۱۰ سفارش اخیر" if orders else "هنوز سفارشی ندارید."), [
            (f"#{o.id} · {o.title} · {STATUS[o.state]}", f"detail:{o.id}")
            for o in orders
        ] + [HOME]
    if action == "reserve":
        key = store.run(user, "reserve", key, request)
        if not key:
            return "موجودی این پلن تمام شده.", [("بازگشت به محصولات", "catalog")]
        action = "detail"
    if action in ("detail", "issue", "cancel"):
        orders = store.run(user, action, key)
        if orders:
            o = orders[0]
            title = f"سفارش #{o.id} · {STATUS[o.state]}\n{o.title} · {o.price} ⭐"
            if o.state == "held":
                return (
                    title + "\nفقط یک رزرو فعال دارید. مهلت از زمان ثبت ۱۰ دقیقه است.",
                    [
                        ("دریافت کد آزمایشی رایگان", f"issue:{o.id}"),
                        ("لغو رزرو", f"cancel:{o.id}"),
                        HOME,
                    ],
                )
            return title + (f"\nکد نمایشی شما\n{o.code}" if o.code else ""), [HOME]
    return "سفارش پیدا نشد.", [HOME]


def markup(rows):
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=t, callback_data=d)] for t, d in rows
        ]
    )


async def main():
    store = Store(
        create_engine(os.environ["DATABASE_URL"], pool_pre_ping=True),
        [int(x) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip()],
    )
    dp = Dispatcher()

    @dp.message(F.chat.type == "private")
    async def start(m: Message):
        title, rows = view(store, m.from_user.id, "home")
        await m.answer(title, reply_markup=markup(rows))

    @dp.callback_query(F.message.chat.type == "private", F.data)
    async def click(c: CallbackQuery):
        await c.answer()
        title, rows = await asyncio.to_thread(view, store, c.from_user.id, c.data, c.id)
        await c.message.answer(title, reply_markup=markup(rows))

    await dp.start_polling(Bot(os.environ["BOT_TOKEN"]))


if __name__ == "__main__":
    asyncio.run(main())
