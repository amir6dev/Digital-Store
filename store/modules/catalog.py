"""Catalog commands and projections. One store in the core schema, only license keys."""

import re
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from store.access import Denied, audit, roles, validate_identity


class Invalid(ValueError):
    """Safe, user-facing validation message."""


def today():
    return datetime.now(timezone.utc).date()


def clock(c):
    if c.dialect.name == "postgresql":
        return c.scalar(text("SELECT clock_timestamp()")).astimezone(timezone.utc)
    return datetime.now(timezone.utc)


def duration(c):
    return timedelta(minutes=c.get_execution_options().get("reservation_minutes", 10))


def label(value, limit=60):
    value = value.strip()
    if not value or len(value) > limit or any(ord(x) < 32 for x in value):
        raise Invalid(f"متن باید بین ۱ و {limit} نویسه و در یک خط باشد.")
    return value


def number(value, minimum=1, maximum=2**63 - 1):
    raw = str(value)
    if len(raw) > 19 or not raw.isdecimal() or not minimum <= int(raw) <= maximum:
        raise Invalid("عدد واردشده معتبر نیست.")
    return int(raw)


def query(c, sql, **params):
    if c.dialect.name == "sqlite":
        params = {
            k: (v.isoformat() if isinstance(v, date) else v) for k, v in params.items()
        }
    return c.execute(text(sql), params)


def require(c, actor):
    if not roles(c, actor) & {"owner", "admin"}:
        raise Denied("role_required")


@contextmanager
def write(engine, actor, action, target=0):
    """Serialize management writes with role changes; never lock during network I/O."""
    validate_identity(actor)
    try:
        with engine.begin() as c:
            if c.dialect.name == "sqlite":
                c.exec_driver_sql("BEGIN IMMEDIATE")
            else:
                query(c, "SELECT id FROM stores WHERE id=1 FOR UPDATE")
            require(c, actor)
            yield c
    except Denied:
        with engine.begin() as c:
            audit(c, actor, action, target, "denied", "role_required")
        raise
    except IntegrityError:
        raise Invalid("شناسه مرتبط معتبر نیست یا رکورد تکراری است.") from None


TABLES = {
    "category": "categories",
    "product": "products",
    "plan": "variants",
    "supplier": "suppliers",
}


def create(engine, actor, kind, *args):
    if kind not in TABLES:
        raise Invalid("نوع نامعتبر است.")
    with write(engine, actor, "new_" + kind) as c:
        if kind in ("category", "supplier"):
            fields = {"title": label(args[0])}
        elif kind == "product":
            fields = {
                "category_id": number(args[0]),
                "title": label(args[1]),
                "description": label(args[2], 600),
            }
        else:
            product, sku, title, days, stars, threshold = args
            if not re.fullmatch(r"[a-zA-Z0-9_-]{1,32}", sku):
                raise Invalid(
                    "شناسه پلن باید شامل حروف انگلیسی، عدد، خط تیره یا زیرخط باشد."
                )
            fields = {
                "product_id": number(product),
                "sku": sku.upper(),
                "title": label(title),
                "duration_days": number(days, 0, 36500),
                "low_stock": number(threshold, 0, 10**8),
            }
        cols = ",".join(fields)
        params = ",".join(":" + k for k in fields)
        key = query(
            c,
            f"INSERT INTO {TABLES[kind]}({cols}) VALUES({params}) RETURNING id",
            **fields,
        ).scalar_one()
        if kind == "plan":
            append_price(c, actor, key, stars, 1)
        audit(c, actor, "new_" + kind, key, "ok", "created")
        return key


def append_price(c, actor, plan, stars, version):
    query(
        c,
        """INSERT INTO variant_prices(variant_id,version,stars,actor)
        VALUES(:plan,:version,:stars,:actor)""",
        plan=plan,
        version=version,
        stars=number(stars, 1, 1_000_000_000),
        actor=actor,
    )


def reprice(engine, actor, plan, stars, expected):
    plan = number(plan)
    with write(engine, actor, "price", plan) as c:
        if c.dialect.name == "postgresql":
            query(c, "SELECT id FROM variants WHERE id=:id FOR UPDATE", id=plan)
        row = query(
            c,
            "SELECT version,stars FROM variant_prices WHERE variant_id=:id ORDER BY version DESC LIMIT 1",
            id=plan,
        ).first()
        if not row or row.version != number(expected):
            raise Invalid("نسخه قیمت قدیمی است. صفحه پلن را دوباره باز کنید.")
        if row.stars == number(stars):
            return row.version
        append_price(c, actor, plan, stars, row.version + 1)
        audit(c, actor, "price", plan, "ok", f"v{row.version + 1}")
        return row.version + 1


def edit(engine, actor, kind, key, field, value):
    key = number(key)
    allowed = {
        "category": {"title", "active"},
        "product": {"title", "description", "active"},
        "supplier": {"title", "active"},
        "plan": {"title", "published", "low_stock"},
    }
    if field not in allowed.get(kind, set()):
        raise Invalid("فیلد غیرمجاز است.")
    if field in ("published", "active"):
        value = bool(number(value, 0, 1))
    elif field == "low_stock":
        value = number(value, 0, 10**8)
    else:
        value = label(value, 600 if field == "description" else 60)
    with write(engine, actor, "edit_" + kind, key) as c:
        if not query(
            c,
            f"UPDATE {TABLES[kind]} SET {field}=:value WHERE id=:key",
            value=value,
            key=key,
        ).rowcount:
            raise Invalid("رکورد پیدا نشد.")
        audit(c, actor, "edit_" + kind, key, "ok", field)


# Only public attributes are projected. Counts exclude pending, expired and held stock.
PLAN_FIELDS = """SELECT v.*,p.category_id,p.title AS product,p.description,
    g.title AS category, g.active AND p.active AND v.published AND s.active AS visible,
    price.stars,price.version"""
PLAN_JOINS = """
    FROM variants v JOIN products p ON p.id=v.product_id
    JOIN categories g ON p.category_id=g.id JOIN stores s ON s.id=g.store_id
    JOIN variant_prices price ON price.variant_id=v.id AND price.version=(
    SELECT max(version) FROM variant_prices WHERE variant_id=v.id)"""
PLANS = (
    PLAN_FIELDS
    + ",coalesce(inv.qty,0) AS qty"
    + PLAN_JOINS
    + """
    LEFT JOIN (SELECT b.variant_id,count(*) AS qty FROM inventory_items i
        JOIN purchase_batches b ON i.batch_id=b.id WHERE b.status='confirmed'
        AND i.state='available' AND (i.expires_on IS NULL OR i.expires_on>:today)
        GROUP BY b.variant_id) inv ON inv.variant_id=v.id"""
)


def reservation_plan(c, variant):
    """Recheck the public offer. Inventory selection does its own locked lookup."""
    if c.dialect.name == "postgresql":
        # Admin price writes lock this variant. Read the new version only after
        # waiting for any concurrent change to the variant or its parents.
        query(
            c,
            """SELECT v.id FROM variants v JOIN products p ON p.id=v.product_id
            JOIN categories g ON p.category_id=g.id WHERE v.id=:v FOR SHARE OF v,p,g""",
            v=variant,
        )
    return (
        query(
            c,
            f"SELECT * FROM ({PLAN_FIELDS}{PLAN_JOINS} WHERE v.id=:v) listing WHERE visible",
            v=variant,
        )
        .mappings()
        .first()
    )


def plans(c, *, manager=None, product=None, key=None, low=False):
    if manager is not None:
        require(c, manager)
    clauses = [] if manager is not None else ["visible"]
    params = {"today": (clock(c) + duration(c)).date()}
    for col, val in (("product_id", product), ("id", key)):
        if val is not None:
            params[col] = number(val)
            clauses.append(f"{col}=:{col}")
    if low:
        clauses.append("qty<=low_stock")
    condition = " AND ".join(clauses) or "true"
    return (
        query(
            c,
            f"SELECT * FROM ({PLANS}) listing WHERE {condition} ORDER BY id",
            **params,
        )
        .mappings()
        .all()
    )
