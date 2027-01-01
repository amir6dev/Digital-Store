"""One reusable delivery job per paid allocation. Never select new stock here."""

import re
from datetime import timedelta

from store.access import Denied, audit, roles, validate_identity
from store.modules import subscriptions
from store.modules.catalog import Invalid, clock, number, query, write
from store.modules.orders import _lock, _transaction

# No buyer, destination, stock identifier or document is taken from a callback.
ENTITLED = """
 FROM orders o JOIN order_items t ON t.order_id=o.id
 JOIN memberships m ON m.id=o.buyer_id JOIN users u ON u.id=m.user_id
 JOIN stores s ON s.id=m.store_id
 JOIN allocations a ON a.order_id=o.id JOIN inventory_items i ON i.id=a.item_id
 JOIN purchase_batches b ON b.id=i.batch_id AND b.variant_id=t.variant_id
 JOIN payments p ON p.order_id=o.id AND p.disposition='applied' AND p.payer=u.telegram_id
 LEFT JOIN refunds r ON r.payment_id=p.id
 LEFT JOIN manual_tasks mt ON mt.order_id=o.id
 LEFT JOIN order_files f ON f.order_id=o.id AND f.variant_id=t.variant_id
 LEFT JOIN documents d ON d.variant_id=f.variant_id AND d.version=f.version
 WHERE o.state='paid' AND m.active AND s.active AND s.id=1 AND i.state='allocated'
 AND a.released_at IS NULL AND (r.state IS NULL OR r.state='draft')"""


def configure(engine, actor, variant, kind, file_id=None):
    variant = number(variant)
    if kind not in ("manual", "file", "license") or (kind == "file") != bool(file_id):
        raise Invalid("روش تحویل معتبر نیست.")
    if file_id and not re.fullmatch(r"[a-zA-Z0-9_-]{5,1024}", file_id):
        raise Invalid("شناسه فایل تلگرام معتبر نیست.")
    with write(engine, actor, "delivery_method", variant) as c:
        if "owner" not in roles(c, actor):
            raise Denied("owner_required")
        v = query(c, "SELECT * FROM variants WHERE id=:v" + _lock(c), v=variant).first()
        if not v or v.published:
            raise Invalid("ابتدا انتشار پلن را متوقف کنید.")
        if (
            v.delivery_kind != kind
            and query(
                c, "SELECT 1 FROM purchase_batches WHERE variant_id=:v", v=variant
            ).first()
        ):
            raise Invalid("پس از ثبت موجودی، برای تغییر روش تحویل پلن جدید بسازید.")
        version = None
        if file_id:
            version = query(
                c,
                "SELECT coalesce(max(version),0)+1 FROM documents WHERE variant_id=:v",
                v=variant,
            ).scalar_one()
            query(
                c,
                """INSERT INTO documents(variant_id,version,file_id)
            VALUES(:v,:version,:file)""",
                v=variant,
                version=version,
                file=file_id,
            )
        query(
            c,
            "UPDATE variants SET delivery_kind=:k,file_version=:ver WHERE id=:v",
            v=variant,
            k=kind,
            ver=version,
        )
        audit(c, actor, "delivery_method", variant, "ok", kind)
        return version


def paid(c, oid, now):
    if (
        query(
            c, "SELECT delivery FROM order_items WHERE order_id=:oid", oid=oid
        ).scalar()
        == "manual"
    ):
        due = now + timedelta(hours=24)
        query(
            c,
            "INSERT INTO manual_tasks(order_id,due_at,alert_after) VALUES(:oid,:due,:due)",
            oid=oid,
            due=due,
        )
        query(
            c,
            "UPDATE outbox SET status='blocked' WHERE kind='deliver' AND reference=:oid",
            oid=oid,
        )


def job_for_update(c, oid):
    return query(
        c,
        "SELECT * FROM outbox WHERE kind='deliver' AND reference=:oid" + _lock(c),
        oid=oid,
    ).first()


def resend(engine, actor, oid, request, *, staff=False):
    validate_identity(actor)
    oid = number(oid)
    if not request or len(request) > 128:
        raise Invalid("دوباره از تاریخچه سفارش اقدام کنید.")
    with _transaction(engine) as c:
        job = job_for_update(c, oid)
        recipient = query(
            c,
            "SELECT u.telegram_id"
            + ENTITLED
            + """ AND o.id=:oid
            AND (t.delivery<>'manual' OR mt.activated_at IS NOT NULL)""",
            oid=oid,
        ).scalar()
        if (
            not job
            or not recipient
            or (not staff and recipient != actor)
            or (staff and not roles(c, actor) & {"owner", "support"})
        ):
            raise Denied("resend_denied")
        now = clock(c)
        if job.status in ("ready", "sending"):
            return False
        if query(
            c,
            "SELECT 1 FROM resend_requests WHERE order_id=:oid AND requested_at>:cut",
            oid=oid,
            cut=now - timedelta(minutes=1),
        ).first():
            raise Invalid("برای ارسال مجدد یک دقیقه صبر کنید.")
        if not query(
            c,
            """INSERT INTO resend_requests(request_id,order_id,actor,requested_at)
          VALUES(:req,:oid,:actor,:now) ON CONFLICT DO NOTHING RETURNING actor""",
            req=request,
            oid=oid,
            actor=actor,
            now=now,
        ).first():
            return False
        query(
            c,
            "UPDATE outbox SET status='ready',lease=NULL,attempts=0,available_at=:now WHERE id=:id",
            now=now,
            id=job.id,
        )
        audit(c, actor, "resend", oid, "queued", "staff" if staff else "buyer")
        return True


def manual(engine, actor, oid, *, proof=None, assign=None):
    oid = number(oid)
    with _transaction(engine) as c:
        job = job_for_update(c, oid)
        task = query(
            c,
            "SELECT mt.order_id,mt.operator_id,mt.activated_at"
            + ENTITLED
            + " AND mt.order_id=:oid",
            oid=oid,
        ).first()
        privileges = roles(c, actor)
        if not job or not task or task.activated_at:
            raise Denied("manual_unavailable")
        if proof is not None:
            if "operator" not in privileges or actor != task.operator_id:
                raise Denied("not_assigned")
            if not re.fullmatch(r"[a-zA-Z0-9_.-]{3,80}", proof):
                raise Invalid("مرجع فعال‌سازی باید ۳ تا ۸۰ نویسه باشد.")
            now = clock(c)
            query(
                c,
                "UPDATE manual_tasks SET proof=:proof,activated_at=:now WHERE order_id=:oid",
                proof=proof,
                now=now,
                oid=oid,
            )
            query(
                c,
                "UPDATE outbox SET status='ready',available_at=:now WHERE id=:id",
                id=job.id,
                now=now,
            )
            subscriptions.activate(c, oid, now)
            audit(c, actor, "manual", oid, "ok", "activated")
        else:
            if assign is None:
                if "operator" not in privileges or task.operator_id is not None:
                    raise Denied("cannot_claim")
                assign = actor
            elif "owner" not in privileges or "operator" not in roles(
                c, number(assign)
            ):
                raise Denied("cannot_assign")
            query(
                c,
                "UPDATE manual_tasks SET operator_id=:who WHERE order_id=:oid",
                who=assign,
                oid=oid,
            )
            audit(c, actor, "manual", oid, "assigned", str(assign))


def queue(engine, actor, page=0, *, tasks=False):
    with engine.connect() as c:
        rights = roles(c, actor)
        if not rights & ({"owner", "operator"} if tasks else {"owner", "support"}):
            raise Denied("queue_denied")
        condition = (
            "mt.order_id IS NOT NULL AND mt.activated_at IS NULL"
            if tasks
            else "j.status<>'done'"
        )
        if tasks and "owner" not in rights:
            condition += " AND (mt.operator_id IS NULL OR mt.operator_id=:actor)"
        return query(
            c,
            f"""SELECT o.id,o.public_id,t.delivery,j.status,j.attempts,mt.operator_id,
            mt.due_at,mt.activated_at,mt.due_at<:now AS overdue,
            paid.created_at AS paid_at,
            CASE WHEN mt.operator_id=:actor THEN t.sku END AS assigned_sku
            FROM orders o JOIN order_items t ON t.order_id=o.id
            JOIN order_events paid ON paid.order_id=o.id AND paid.event='paid'
            JOIN outbox j ON j.kind='deliver' AND j.reference=o.id
            LEFT JOIN manual_tasks mt ON mt.order_id=o.id
            WHERE o.state='paid' AND {condition}
            AND NOT EXISTS(SELECT 1 FROM payments p JOIN refunds r ON r.payment_id=p.id
                WHERE p.order_id=o.id AND p.disposition='applied' AND r.state<>'draft')
            ORDER BY paid.created_at,o.id LIMIT 11 OFFSET :n""",
            actor=actor,
            now=clock(c),
            n=10 * number(page, 0, 10**7),
        ).all()


def progress(engine, user, oid):
    with engine.connect() as c:
        return query(
            c,
            """SELECT j.status,mt.due_at,mt.activated_at,f.version,
          (r.state IS NOT NULL AND r.state<>'draft') AS reversing
          FROM outbox j JOIN orders o ON o.id=j.reference JOIN memberships m ON m.id=o.buyer_id
          JOIN users u ON u.id=m.user_id JOIN payments p ON p.order_id=o.id AND p.disposition='applied'
          LEFT JOIN refunds r ON r.payment_id=p.id LEFT JOIN manual_tasks mt ON mt.order_id=o.id
          LEFT JOIN order_files f ON f.order_id=o.id
          WHERE j.kind='deliver' AND o.id=:oid AND o.state='paid' AND m.active AND u.telegram_id=:user""",
            oid=oid,
            user=user,
        ).first()
