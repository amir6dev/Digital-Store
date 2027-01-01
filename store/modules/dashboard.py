"""Read-only, all-time reporting for the store owner and finance role."""

from collections import defaultdict
from contextlib import contextmanager
from dataclasses import dataclass

from store.modules.catalog import PLANS, clock, duration, number, query
from store.modules.payments import finance


@dataclass
class Cost:
    units: int = 0
    purchased: int = 0
    allocated: int = 0


@contextmanager
def _snapshot(engine, user):
    with engine.begin() as c:
        if c.dialect.name == "postgresql":
            c.exec_driver_sql(
                "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"
            )
        else:
            c.exec_driver_sql("BEGIN")
        finance(c, user)
        yield c


BATCHES = """SELECT b.id,b.currency,b.purchased_on,b.unit_cost_micros,v.sku,s.title AS supplier,
    count(i.id) AS units, sum(CASE WHEN i.state='allocated' THEN 1 ELSE 0 END) AS allocated
    FROM purchase_batches b JOIN inventory_items i ON i.batch_id=b.id
    JOIN variants v ON v.id=b.variant_id JOIN suppliers s ON s.id=b.supplier_id
    WHERE b.status='confirmed'
    GROUP BY b.id,b.currency,b.purchased_on,b.unit_cost_micros,v.sku,s.title"""

SALES = """SELECT count(*) AS sold,coalesce(sum(p.amount),0) AS gross,
    coalesce(sum(CASE WHEN r.state='confirmed' THEN p.amount ELSE 0 END),0) AS refunded,
    count(CASE WHEN r.state='confirmed' THEN 1 END) AS reversals
    FROM payments p LEFT JOIN refunds r ON r.payment_id=p.id
    WHERE p.disposition='applied' AND p.currency='XTR'"""


def summary(engine, user):
    with _snapshot(engine, user) as c:
        now = clock(c)
        sales = query(c, SALES).one()
        costs = defaultdict(Cost)
        # Python integer arithmetic keeps large batch totals exact on SQLite too.
        for batch in query(c, BATCHES):
            cost = costs[batch.currency]
            cost.units += batch.units
            cost.purchased += batch.units * batch.unit_cost_micros
            cost.allocated += batch.allocated * batch.unit_cost_micros
        counts = query(
            c,
            f"""SELECT
         (SELECT count(*) FROM subscriptions WHERE ends_at>:now) AS active,
         (SELECT count(*) FROM tickets WHERE state<>'closed') AS tickets,
         (SELECT count(*) FROM ({PLANS}) listing WHERE qty<=low_stock) AS low,
         (SELECT count(*) FROM orders o JOIN outbox j ON j.reference=o.id AND j.kind='deliver'
            WHERE o.state='paid' AND j.status<>'done'
            AND NOT EXISTS(SELECT 1 FROM payments p JOIN refunds r ON r.payment_id=p.id
                WHERE p.order_id=o.id AND p.disposition='applied' AND r.state<>'draft')) AS pending,
         (SELECT count(*) FROM payments p LEFT JOIN refunds r ON r.payment_id=p.id
            WHERE p.disposition='review' AND (r.state IS NULL OR r.state<>'confirmed')) AS review""",
            now=now,
            today=(now + duration(c)).date(),
        ).one()
        return sales, dict(sorted(costs.items())), counts


def breakdown(engine, user, view, page=0):
    offset = number(page, 0, 10**7) * 10
    with _snapshot(engine, user) as c:
        options = {
            "purchases": BATCHES + " ORDER BY b.purchased_on DESC,b.id DESC",
            "shortages": f"""SELECT sku,title,qty,low_stock FROM ({PLANS}) listing
                WHERE qty<=low_stock ORDER BY qty-low_stock,id""",
            "sales": """SELECT i.sku,count(*) AS sold,sum(p.amount) AS gross,
                sum(CASE WHEN r.state='confirmed' THEN p.amount ELSE 0 END) AS refunded
                FROM payments p JOIN order_items i ON i.order_id=p.order_id
                LEFT JOIN refunds r ON r.payment_id=p.id WHERE p.disposition='applied' AND p.currency='XTR'
                GROUP BY i.sku ORDER BY gross DESC,i.sku""",
        }
        return query(
            c,
            options[view] + " LIMIT 11 OFFSET :n",
            n=offset,
            today=(clock(c) + duration(c)).date(),
        ).all()
