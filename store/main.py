import argparse
import asyncio
import logging
import time

from sqlalchemy.exc import OperationalError

from store.access import change
from store.config import Settings
from store.infra.db import check_schema, database, migrate


def build_view(settings, engine):
    if not settings.demo:
        from store.catalog_ui import screen

        def catalog(user, callback=None, request=None, message=None, document=None):
            if settings.stars_mode != "off":
                from store.billing_ui import billing_screen

                result = billing_screen(
                    settings, engine, user, callback, message, request, document
                )
                if result is not None:
                    return result
            return screen(engine, user, callback, message)

        return catalog
    from store.demo.service import Store
    from store.demo.ui import markup, view

    store = Store(engine, settings)

    def demo(user, callback=None, request=None, message=None, document=None):
        title, rows = view(store, user, callback or "home", request)
        return title, markup(rows)

    return demo


def dispatcher(settings, engine):
    from aiogram import Dispatcher, F
    from aiogram.types import CallbackQuery, Message

    render = build_view(settings, engine)
    dp = Dispatcher()

    @dp.message(F.chat.type == "private", F.from_user)
    async def start(m: Message):
        if m.chat.id != m.from_user.id:
            return
        title, keyboard = await asyncio.to_thread(
            render,
            m.from_user.id,
            request=f"m:{m.from_user.id}:{m.message_id}",
            message=m.text
            or (
                m.caption
                if m.document and (m.caption or "").startswith("/file ")
                else None
            ),
            document=m.document.file_id if m.document else None,
        )
        await m.answer(title, reply_markup=keyboard)

    @dp.callback_query(F.message.chat.type == "private", F.data)
    async def click(c: CallbackQuery):
        if c.from_user.id != c.message.chat.id:
            return
        await c.answer()
        title, keyboard = await asyncio.to_thread(render, c.from_user.id, c.data, c.id)
        await c.message.answer(title, reply_markup=keyboard)

    @dp.errors()
    async def failed(event):
        logging.error("Update failed (%s)", type(event.exception).__name__)
        return True

    return dp


async def poll(settings, engine):
    from aiogram import Bot

    dp = dispatcher(settings, engine)
    async with Bot(settings.token.get_secret_value()) as bot:
        from store.workers.expiry import run as sweep

        stop = asyncio.Event()
        worker = None if settings.demo else asyncio.create_task(sweep(engine, stop))
        try:
            await dp.start_polling(bot, close_bot_session=False, handle_as_tasks=False)
        finally:
            stop.set()
            if worker:
                await worker


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "action",
        choices=(
            "migrate",
            "bootstrap",
            "check",
            "run",
            "expire",
            "webhook",
            "register-webhook",
            "reconcile",
            "deliver",
        ),
    )
    parser.add_argument("--day")
    args = parser.parse_args()
    action = args.action
    if args.day and action != "reconcile":
        parser.error("--day requires reconcile")
    try:
        settings = Settings.load(action)
        if action == "expire" and settings.demo:
            raise ValueError("Core only")
        if action in ("run", "webhook", "register-webhook", "reconcile", "deliver"):
            from aiogram.utils.token import validate_token

            validate_token(settings.token.get_secret_value())
    except Exception:
        raise SystemExit(
            "Configuration rejected. Check environment variables."
        ) from None
    logging.basicConfig(level=settings.log_level)
    logging.getLogger("aiogram").disabled = True
    logging.getLogger("aiogram.dispatcher").setLevel(logging.CRITICAL)
    try:
        engine = database(settings)
        try:
            for n in range(4):
                try:
                    with engine.connect() as c:
                        if action != "migrate":
                            check_schema(c, settings)
                    break
                except OperationalError:
                    if n == 3:
                        raise
                    time.sleep(2**n)
            if action == "migrate":
                migrate(engine, settings)
            elif action == "bootstrap":
                change(engine, settings.owner, "bootstrap", settings.owner)
            elif action == "expire":
                from store.modules.orders import expire_due

                logging.info("Released %s reservations", expire_due(engine))
            elif action in ("webhook", "register-webhook", "reconcile", "deliver"):
                from store.webhook import serve

                asyncio.run(serve(settings, engine, action, args.day))
            elif action == "run":
                asyncio.run(poll(settings, engine))
            logging.info("%s succeeded", action)
        finally:
            engine.dispose()
    except Exception as exc:
        raise SystemExit(
            f"{action} failed ({type(exc).__name__}). Check database, identity and service configuration."
        ) from None


if __name__ == "__main__":
    main()
