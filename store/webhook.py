"""Small HTTPS-proxy-facing Telegram adapter. Financial writes survive redelivery."""

import asyncio
import hmac
import json
import logging
import time
from datetime import date, datetime, timedelta, timezone

from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import PRODUCTION, TEST
from aiogram.types import Update
from aiohttp import web
from pydantic import ValidationError

from store.main import dispatcher
from store.modules import payments as pay
from store.modules import reconciliation
from store.modules.catalog import Invalid, clock, query
from store.modules.orders import _transaction
from store.workers import billing, expiry, reminders

HEADER = "X-Telegram-Bot-Api-Secret-Token"


def financial_event(update):
    q = update.pre_checkout_query
    if q:
        return "checkout", dict(
            query_id=q.id,
            payload=q.invoice_payload,
            payer=q.from_user.id,
            currency=q.currency,
            amount=q.total_amount,
        )
    m = update.message
    if m and (m.successful_payment or m.refunded_payment):
        p = m.successful_payment or m.refunded_payment
        if m.chat.type != "private" or (
            m.successful_payment and (not m.from_user or m.from_user.id != m.chat.id)
        ):
            raise Invalid("Invalid payment chat")
        return ("paid" if m.successful_payment else "refund"), dict(
            payer=m.chat.id,
            charge=p.telegram_payment_charge_id,
            payload=p.invoice_payload,
            date=int(m.date.timestamp()),
            currency=p.currency,
            amount=p.total_amount,
        )
    return None


def first_interaction(engine, bot, uid):
    # No chat text or credentials in the event table.
    with _transaction(engine) as c:
        return bool(
            query(
                c,
                """INSERT INTO inbox(bot_id,update_id,kind,body,created_at,result,completed_at)
          VALUES(:bot,:uid,'interactive','{}',:now,'received',:now)
          ON CONFLICT DO NOTHING RETURNING bot_id""",
                bot=bot,
                uid=uid,
                now=clock(c),
            ).first()
        )


async def dispatch(update, engine, bot, dp):
    event = financial_event(update)
    if not event:
        if await asyncio.to_thread(first_interaction, engine, bot.id, update.update_id):
            await dp.feed_update(bot, update)
        return
    kind, data = event
    if kind == "checkout":
        # Fast path, separate from background Telegram calls and reporting.
        started = time.monotonic()
        async with asyncio.timeout(8):
            await asyncio.to_thread(
                pay.record, engine, bot.id, update.update_id, kind, data
            )
            outcome = await asyncio.to_thread(
                pay.process, engine, bot.id, update.update_id
            )
            ok = outcome == "approve"
            await bot.answer_pre_checkout_query(
                pre_checkout_query_id=data["query_id"],
                ok=ok,
                error_message=None
                if ok
                else "این فاکتور معتبر نیست. سفارش‌های من را بررسی کنید.",
            )
        elapsed = time.monotonic() - started
        if elapsed >= 2:
            logging.warning("Slow checkout response %.3fs", elapsed)
        return
    await asyncio.to_thread(pay.record, engine, bot.id, update.update_id, kind, data)
    await asyncio.to_thread(pay.process, engine, bot.id, update.update_id)


def application(settings, engine, bot):
    if settings.stars_mode == "off" or settings.demo:
        raise ValueError("Webhook mode required")
    secret = settings.webhook_secret.get_secret_value().encode()
    dp = dispatcher(settings, engine)
    app = web.Application(client_max_size=256 * 1024)

    async def receive(request):
        headers = request.headers.getall(HEADER, [])
        if len(headers) != 1 or not hmac.compare_digest(headers[0].encode(), secret):
            return web.Response(status=403)
        if (
            request.content_type != "application/json"
            or request.headers.get("Content-Encoding", "identity") != "identity"
        ):
            return web.Response(status=415)
        try:
            update = Update.model_validate_json(
                await request.read(), context={"bot": bot}
            )
            await dispatch(update, engine, bot, dp)
        except web.HTTPRequestEntityTooLarge:
            return web.Response(status=413)
        except (ValidationError, Invalid):
            return web.Response(status=400)
        except Exception as exc:
            logging.error("Webhook failure (%s)", type(exc).__name__)
            return web.Response(status=503)
        return web.Response(status=200)

    app.router.add_post("/telegram", receive)
    return app


async def serve(settings, engine, action, report_day=None):
    if action == "deliver":
        from store.workers import delivery

        keys = await asyncio.to_thread(
            delivery.keyring, settings.delivery_keys.get_secret_value(), engine
        )
    test = settings.stars_mode == "test"
    session = AiohttpSession(api=TEST if test else PRODUCTION, timeout=20)
    async with Bot(settings.token.get_secret_value(), session=session) as bot:
        identity = await bot.get_me()
        if identity.id != bot.id:
            raise RuntimeError("Telegram account mismatch")
        await asyncio.to_thread(pay.bind, engine, bot.id, test)
        if action == "deliver":
            await delivery.run(engine, bot, keys)
            return
        if action == "register-webhook":
            if not await bot.set_webhook(
                url=settings.webhook_url,
                secret_token=settings.webhook_secret.get_secret_value(),
                allowed_updates=["message", "callback_query", "pre_checkout_query"],
                drop_pending_updates=False,
            ):
                raise RuntimeError("Webhook registration failed")
            return
        if action == "reconcile":
            day = (
                date.fromisoformat(report_day)
                if report_day
                else datetime.now(timezone.utc).date() - timedelta(days=1)
            )
            report = await reconciliation.reconcile(engine, bot, day)
            print(json.dumps({**report, "issues": len(report["issues"])}))
            return
        runner = web.AppRunner(
            application(settings, engine, bot), access_log=None, auto_decompress=False
        )
        await runner.setup()
        stop = asyncio.Event()
        tasks = []
        try:
            await web.TCPSite(runner, "0.0.0.0", 8080).start()
            tasks = [
                asyncio.create_task(task)
                for task in (
                    expiry.run(engine, stop),
                    billing.run(engine, bot, stop),
                    reminders.run(engine, bot, stop),
                    reconciliation.daily(engine, bot, stop),
                )
            ]
            await stop.wait()
        finally:
            stop.set()
            await runner.cleanup()
            await asyncio.gather(*tasks, return_exceptions=True)
