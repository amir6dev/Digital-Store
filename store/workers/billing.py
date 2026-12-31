"""Claim work under a short lease. Never hold a transaction across Telegram calls."""

import asyncio
import logging
import secrets
from datetime import timedelta

from store.modules import payments as pay
from store.modules.catalog import clock, query
from store.modules.orders import _lock, _transaction

MAX_TRIES = 5


def claim(engine, bot):
    with _transaction(engine) as c:
        now = clock(c)
        job = query(
            c,
            """SELECT * FROM outbox WHERE kind IN ('invoice','refund','notify')
           AND status IN ('ready','sending') AND available_at<=:now
           ORDER BY available_at,id LIMIT 1"""
            + _lock(c, skip=True),
            now=now,
        ).first()
        if not job:
            return None
        ref = job.reference
        if job.status == "sending" and job.kind == "refund":
            # A crash may have happened after the remote operation succeeded.
            unknown(c, job)
            return ()
        if job.attempts >= MAX_TRIES:
            query(c, "UPDATE outbox SET status='failed' WHERE id=:id", id=job.id)
            return ()
        if job.kind == "invoice":
            args = pay.invoice_data(c, ref, bot)
        else:
            p = query(
                c,
                "SELECT * FROM payments WHERE id=:ref AND bot_id=:bot",
                ref=ref,
                bot=bot,
            ).one()
            if job.kind == "refund":
                ready = query(
                    c,
                    """UPDATE refunds SET state='sending',sent_at=:now
                    WHERE payment_id=:pid AND state='queued'""",
                    pid=p.id,
                    now=now,
                ).rowcount
                args = (
                    dict(user_id=p.payer, telegram_payment_charge_id=p.charge)
                    if ready
                    else None
                )
            else:
                args = dict(
                    chat_id=p.payer,
                    text=f"استرداد {p.amount} ستاره برای پرداخت شماره {p.id} تأیید شد.",
                )
        if not args:
            query(c, "UPDATE outbox SET status='blocked' WHERE id=:id", id=job.id)
            return ()
        lease = secrets.token_hex(16)
        query(
            c,
            """UPDATE outbox SET status='sending',lease=:lease,attempts=attempts+1,
            available_at=:until WHERE id=:id""",
            id=job.id,
            lease=lease,
            until=now + timedelta(seconds=60),
        )
        return job, lease, args


def unknown(c, job):
    changed = query(
        c,
        """UPDATE refunds SET state='unknown'
        WHERE payment_id=:pid AND state='sending'""",
        pid=job.reference,
    ).rowcount
    query(
        c,
        "UPDATE outbox SET status=:s,lease=NULL WHERE id=:id",
        s="unknown" if changed else "done",
        id=job.id,
    )


def finish(engine, job, lease, ok):
    with _transaction(engine) as c:
        if not query(
            c,
            "SELECT id FROM outbox WHERE id=:id AND status='sending' AND lease=:lease"
            + _lock(c),
            id=job.id,
            lease=lease,
        ).first():
            return
        now = clock(c)
        if job.kind == "refund":
            if not ok:
                unknown(c, job)
                return
            p = query(
                c, "SELECT * FROM payments WHERE id=:pid", pid=job.reference
            ).one()
            pay.complete_refund(c, p, now)
        status = (
            "done" if ok else ("failed" if job.attempts + 1 >= MAX_TRIES else "ready")
        )
        query(
            c,
            """UPDATE outbox SET status=:s,lease=NULL,available_at=:t WHERE id=:id""",
            id=job.id,
            s=status,
            t=now + timedelta(seconds=2 ** (job.attempts + 1)),
        )


async def send_one(engine, bot):
    work = await asyncio.to_thread(claim, engine, bot.id)
    if not work:
        return work is not None
    job, lease, args = work
    try:
        async with asyncio.timeout(15):
            if job.kind == "refund":
                ok = await bot.refund_star_payment(**args) is True
            elif job.kind == "invoice":
                ok = bool(await bot.send_invoice(**args))
            else:
                ok = bool(await bot.send_message(**args))
    except Exception as exc:
        logging.warning("Telegram job %s %s", job.kind, type(exc).__name__)
        ok = False
    await asyncio.to_thread(finish, engine, job, lease, ok)
    return True


def recover(engine, bot):
    with engine.connect() as c:
        pending = (
            query(
                c,
                """SELECT update_id FROM inbox WHERE bot_id=:bot AND completed_at IS NULL
          AND kind IN ('paid','refund','checkout') AND (kind<>'checkout' OR created_at<:cutoff)
          ORDER BY created_at LIMIT 50""",
                bot=bot,
                cutoff=clock(c) - timedelta(seconds=10),
            )
            .scalars()
            .all()
        )
    for uid in pending:
        try:
            pay.process(engine, bot, uid)
        except Exception as exc:
            logging.error("Payment inbox error (%s)", type(exc).__name__)


async def run(engine, bot, stop):
    while not stop.is_set():
        try:
            await asyncio.to_thread(recover, engine, bot.id)
            if await send_one(engine, bot):
                continue
        except Exception as exc:
            logging.error("Billing worker failed (%s)", type(exc).__name__)
        try:
            await asyncio.wait_for(stop.wait(), timeout=1)
        except asyncio.TimeoutError:
            pass
