"""One private, server-issued confirmation per quote. No payment or delivery here."""

import json
import re
import secrets
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import NamedTuple

from sqlalchemy.engine import RowMapping

from store.access import Denied, member, validate_identity
from store.modules import catalog, inventory
from store.modules.catalog import Invalid, clock, duration, number, query

TERMS_VERSION = 1
QUOTE_TTL = timedelta(minutes=15)
ACTIVE = "state IN ('reserved','payment_pending')"
DETAIL = """SELECT o.id,o.public_id,o.state,o.created_at,o.expires_at,o.terms_version,
    i.variant_id,i.sku,i.product,i.title,i.description,i.duration_days,
    i.delivery,i.currency,i.stars,i.price_version
    FROM orders o JOIN order_items i ON i.order_id=o.id
    WHERE o.buyer_id=:buyer"""


class Result(NamedTuple):
    status: str
    order: RowMapping | None = None
    plan: RowMapping | None = None
    token: str | None = None
    variant_id: int | None = None


def as_datetime(value):
    return value if isinstance(value, datetime) else datetime.fromisoformat(value)


def _lock(c, *, skip=False):
    if c.dialect.name != "postgresql":
        return ""
    return " FOR UPDATE SKIP LOCKED" if skip else " FOR UPDATE"


@contextmanager
def _transaction(engine):
    with engine.begin() as c:
        if c.dialect.name == "sqlite":
            c.exec_driver_sql("BEGIN IMMEDIATE")
        yield c


@contextmanager
def _buyer(engine, user):
    validate_identity(user)
    with _transaction(engine) as c:
        # Only competing actions by the same buyer wait on this lock. Stock
        # contention is resolved independently by the inventory row lock.
        if c.dialect.name == "postgresql":
            query(c, "SELECT pg_advisory_xact_lock(:key)", key=-user)
        buyer = query(
            c,
            """SELECT m.id FROM memberships m JOIN users u ON u.id=m.user_id
            WHERE m.store_id=1 AND m.active AND u.telegram_id=:user""",
            user=user,
        ).scalar()
        if buyer is None:
            buyer = member(c, user)
        active = query(
            c,
            f"""SELECT id,state,expires_at FROM orders
            WHERE buyer_id=:buyer AND {ACTIVE}"""
            + _lock(c),
            buyer=buyer,
        ).first()
        if active and active.state == "reserved":
            now = clock(c)
            if as_datetime(active.expires_at) <= now:
                _release(c, active.id, now, None)
                active = None
        yield c, buyer, active.id if active else None


def _detail(c, buyer, oid):
    return query(c, DETAIL + " AND o.id=:oid", buyer=buyer, oid=oid).mappings().one()


def _event(c, oid, state, now, actor):
    query(
        c,
        """INSERT INTO order_events(order_id,event,created_at,actor)
        VALUES(:oid,:state,:now,:actor)""",
        oid=oid,
        state=state,
        now=now,
        actor=actor,
    )


def _release(c, oid, now, actor):
    # Caller holds the order lock. Never release a payment in review.
    state = "expired" if actor is None else "cancelled"
    if (
        query(
            c,
            "UPDATE orders SET state=:state WHERE id=:oid AND state='reserved'",
            state=state,
            oid=oid,
        ).rowcount
        != 1
    ):
        raise RuntimeError("Order is no longer reserved")
    inventory.release_order(
        c, oid, now, actor or 0, "expire" if actor is None else "cancel"
    )
    _event(c, oid, state, now, actor)


def expire_due(engine, limit=100):
    """The indexed deadline is the durable queue, including after restarts."""
    limit = number(limit, 1, 1000)
    with _transaction(engine) as c:
        now = clock(c)
        due = (
            query(
                c,
                """SELECT id FROM orders WHERE state='reserved' AND expires_at<=:now
            ORDER BY expires_at,id LIMIT :n"""
                + _lock(c, skip=True),
                now=now,
                n=limit,
            )
            .scalars()
            .all()
        )
        for oid in due:
            _release(c, oid, now, None)
        query(
            c,
            """DELETE FROM reservation_requests WHERE result IS NULL AND token IN
          (SELECT token FROM reservation_requests WHERE result IS NULL AND valid_until<=:now
            ORDER BY valid_until LIMIT :n"""
            + _lock(c, skip=True)
            + ")",
            now=now,
            n=limit,
        )
        return len(due)


def _pending_activation(c, buyer, p):
    if p.get("term_unit"):
        return query(
            c,
            """SELECT o.id FROM orders o JOIN order_terms t ON t.order_id=o.id
            JOIN order_items i ON i.order_id=o.id LEFT JOIN renewals r ON r.order_id=o.id
            WHERE o.buyer_id=:buyer AND i.variant_id=:v AND o.state='paid' AND r.order_id IS NULL
            ORDER BY o.id DESC LIMIT 1""",
            buyer=buyer,
            v=p.id,
        ).scalar()


def _quote(p, c, buyer):
    # Keep unexpired one-time quotes from core005 compatible.
    terms = []
    if p.get("term_unit"):
        end = query(
            c,
            "SELECT ends_at FROM subscriptions WHERE buyer_id=:buyer AND variant_id=:v",
            buyer=buyer,
            v=p.id,
        ).scalar()
        terms = [
            p.term_unit,
            p.term_count,
            as_datetime(end).isoformat() if end else None,
        ]

    return json.dumps(
        [
            p.id,
            p.sku,
            p.product,
            p.title,
            p.description,
            p.duration_days,
            p.version,
            p.stars,
            p.get("delivery_kind", "license"),
            p.get("file_version"),
            *terms,
            TERMS_VERSION,
            duration(c).total_seconds(),
        ],
        ensure_ascii=False,
    )


def prepare(engine, user, variant):
    """Show current terms and issue a buyer-bound token, without claiming stock."""
    with _buyer(engine, user) as (c, buyer, active):
        if active:
            return Result("existing", _detail(c, buyer, active))
        plans = catalog.plans(c, key=number(variant))
        if not plans:
            return Result("unavailable")
        p = plans[0]
        pending = _pending_activation(c, buyer, p)
        if pending:
            return Result("existing", _detail(c, buyer, pending))
        if not p.qty:
            return Result("sold_out", variant_id=p.id)
        token = secrets.token_hex(16)
        query(
            c,
            """INSERT INTO reservation_requests(token,buyer_id,variant_id,quote,valid_until)
            VALUES(:token,:buyer,:v,:quote,:until)""",
            token=token,
            buyer=buyer,
            v=p.id,
            quote=_quote(p, c, buyer),
            until=clock(c) + QUOTE_TTL,
        )
        return Result("quote", plan=p, token=token)


def _create(c, buyer, user, p, item, now, deadline):
    oid = query(
        c,
        """INSERT INTO orders(public_id,buyer_id,state,terms_version,created_at,expires_at)
        VALUES(:ref,:buyer,'reserved',:terms,:now,:deadline) RETURNING id""",
        ref=secrets.token_hex(8).upper(),
        buyer=buyer,
        terms=TERMS_VERSION,
        now=now,
        deadline=deadline,
    ).scalar_one()
    query(
        c,
        """INSERT INTO order_items(order_id,variant_id,sku,product,title,description,
        duration_days,delivery,currency,stars,price_version)
        VALUES(:oid,:variant,:sku,:product,:title,:description,:days,:kind,'XTR',:stars,:version)""",
        oid=oid,
        variant=p.id,
        sku=p.sku,
        product=p.product,
        title=p.title,
        description=p.description,
        days=p.duration_days,
        kind=p.get("delivery_kind", "license"),
        stars=p.stars,
        version=p.version,
    )
    if p.get("term_unit"):
        query(
            c,
            "INSERT INTO order_terms(order_id,term_unit,term_count) VALUES(:oid,:unit,:n)",
            oid=oid,
            unit=p.term_unit,
            n=p.term_count,
        )
    if p.get("delivery_kind") == "file":
        query(
            c,
            "INSERT INTO order_files(order_id,variant_id,version) VALUES(:oid,:v,:ver)",
            oid=oid,
            v=p.id,
            ver=p.file_version,
        )
    query(
        c,
        "INSERT INTO allocations(order_id,item_id,reserved_at) VALUES(:oid,:item,:now)",
        oid=oid,
        item=item,
        now=now,
    )
    inventory.movement(c, item, user, "reserve", f"order:{oid}")
    _event(c, oid, "reserved", now, user)
    return oid


def reserve(engine, user, token):
    if not isinstance(token, str) or not re.fullmatch("[a-f0-9]{32}", token):
        raise Invalid("دکمه تأیید معتبر نیست.")
    with _buyer(engine, user) as (c, buyer, active):
        req = query(
            c,
            """SELECT variant_id,quote,valid_until,result,order_id
            FROM reservation_requests WHERE token=:token AND buyer_id=:buyer"""
            + _lock(c),
            token=token,
            buyer=buyer,
        ).first()
        if not req:
            return Result("stale")
        if req.result:
            return Result(
                req.result,
                _detail(c, buyer, req.order_id) if req.order_id else None,
                variant_id=req.variant_id,
            )

        def finish(status, oid=None):
            query(
                c,
                """UPDATE reservation_requests SET result=:status,order_id=:oid
                WHERE token=:token AND buyer_id=:buyer""",
                status=status,
                oid=oid,
                token=token,
                buyer=buyer,
            )
            return Result(
                status,
                _detail(c, buyer, oid) if oid else None,
                variant_id=req.variant_id,
            )

        if active:
            return finish("existing", active)
        p = catalog.reservation_plan(c, req.variant_id)
        now = clock(c)
        if as_datetime(req.valid_until) <= now:
            return finish("stale")
        if not p:
            return finish("unavailable")
        pending = _pending_activation(c, buyer, p)
        if pending:
            return finish("existing", pending)
        if req.quote != _quote(p, c, buyer):
            return finish("changed")
        deadline = now + duration(c)
        item = inventory.take_for_order(c, p.id, deadline)
        if item is None:
            return finish("sold_out")
        oid = _create(c, buyer, user, p, item, now, deadline)
        return finish("reserved", oid)


def cancel(engine, user, oid):
    oid = number(oid)
    with _buyer(engine, user) as (c, buyer, active):
        row = (
            query(c, DETAIL + " AND o.id=:oid", buyer=buyer, oid=oid).mappings().first()
        )
        if not row:
            raise Denied("order_not_found")
        if oid == active and row.state == "reserved":
            now = clock(c)
            _release(c, oid, now, user if as_datetime(row.expires_at) > now else None)
        return _detail(c, buyer, oid)


def history(engine, user, page=0):
    with _buyer(engine, user) as (c, buyer, _):
        return (
            query(
                c,
                DETAIL + " ORDER BY o.id DESC LIMIT 11 OFFSET :offset",
                buyer=buyer,
                offset=number(page, 0, 10**7) * 10,
            )
            .mappings()
            .all()
        )


def detail(engine, user, oid):
    with _buyer(engine, user) as (c, buyer, _):
        result = (
            query(c, DETAIL + " AND o.id=:oid", buyer=buyer, oid=number(oid))
            .mappings()
            .first()
        )
        if not result:
            raise Denied("order_not_found")
        return result


def latest(c, user):
    """Use the buyer index to keep history reachable even with no visible catalog."""
    validate_identity(user)
    return query(
        c,
        """SELECT o.id,o.state,o.expires_at,i.title FROM orders o
        JOIN order_items i ON i.order_id=o.id
        JOIN memberships m ON o.buyer_id=m.id JOIN users u ON u.id=m.user_id
        WHERE u.telegram_id=:user AND m.active AND m.store_id=1
        ORDER BY o.id DESC LIMIT 1""",
        user=user,
    ).first()
