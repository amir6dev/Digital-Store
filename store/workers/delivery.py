"""Private Telegram delivery. The only runtime that opens inventory ciphertext."""

import asyncio
import base64
import hmac
import logging
import re
import secrets
from datetime import timedelta

from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
)
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from store.modules import subscriptions
from store.modules.catalog import clock, query
from store.modules.delivery import ENTITLED
from store.modules.orders import _lock, _transaction

MAX_TRIES = 5


def keyring(raw, engine=None):
    keys = {}
    tags = {}
    for pair in raw.split(","):
        if not re.fullmatch(r"[1-9][0-9]{0,9}=[a-fA-F0-9]{64}", pair):
            raise ValueError("Invalid delivery key")
        version, key = pair.split("=")
        if int(version) in keys or int(version) >= 2**31:
            raise ValueError("Duplicate or invalid key version")
        secret = bytes.fromhex(key)
        keys[int(version)] = AESGCM(secret)
        tags[int(version)] = hmac.digest(secret, b"store/key-tag/v1", "sha256").hex()
    if engine is not None:
        with engine.connect() as c:
            versions = query(
                c,
                """SELECT DISTINCT k.key_version,k.key_tag FROM key_registry k
                JOIN inventory_items i ON i.key_version=k.key_version
                JOIN purchase_batches b ON b.id=i.batch_id
                JOIN variants v ON v.id=b.variant_id WHERE v.delivery_kind='license'""",
            )
            for row in versions:
                if not hmac.compare_digest(tags.get(row.key_version, ""), row.key_tag):
                    raise ValueError("Missing or incorrect delivery key version")
    return keys


def claim(engine, bot):
    with _transaction(engine) as c:
        now = clock(c)
        job = query(
            c,
            """SELECT * FROM outbox WHERE kind='deliver' AND status IN ('ready','sending')
          AND available_at<=:now ORDER BY available_at,id LIMIT 1"""
            + _lock(c, skip=True),
            now=now,
        ).first()
        if not job:
            return None
        if job.status == "sending":
            query(
                c,
                "UPDATE delivery_attempts SET finished_at=:now,outcome='unknown' WHERE lease=:lease AND outcome IS NULL",
                now=now,
                lease=job.lease,
            )
        item = query(
            c,
            "SELECT a.item_id"
            + ENTITLED
            + """ AND o.id=:oid AND p.bot_id=:bot
            AND (t.delivery<>'manual' OR mt.activated_at IS NOT NULL)""",
            oid=job.reference,
            bot=bot,
        ).scalar()
        if not item or job.attempts >= MAX_TRIES:
            query(
                c,
                "UPDATE outbox SET status=:status,lease=NULL WHERE id=:id",
                status="failed" if item else "blocked",
                id=job.id,
            )
            return ()
        lease = secrets.token_hex(16)
        query(
            c,
            """UPDATE outbox SET status='sending',lease=:lease,available_at=:until,attempts=attempts+1 WHERE id=:id""",
            id=job.id,
            lease=lease,
            until=now + timedelta(seconds=90),
        )
        query(
            c,
            """INSERT INTO delivery_attempts(lease,order_id,item_id,started_at)
           VALUES(:lease,:oid,:item,:now)""",
            lease=lease,
            oid=job.reference,
            item=item,
            now=now,
        )
        return job, lease


def payload(engine, bot, job, lease, keys):
    with engine.connect() as c:
        row = query(
            c,
            """SELECT o.public_id,u.telegram_id,t.delivery,mt.activated_at,d.file_id,f.version,
            i.key_version,i.batch_id,i.row_no,i.fingerprint,i.ciphertext"""
            + ENTITLED
            + """
            AND o.id=:oid AND p.bot_id=:bot AND EXISTS (
            SELECT 1 FROM outbox j JOIN delivery_attempts da ON j.lease=da.lease
            WHERE j.id=:id AND j.lease=:lease AND j.status='sending' AND j.available_at>:now
            AND da.item_id=a.item_id AND da.order_id=o.id)""",
            oid=job.reference,
            id=job.id,
            lease=lease,
            now=clock(c),
            bot=bot,
        ).first()
    if not row:
        return None
    args = dict(chat_id=row.telegram_id, protect_content=row.delivery != "file")
    label = f"سفارش {row.public_id}"
    if row.delivery == "file":
        if not row.file_id:
            raise ValueError("Missing version")
        return dict(
            **args, document=row.file_id, caption=f"{label} · نسخه {row.version}"
        )
    if row.delivery == "manual":
        if not row.activated_at:
            return None
        return dict(
            **args, text=f"{label} فعال شد. برای پیگیری از /support استفاده کنید."
        )
    data = base64.b64decode(row.ciphertext, validate=True)
    aad = f"stock:{row.batch_id}:{row.row_no}:{row.fingerprint}".encode()
    code = keys[row.key_version].decrypt(data[:12], data[12:], aad).decode()
    return dict(**args, text=f"{label}\nکد مجوز شما\n{code}")


def finish(engine, job, lease, outcome, message_id=None, delay=0):
    with _transaction(engine) as c:
        now = clock(c)
        status = {"sent": "done", "forbidden": "blocked", "revoked": "blocked"}.get(
            outcome, "failed"
        )
        if outcome in ("temporary", "limited") and job.attempts + 1 < MAX_TRIES:
            status = "ready"
            delay = max(delay, 5 * 2**job.attempts)
        changed = query(
            c,
            """UPDATE outbox SET status=:status,lease=NULL,available_at=:when
           WHERE id=:id AND lease=:lease AND status='sending'""",
            id=job.id,
            status=status,
            when=now + timedelta(seconds=delay),
            lease=lease,
        ).rowcount
        if changed:
            if outcome == "sent":
                subscriptions.activate(c, job.reference, now)
            query(
                c,
                """UPDATE delivery_attempts SET outcome=:outcome,message_id=:msg,finished_at=:now
              WHERE lease=:lease""",
                outcome=outcome,
                msg=message_id,
                now=now,
                lease=lease,
            )


async def send_one(engine, bot, keys):
    work = await asyncio.to_thread(claim, engine, bot.id)
    if not work:
        return work is not None
    job, lease = work
    try:
        args = await asyncio.to_thread(payload, engine, bot.id, job, lease, keys)
    except (ValueError, KeyError, InvalidTag):
        await asyncio.to_thread(finish, engine, job, lease, "invalid_asset")
        return True
    if not args:
        await asyncio.to_thread(finish, engine, job, lease, "revoked")
        return True
    delay = 0
    mid = None
    try:
        async with asyncio.timeout(25):
            send = bot.send_document if "document" in args else bot.send_message
            result = await send(**args)
            mid = result.message_id
            outcome = "sent"
    except TelegramForbiddenError:
        outcome = "forbidden"
    except TelegramBadRequest:
        outcome = "rejected"
    except TelegramRetryAfter as exc:
        outcome = "limited"
        delay = exc.retry_after
    except Exception:
        # Telegram exceptions can include the message body. Never log the exception.
        outcome = "temporary"
    await asyncio.to_thread(finish, engine, job, lease, outcome, mid, delay)
    return True


def overdue(engine):
    with _transaction(engine) as c:
        now = clock(c)
        task = query(
            c,
            """SELECT order_id FROM manual_tasks
            WHERE activated_at IS NULL AND alert_after<=:now AND alerts<3 AND order_id IN
            (SELECT o.id """
            + ENTITLED
            + ") ORDER BY alert_after LIMIT 1"
            + _lock(c, skip=True),
            now=now,
        ).first()
        if not task:
            return None
        owner = query(
            c,
            """SELECT u.telegram_id FROM users u JOIN memberships m ON m.user_id=u.id
        JOIN membership_roles r ON r.membership_id=m.id
        WHERE m.active AND m.store_id=1 AND r.role='owner'""",
        ).scalar()
        if not owner:
            return None
        query(
            c,
            "UPDATE manual_tasks SET alert_after=:later,alerts=alerts+1 WHERE order_id=:oid",
            later=now + timedelta(minutes=10),
            oid=task.order_id,
        )
        return owner, task.order_id


async def alert_one(engine, bot):
    task = await asyncio.to_thread(overdue, engine)
    if not task:
        return
    owner, oid = task
    try:
        await bot.send_message(
            chat_id=owner, text=f"مهلت فعال‌سازی سفارش #{oid} گذشته است. /tasks"
        )
    except Exception:
        logging.warning("Manual delivery alert failed")
        return
    with engine.begin() as c:
        query(
            c, "UPDATE manual_tasks SET alert_after=NULL WHERE order_id=:oid", oid=oid
        )


async def run(engine, bot, keys):
    while True:
        try:
            await alert_one(engine, bot)
            if await send_one(engine, bot, keys):
                continue
        except Exception as exc:
            logging.error("Delivery worker failed (%s)", type(exc).__name__)
        await asyncio.sleep(1)
