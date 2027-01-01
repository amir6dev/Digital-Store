"""Transactional Stars boundary. External I/O happens only after commit."""

import json
import secrets
from datetime import datetime, timedelta, timezone

from store.access import Denied, audit, roles, validate_identity
from store.modules import delivery, inventory, orders, subscriptions
from store.modules.catalog import Invalid, clock, label, number, query
from store.modules.orders import _lock, _transaction, as_datetime


def bind(engine, bot, test_server):
    validate_identity(bot)
    with _transaction(engine) as c:
        query(
            c,
            """INSERT INTO bot_binding(store_id,bot_id,test_server) VALUES(1,:bot,:test)
          ON CONFLICT DO NOTHING""",
            bot=bot,
            test=test_server,
        )
        if tuple(
            query(
                c, "SELECT bot_id,test_server FROM bot_binding WHERE store_id=1"
            ).one()
        ) != (bot, test_server):
            raise RuntimeError("Wrong bot or Telegram environment")


def enqueue(c, kind, ref):
    query(
        c,
        """INSERT INTO outbox(kind,reference,available_at)
        VALUES(:kind,:ref,:now) ON CONFLICT(kind,reference) DO NOTHING""",
        kind=kind,
        ref=ref,
        now=clock(c),
    )


def _order(c, oid):
    # All payment transitions lock the same order as cancellation and expiry.
    if not query(c, "SELECT id FROM orders WHERE id=:oid" + _lock(c), oid=oid).first():
        return None
    return query(
        c,
        """SELECT o.id,o.state,o.expires_at,o.public_id,u.telegram_id,
      s.active AND m.active AS enabled,v.published,t.product,t.title,t.stars,t.variant_id,
      a.item_id, a.released_at, i.state AS stock,i.expires_on,b.variant_id AS stock_variant,
      f.checkout_id,f.payload,f.bot_id FROM orders o
      JOIN memberships m ON m.id=o.buyer_id JOIN stores s ON s.id=m.store_id
      JOIN users u ON u.id=m.user_id JOIN order_items t ON t.order_id=o.id
      JOIN variants v ON v.id=t.variant_id
      LEFT JOIN allocations a ON a.order_id=o.id
      LEFT JOIN inventory_items i ON i.id=a.item_id
      LEFT JOIN purchase_batches b ON b.id=i.batch_id
      LEFT JOIN invoices f ON f.order_id=o.id
      WHERE s.id=1 AND o.id=:oid""",
        oid=oid,
    ).one()


def _by_payload(c, bot, payload):
    oid = query(
        c,
        "SELECT order_id FROM invoices WHERE payload=:p AND bot_id=:bot",
        p=payload,
        bot=bot,
    ).scalar()
    return _order(c, oid) if oid else None


def _problem(o, now, payer, currency, amount):
    if not o:
        return "unmatched"
    if o.telegram_id != payer:
        return "payer"
    if currency != "XTR" or amount != o.stars:
        return "amount_or_currency"
    if o.state in ("paid", "refunded"):
        return "second_payment"
    if o.state in ("cancelled", "expired"):
        return "late"
    if not o.enabled:
        return "inactive"
    if (
        o.released_at is not None
        or o.stock != "reserved"
        or o.variant_id != o.stock_variant
        or (o.expires_on and inventory.parse_date(o.expires_on) <= now.date())
    ):
        return "allocation"
    return None


def _eligible(o, now, payer):
    return (
        o
        and o.state == "reserved"
        and o.published
        and as_datetime(o.expires_at) > now
        and not _problem(o, now, payer, "XTR", o.stars)
    )


def invoice(engine, bot, user, oid):
    validate_identity(user)
    with _transaction(engine) as c:
        o = _order(c, number(oid))
        now = clock(c)
        if not o or o.telegram_id != user:
            raise Denied("order_not_found")
        if not _eligible(o, now, user):
            raise Invalid("این سفارش قابل پرداخت نیست. وضعیت سفارش را بررسی کنید.")
        if o.payload:
            if o.bot_id != bot:
                raise Denied("wrong_bot")
            return False
        query(
            c,
            """INSERT INTO invoices(order_id,bot_id,payload,created_at)
            VALUES(:oid,:bot,:p,:now)""",
            oid=oid,
            bot=bot,
            p=secrets.token_urlsafe(32),
            now=now,
        )
        enqueue(c, "invoice", oid)
        return True


def invoice_data(c, oid, bot):
    o = _order(c, oid)
    if not o or o.bot_id != bot or not _eligible(o, clock(c), o.telegram_id):
        return None
    return dict(
        chat_id=o.telegram_id,
        title=o.title[:32],
        description=f"{o.product} · سفارش {o.public_id}",
        payload=o.payload,
        provider_token="",
        currency="XTR",
        prices=[dict(label=o.title, amount=o.stars)],
        start_parameter="orders",
        protect_content=True,
    )


def transition(c, o, state, actor, now):
    query(c, "UPDATE orders SET state=:s WHERE id=:oid", s=state, oid=o.id)
    orders._event(c, o.id, state, now, actor)


def checkout(c, bot, data):
    if c.dialect.name == "postgresql":
        c.exec_driver_sql("SET LOCAL lock_timeout = '900ms'")
    o = _by_payload(c, bot, data["payload"])
    now = clock(c)
    if _problem(o, now, data["payer"], data["currency"], data["amount"]):
        return "reject"
    if o.state == "payment_pending" and o.checkout_id == data["query_id"]:
        return "approve"
    if not _eligible(o, now, data["payer"]):
        return "reject"
    query(
        c,
        "UPDATE invoices SET checkout_id=:q,approved_at=:t WHERE order_id=:oid",
        q=data["query_id"],
        t=now,
        oid=o.id,
    )
    transition(c, o, "payment_pending", data["payer"], now)
    return "approve"


def post(c, p, when, refund=False):
    a, b = "telegram", ("orders" if p.disposition == "applied" else "suspense")
    if refund:
        a, b = b, a
    query(
        c,
        """INSERT INTO ledger_entries(payment_id,kind,currency,amount,debit,credit,posted_at)
        VALUES(:id,:kind,:currency,:amount,:a,:b,:t)""",
        id=p.id,
        kind="refund" if refund else "receipt",
        currency=p.currency,
        amount=p.amount,
        a=a,
        b=b,
        t=when,
    )


def receipt(c, bot, data):
    o = _by_payload(c, bot, data["payload"])
    now = clock(c)
    problem = _problem(o, now, data["payer"], data["currency"], data["amount"])
    if not problem and (o.state != "payment_pending" or not o.checkout_id):
        problem = "not_approved"
    when = datetime.fromtimestamp(data["date"], timezone.utc)
    payment = query(
        c,
        """INSERT INTO payments(charge,order_id,bot_id,payer,payload,
        currency,amount,disposition,reason,received_at)
        VALUES(:charge,:oid,:bot,:payer,:payload,:currency,:amount,:status,:reason,:received)
        ON CONFLICT(charge) DO NOTHING RETURNING *""",
        **data,
        oid=o.id if o else None,
        bot=bot,
        status="review" if problem else "applied",
        reason=problem or "valid",
        received=when,
    ).first()
    if not payment:
        old = query(
            c, "SELECT * FROM payments WHERE charge=:id", id=data["charge"]
        ).one()
        if any(
            data[k] != old._mapping[k]
            for k in ("payer", "currency", "amount", "payload")
        ):
            audit(
                c, data["payer"], "receipt_conflict", old.id, "review", "charge_reused"
            )
            return "conflict"
        return "duplicate"
    post(c, payment, when)
    if problem:
        if o and o.state in ("reserved", "payment_pending"):
            transition(c, o, "review", None, now)
        if o and problem in (
            "allocation",
            "amount_or_currency",
            "second_payment",
            "payer",
            "not_approved",
        ):
            query(c, "UPDATE variants SET published=false WHERE id=:v", v=o.variant_id)
            audit(c, 0, "pause_sales", o.variant_id, "review", problem)
        audit(c, 0, "payment_review", payment.id, "review", problem)
        return "review"
    if (
        query(
            c,
            """UPDATE inventory_items SET state='allocated'
            WHERE id=:id AND state='reserved'""",
            id=o.item_id,
        ).rowcount
        != 1
    ):
        raise RuntimeError("Stock changed during capture")
    inventory.movement(c, o.item_id, data["payer"], "allocate", f"order:{o.id}")
    transition(c, o, "paid", data["payer"], now)
    enqueue(c, "deliver", o.id)
    delivery.paid(c, o.id, now)
    return "paid"


def finance(c, user):
    if not roles(c, user) & {"owner", "finance"}:
        raise Denied("finance_required")


def draft_refund(engine, user, payment_id, reason):
    """First step. A draft can never trigger a Telegram API call."""
    reason = label(reason, 200)
    with _transaction(engine) as c:
        finance(c, user)
        p = query(
            c,
            """SELECT p.*,o.public_id FROM payments p LEFT JOIN orders o ON o.id=p.order_id
                   WHERE p.id=:i""",
            i=number(payment_id),
        ).first()
        if not p or p.currency != "XTR":
            raise Invalid("پرداخت استارز پیدا نشد.")
        token = secrets.token_urlsafe(18)
        r = query(
            c,
            """INSERT INTO refunds(payment_id,state,actor,reason,token,created_at)
         VALUES(:p,'draft',:user,:reason,:token,:now) ON CONFLICT(payment_id)
         DO UPDATE SET actor=excluded.actor,reason=excluded.reason,token=excluded.token,
         created_at=excluded.created_at WHERE refunds.state='draft' RETURNING token""",
            p=p.id,
            user=user,
            reason=reason,
            token=token,
            now=clock(c),
        ).first()
        if not r:
            raise Invalid("استرداد قبلاً ثبت شده است. وضعیت را بررسی کنید.")
        audit(c, user, "draft_refund", p.id, "ok", reason)
        return p, token


def confirm_refund(engine, user, token):
    with _transaction(engine) as c:
        finance(c, user)
        r = query(
            c,
            """UPDATE refunds SET state='queued',token=NULL WHERE token=:token AND actor=:user
            AND state='draft' AND created_at>:limit RETURNING payment_id,reason""",
            token=token,
            user=user,
            limit=clock(c) - timedelta(minutes=5),
        ).first()
        if not r:
            raise Invalid("تأیید نامعتبر، منقضی یا قبلاً انجام شده است.")
        block_delivery(c, r.payment_id)
        enqueue(c, "refund", r.payment_id)
        audit(c, user, "confirm_refund", r.payment_id, "ok", r.reason)


def block_delivery(c, pid):
    job = query(
        c,
        """UPDATE outbox SET status='blocked' WHERE kind='deliver' AND status IN ('ready','sending')
        AND reference=(SELECT order_id FROM payments WHERE id=:pid AND disposition='applied')
        RETURNING lease""",
        pid=pid,
    ).first()
    if job and job.lease:
        query(
            c,
            "UPDATE delivery_attempts SET outcome='refund',finished_at=:now WHERE lease=:lease AND outcome IS NULL",
            now=clock(c),
            lease=job.lease,
        )


def complete_refund(c, p, when):
    r = query(
        c,
        """INSERT INTO refunds(payment_id,state,reason,created_at,confirmed_at)
       VALUES(:pid,'confirmed','telegram',:now,:when)
       ON CONFLICT(payment_id) DO UPDATE SET state='confirmed',token=NULL,confirmed_at=excluded.confirmed_at
       WHERE refunds.state<>'confirmed' RETURNING payment_id""",
        pid=p.id,
        now=clock(c),
        when=when,
    ).first()
    if not r:
        return "duplicate"
    post(c, p, when, refund=True)
    block_delivery(c, p.id)
    query(
        c,
        "UPDATE outbox SET status='done' WHERE kind='refund' AND reference=:pid AND status='unknown'",
        pid=p.id,
    )
    if p.order_id:
        o = _order(c, p.order_id)
        if (p.disposition == "applied" and o.state == "paid") or (
            o.state == "review"
            and not query(
                c,
                """SELECT 1 FROM payments p LEFT JOIN refunds r ON r.payment_id=p.id
             WHERE p.order_id=:o AND (r.state IS NULL OR r.state<>'confirmed')""",
                o=o.id,
            ).first()
        ):
            if o.state == "review" and o.stock == "reserved" and not o.released_at:
                # The review payment never bought a license. Keep the unit out of
                # circulation until a stock manager explicitly clears quarantine.
                query(
                    c,
                    "UPDATE allocations SET released_at=:now WHERE order_id=:oid",
                    now=clock(c),
                    oid=o.id,
                )
                query(
                    c,
                    "UPDATE inventory_items SET state='quarantined' WHERE id=:item",
                    item=o.item_id,
                )
                inventory.movement(c, o.item_id, 0, "quarantine", f"review:{o.id}")
            transition(c, o, "refunded", None, clock(c))
            subscriptions.refunded(c, o.id)
    enqueue(c, "notify", p.id)
    audit(c, 0, "refund", p.id, "confirmed", "telegram")
    return "refunded"


def refunded(c, bot, data):
    p = query(
        c,
        "SELECT * FROM payments WHERE bot_id=:bot AND charge=:id",
        bot=bot,
        id=data["charge"],
    ).first()
    if not p:
        return "unmatched_refund"
    if (p.payer, p.amount, p.currency, p.payload) != (
        data["payer"],
        data["amount"],
        data["currency"],
        data["payload"],
    ):
        return "conflict"
    return complete_refund(c, p, datetime.fromtimestamp(data["date"], timezone.utc))


def record(engine, bot, update_id, kind, data):
    """Persist only payment fields needed to replay an authenticated Telegram event."""
    body = json.dumps(data, sort_keys=True, separators=(",", ":"))
    with _transaction(engine) as c:
        query(
            c,
            """INSERT INTO inbox(bot_id,update_id,kind,body,charge,created_at)
            VALUES(:bot,:uid,:k,:b,:charge,:now) ON CONFLICT DO NOTHING""",
            bot=bot,
            uid=update_id,
            k=kind,
            b=body,
            charge=data.get("charge"),
            now=clock(c),
        )
        row = query(
            c,
            "SELECT kind,body,result FROM inbox WHERE bot_id=:bot AND update_id=:uid",
            bot=bot,
            uid=update_id,
        ).one()
        if (row.kind, row.body) != (kind, body):
            raise Invalid("شناسه رویداد تکراری با اطلاعات متفاوت")
        return row.result


def process(engine, bot, update_id):
    with _transaction(engine) as c:
        r = query(
            c,
            "SELECT * FROM inbox WHERE bot_id=:bot AND update_id=:uid" + _lock(c),
            bot=bot,
            uid=update_id,
        ).one()
        if r.result:
            return r.result
        if r.charge and c.dialect.name == "postgresql":
            # Serialize a charge with its reversal even when the refund arrives first.
            query(
                c,
                "SELECT pg_advisory_xact_lock(761404,hashtext(:charge))",
                charge=r.charge,
            )
        handler = {"paid": receipt, "refund": refunded, "checkout": checkout}[r.kind]
        if (
            r.kind == "checkout"
            and (clock(c) - as_datetime(r.created_at)).total_seconds() > 7
        ):
            result = "reject"
        else:
            result = handler(c, bot, json.loads(r.body))
            if r.kind == "paid":
                early = query(
                    c,
                    """SELECT update_id,body FROM inbox WHERE bot_id=:bot AND charge=:charge
                          AND result='unmatched_refund' ORDER BY update_id""",
                    bot=bot,
                    charge=r.charge,
                ).all()
                for old in early:
                    resolved = refunded(c, bot, json.loads(old.body))
                    query(
                        c,
                        "UPDATE inbox SET result=:r WHERE bot_id=:bot AND update_id=:uid",
                        r=resolved,
                        bot=bot,
                        uid=old.update_id,
                    )
        query(
            c,
            "UPDATE inbox SET result=:r,completed_at=:now WHERE bot_id=:bot AND update_id=:uid",
            r=result,
            now=clock(c),
            bot=bot,
            uid=update_id,
        )
        return result
