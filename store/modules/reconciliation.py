"""Daily UTC comparison of Stars invoices and refunds. Dates come from Telegram."""

import asyncio
import json
import logging
from datetime import datetime, time, timedelta, timezone

from store.modules import payments as pay
from store.modules.catalog import clock, query
from store.modules.orders import _transaction

NANO = 10**9


def _match_refund(c, bot, tx):
    partner = tx.receiver
    if (
        not partner
        or partner.type != "user"
        or partner.transaction_type != "invoice_payment"
    ):
        return
    p = query(
        c,
        """SELECT p.* FROM payments p JOIN refunds r ON r.payment_id=p.id
        WHERE p.bot_id=:bot AND p.charge=:charge AND p.currency='XTR'
        AND r.state IN ('sending','unknown')""",
        bot=bot,
        charge=tx.id,
    ).first()
    if (
        p
        and p.payer == partner.user.id
        and p.amount == abs(tx.amount)
        and not tx.nanostar_amount
        and (not partner.invoice_payload or partner.invoice_payload == p.payload)
    ):
        pay.complete_refund(c, p, tx.date.astimezone(timezone.utc))


def compare(engine, bot, day, transactions, balance):
    start = datetime.combine(day, time.min, timezone.utc)
    end = start + timedelta(days=1)
    remote = {}
    duplicate = 0
    unrelated = 0
    with _transaction(engine) as c:
        for tx in transactions:
            if tx.receiver:
                _match_refund(c, bot, tx)
            if not start <= tx.date < end:
                continue
            partner = tx.source or tx.receiver
            if (
                not partner
                or partner.type != "user"
                or partner.transaction_type != "invoice_payment"
            ):
                unrelated += 1
                continue
            # A refund uses the original charge ID. Direction is part of the key.
            key = (tx.id, "receipt" if tx.source else "refund")
            if key in remote:
                duplicate += 1
            remote[key] = (
                abs(tx.amount),
                partner.user.id,
                tx.nanostar_amount or 0,
                partner.invoice_payload,
            )
        rows = query(
            c,
            """SELECT p.charge,p.payer,p.payload,l.kind,l.amount
            FROM ledger_entries l JOIN payments p ON p.id=l.payment_id
            WHERE l.currency='XTR' AND p.bot_id=:bot AND l.posted_at>=:start AND l.posted_at<:end""",
            bot=bot,
            start=start,
            end=end,
        ).all()
        local = {(r.charge, r.kind): (r.amount, r.payer, r.payload) for r in rows}
        issues = []
        for key in sorted(remote.keys() | local.keys()):
            if key not in remote:
                reason = "local_only"
            elif key not in local:
                reason = "telegram_only"
            else:
                amount, user, nano, payload = remote[key]
                if (
                    (amount, user) == local[key][:2]
                    and not nano
                    and (not payload or payload == local[key][2])
                ):
                    continue
                reason = "mismatch"
            issues.append([*key, reason])
        net = query(
            c,
            """SELECT COALESCE(sum(CASE WHEN debit='telegram' THEN amount ELSE -amount END),0)
            FROM ledger_entries WHERE currency='XTR'""",
        ).scalar_one()
        received = sum(r.amount for r in rows if r.kind == "receipt")
        returned = sum(r.amount for r in rows if r.kind == "refund")
        actual = balance.amount * NANO + (balance.nanostar_amount or 0)
        report = dict(
            day=day.isoformat(),
            received=received,
            refunded=returned,
            net=received - returned,
            current_balance_nano=actual,
            balance_difference_nano=actual - int(net) * NANO,
            issues=issues,
            duplicates=duplicate,
            unrelated=unrelated,
        )
        query(
            c,
            """INSERT INTO daily_reports(day,result,checked_at) VALUES(:day,:result,:now)
            ON CONFLICT(day) DO UPDATE SET result=excluded.result,checked_at=excluded.checked_at""",
            day=day,
            result=json.dumps(report),
            now=clock(c),
        )
        return report


async def reconcile(engine, bot, day):
    offset = 0
    entries = []
    while True:
        page = (await bot.get_star_transactions(offset=offset, limit=100)).transactions
        # The complete history is scanned so a refund from an earlier day can
        # resolve an interrupted operation even after a long downtime.
        entries.extend(
            t
            for t in page
            if t.receiver or t.date.astimezone(timezone.utc).date() == day
        )
        if len(page) < 100:
            break
        offset += len(page)
    balance = await bot.get_my_star_balance()
    return await asyncio.to_thread(compare, engine, bot.id, day, entries, balance)


def has_report(engine, day):
    with engine.connect() as c:
        return bool(
            query(c, "SELECT 1 FROM daily_reports WHERE day=:day", day=day).first()
        )


async def daily(engine, bot, stop):
    while not stop.is_set():
        day = datetime.now(timezone.utc).date() - timedelta(days=1)
        try:
            if not await asyncio.to_thread(has_report, engine, day):
                await reconcile(engine, bot, day)
        except Exception as exc:
            logging.error("Daily reconciliation failed (%s)", type(exc).__name__)
        try:
            await asyncio.wait_for(stop.wait(), timeout=300)
        except asyncio.TimeoutError:
            pass
