"""An opt-in plan has one timeline per buyer, extended only by paid activations."""

from calendar import monthrange
from datetime import timedelta, timezone

from store.access import Denied, audit, roles, validate_identity
from store.modules.catalog import Invalid, clock, number, query, write
from store.modules.orders import _lock, _transaction, as_datetime

OFFSETS = (7, 3, 1, 0)


def configure(engine, actor, variant, unit, count):
    variant = number(variant)
    if unit not in ("day", "month"):
        raise Invalid("واحد مدت باید day یا month باشد.")
    count = number(count, 1, 120 if unit == "month" else 3650)
    with write(engine, actor, "subscription_terms", variant) as c:
        if "owner" not in roles(c, actor):
            raise Denied("owner_required")
        v = query(
            c, "SELECT published FROM variants WHERE id=:v" + _lock(c), v=variant
        ).first()
        if (
            not v
            or v.published
            or query(
                c, "SELECT 1 FROM order_items WHERE variant_id=:v LIMIT 1", v=variant
            ).first()
        ):
            raise Invalid(
                "پلن باید مخفی و بدون سفارش قبلی باشد. در صورت نیاز پلن تازه بسازید."
            )
        query(
            c,
            "UPDATE variants SET term_unit=:unit,term_count=:n WHERE id=:v",
            unit=unit,
            n=count,
            v=variant,
        )
        audit(c, actor, "subscription_terms", variant, "ok", f"{count} {unit}")


def advance(start, unit, count):
    """Fixed 24-hour days or Gregorian months, clamped in UTC."""
    start = start.astimezone(timezone.utc)
    if unit == "day":
        return start + timedelta(days=count)
    if unit != "month":
        raise ValueError("Invalid period")
    year, idx = divmod(start.year * 12 + start.month - 1 + count, 12)
    return start.replace(
        year=year, month=idx + 1, day=min(start.day, monthrange(year, idx + 1)[1])
    )


def _schedule(c, sid, end, enabled, now):
    query(
        c,
        """UPDATE reminders SET status='cancelled',lease=NULL
        WHERE subscription_id=:sid AND status IN ('ready','sending')""",
        sid=sid,
    )
    if not end or not enabled:
        return
    for offset in OFFSETS:
        due = end - timedelta(days=offset)
        if due <= now:
            continue
        query(
            c,
            """INSERT INTO reminders(subscription_id,ends_at,offset_days,due_at,available_at,status)
            VALUES(:sid,:end,:offset,:due,:due,'ready')
            ON CONFLICT(subscription_id,ends_at,offset_days) DO UPDATE
            SET status='ready',available_at=excluded.due_at,attempts=0
            WHERE reminders.status='cancelled'""",
            sid=sid,
            end=end,
            offset=offset,
            due=due,
        )


def _locked(c, sid):
    return query(
        c, "SELECT * FROM subscriptions WHERE id=:sid" + _lock(c), sid=sid
    ).one()


def _rebuild(c, sub, now):
    # Replaying only non-refunded orders also handles an older period being refunded.
    periods = query(
        c,
        """SELECT r.activated_at,t.term_unit,t.term_count FROM renewals r
        JOIN order_terms t ON t.order_id=r.order_id JOIN orders o ON o.id=r.order_id
        WHERE r.subscription_id=:sid AND o.state='paid' ORDER BY r.activated_at,r.order_id""",
        sid=sub.id,
    )
    start = end = None
    for row in periods:
        active = as_datetime(row.activated_at)
        if end is None or active > end:
            start = end = active
        end = advance(end, row.term_unit, row.term_count)
    query(
        c,
        "UPDATE subscriptions SET starts_at=:start,ends_at=:end WHERE id=:sid",
        start=start,
        end=end,
        sid=sub.id,
    )
    _schedule(c, sub.id, end, sub.reminders, now)


def activate(c, oid, now):
    """Called under the delivery job lock in the transaction recording activation."""
    row = query(
        c,
        """SELECT o.buyer_id,i.variant_id FROM orders o
        JOIN order_items i ON i.order_id=o.id JOIN order_terms t ON t.order_id=o.id
        JOIN payments p ON p.order_id=o.id AND p.disposition='applied'
        LEFT JOIN refunds f ON f.payment_id=p.id
        LEFT JOIN manual_tasks m ON m.order_id=o.id
        JOIN outbox j ON j.kind='deliver' AND j.reference=o.id
        WHERE o.id=:oid AND o.state='paid' AND (f.state IS NULL OR f.state='draft')
        AND ((i.delivery='manual' AND m.activated_at IS NOT NULL)
        OR (i.delivery<>'manual' AND j.status='done'))""",
        oid=oid,
    ).first()
    if not row:
        return False
    query(
        c,
        """INSERT INTO subscriptions(buyer_id,variant_id) VALUES(:buyer,:v)
        ON CONFLICT(buyer_id,variant_id) DO NOTHING""",
        buyer=row.buyer_id,
        v=row.variant_id,
    )
    sub = query(
        c,
        "SELECT * FROM subscriptions WHERE buyer_id=:buyer AND variant_id=:v"
        + _lock(c),
        buyer=row.buyer_id,
        v=row.variant_id,
    ).one()
    if not query(
        c,
        """INSERT INTO renewals(order_id,subscription_id,activated_at)
        VALUES(:oid,:sid,:now) ON CONFLICT DO NOTHING RETURNING order_id""",
        oid=oid,
        sid=sub.id,
        now=now,
    ).first():
        return False
    _rebuild(c, sub, now)
    return True


def refunded(c, oid):
    sid = query(
        c, "SELECT subscription_id FROM renewals WHERE order_id=:oid", oid=oid
    ).scalar()
    if sid:
        _rebuild(c, _locked(c, sid), clock(c))


OWNED = """SELECT s.*,v.title,v.sku,v.published AND p.active AND g.active AS published,v.term_unit,v.term_count,p.title AS product,
    s.ends_at>:now AS active
    FROM subscriptions s JOIN variants v ON v.id=s.variant_id JOIN products p ON p.id=v.product_id JOIN categories g ON g.id=p.category_id
    JOIN memberships m ON m.id=s.buyer_id JOIN users u ON u.id=m.user_id JOIN stores st ON st.id=m.store_id
    WHERE st.id=1 AND st.active AND m.active AND u.telegram_id=:user AND s.ends_at IS NOT NULL"""


def listing(engine, user, page=0):
    validate_identity(user)
    with engine.connect() as c:
        return query(
            c,
            OWNED + " ORDER BY s.ends_at DESC,s.id LIMIT 11 OFFSET :n",
            user=user,
            now=clock(c),
            n=10 * number(page, 0, 10**7),
        ).all()


def _owned(c, user, sid):
    validate_identity(user)
    row = query(
        c, OWNED + " AND s.id=:sid", user=user, sid=number(sid), now=clock(c)
    ).first()
    if not row:
        raise Denied("subscription_unavailable")
    return row


def detail(engine, user, sid):
    with engine.connect() as c:
        return _owned(c, user, sid)


def preference(engine, user, sid, enabled):
    if type(enabled) is not bool:
        raise Invalid("تنظیم یادآوری نامعتبر است.")
    with _transaction(engine) as c:
        row = _owned(c, user, sid)
        sub = _locked(c, row.id)
        if bool(sub.reminders) == enabled or not sub.ends_at:
            return
        query(
            c,
            "UPDATE subscriptions SET reminders=:flag WHERE id=:sid",
            flag=enabled,
            sid=sub.id,
        )
        _schedule(c, sub.id, as_datetime(sub.ends_at), enabled, clock(c))
        audit(
            c,
            user,
            "subscription_reminders",
            sub.id,
            "ok",
            "enabled" if enabled else "disabled",
        )


def order_info(engine, user, oid):
    validate_identity(user)
    with engine.connect() as c:
        return query(
            c,
            """SELECT t.*,r.subscription_id FROM order_terms t JOIN orders o ON o.id=t.order_id
            JOIN memberships m ON m.id=o.buyer_id JOIN users u ON u.id=m.user_id
            LEFT JOIN renewals r ON r.order_id=o.id
            WHERE t.order_id=:oid AND u.telegram_id=:user AND m.active AND m.store_id=1""",
            oid=oid,
            user=user,
        ).first()
