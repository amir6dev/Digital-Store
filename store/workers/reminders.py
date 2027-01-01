"""Durable reminder jobs, one per subscription, expiry and lead time."""

import asyncio
import logging
import secrets
from datetime import timedelta

from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
)
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from store.modules.catalog import clock, query
from store.modules.orders import _lock, _transaction, as_datetime
from store.order_ui import local_time

MAX_TRIES = 4


def claim(engine):
    with _transaction(engine) as c:
        now = clock(c)
        job = query(
            c,
            """SELECT id,due_at,attempts FROM reminders
            WHERE status IN ('ready','sending') AND available_at<=:now
            ORDER BY available_at,id LIMIT 1"""
            + _lock(c, skip=True),
            now=now,
        ).first()
        if not job:
            return None
        if (
            job.attempts >= MAX_TRIES
            or as_datetime(job.due_at) + timedelta(days=1) <= now
        ):
            query(
                c,
                "UPDATE reminders SET status=:status,lease=NULL WHERE id=:id",
                status="failed" if job.attempts >= MAX_TRIES else "cancelled",
                id=job.id,
            )
            return ()
        lease = secrets.token_hex(16)
        query(
            c,
            """UPDATE reminders SET status='sending',lease=:lease,attempts=attempts+1,
            available_at=:until WHERE id=:id""",
            id=job.id,
            lease=lease,
            until=now + timedelta(seconds=90),
        )
        return job, lease


def payload(engine, bot_id, job, lease):
    # Re-check immediately before I/O, including jobs claimed before a renewal.
    with engine.connect() as c:
        now = clock(c)
        r = query(
            c,
            """SELECT u.telegram_id,s.id,s.ends_at,v.title,n.offset_days
            FROM reminders n JOIN subscriptions s ON s.id=n.subscription_id AND n.ends_at=s.ends_at
            JOIN variants v ON v.id=s.variant_id JOIN memberships m ON m.id=s.buyer_id
            JOIN users u ON u.id=m.user_id JOIN stores st ON st.id=m.store_id
            JOIN bot_binding b ON b.store_id=st.id AND b.bot_id=:bot
            WHERE n.id=:id AND n.lease=:lease AND n.status='sending' AND n.available_at>:now
            AND n.due_at<=:now AND n.due_at>:cut AND s.reminders AND st.id=1 AND m.active AND st.active
            AND ((n.offset_days=0 AND s.ends_at<=:now) OR (n.offset_days>0 AND s.ends_at>:now))""",
            id=job.id,
            bot=bot_id,
            lease=lease,
            now=now,
            cut=now - timedelta(days=1),
        ).first()
    if not r:
        return None
    status = "پایان اعتبار" if r.offset_days else "اشتراک به پایان رسید"
    return dict(
        chat_id=r.telegram_id,
        text=f"اشتراک {r.title}\n{status} · {local_time(r.ends_at)}",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="مشاهده و تمدید", callback_data=f"sub:{r.id}"
                    )
                ],
                [
                    InlineKeyboardButton(
                        text="لغو یادآوری", callback_data=f"mute:{r.id}"
                    )
                ],
            ]
        ),
    )


def finish(engine, job, lease, status, delay=0):
    with _transaction(engine) as c:
        now = clock(c)
        if status == "ready" and job.attempts + 1 >= MAX_TRIES:
            status = "failed"
        query(
            c,
            """UPDATE reminders SET status=:status,lease=NULL,sent_at=:sent,available_at=:after
            WHERE id=:id AND status='sending' AND lease=:lease""",
            id=job.id,
            lease=lease,
            status=status,
            sent=now if status == "sent" else None,
            after=now + timedelta(seconds=delay),
        )


async def send_one(engine, bot):
    work = await asyncio.to_thread(claim, engine)
    if not work:
        return work is not None
    job, lease = work
    args = await asyncio.to_thread(payload, engine, bot.id, job, lease)
    status = "cancelled"
    delay = 0
    if args:
        try:
            async with asyncio.timeout(25):
                await bot.send_message(**args)
            status = "sent"
        except (TelegramForbiddenError, TelegramBadRequest):
            status = "failed"
        except TelegramRetryAfter as exc:
            status = "ready"
            delay = max(1, exc.retry_after)
        except Exception:
            status = "ready"
            delay = 30 * 2**job.attempts
    await asyncio.to_thread(finish, engine, job, lease, status, delay)
    return True


async def run(engine, bot, stop):
    while not stop.is_set():
        try:
            if await send_one(engine, bot):
                continue
        except Exception as exc:
            logging.error("Reminder job failed (%s)", type(exc).__name__)
        try:
            await asyncio.wait_for(stop.wait(), timeout=15)
        except asyncio.TimeoutError:
            pass
