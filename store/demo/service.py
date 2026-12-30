"""Demo only. All writes serialize within one small store."""

from uuid import uuid4

from sqlalchemy import text

from store.infra.db import check_schema


class Store:
    def __init__(self, engine, settings):
        self.settings = settings
        self.engine = engine
        self.admins = frozenset(settings.admin_ids)

    def run(self, user, action="catalog", key=0, request=None):
        if not self.settings.demo:
            raise PermissionError("Demo disabled")
        with self.engine.begin() as conn:

            def sql(query, **args):
                if conn.dialect.name == "sqlite":
                    query = query.replace("clock_timestamp()", "CURRENT_TIMESTAMP")
                return conn.execute(text(query), args)

            # Transaction-scoped lock. Unique indexes independently enforce allocation.
            if conn.dialect.name == "sqlite":
                sql("BEGIN IMMEDIATE")
            else:
                sql("SELECT pg_advisory_xact_lock(761401)")
            check_schema(conn, self.settings)
            sql(
                "UPDATE orders SET state='expired' WHERE state='held' AND expires<=clock_timestamp()"
            )
            if action == "add":
                if user not in self.admins:
                    raise PermissionError
                return sql(
                    """INSERT INTO units(plan,code,added_by)
                    SELECT id,:code,:user FROM plans WHERE id=:key RETURNING id""",
                    user=user,
                    key=key,
                    code="DEMO-" + uuid4().hex,
                ).scalar()
            if action == "catalog":
                return (
                    sql("""SELECT p.*, count(u.id) FILTER(WHERE o.id IS NULL) AS available
                FROM plans p LEFT JOIN units u ON u.plan=p.id
                LEFT JOIN orders o ON o.unit=u.id AND o.state IN ('held','issued')
                GROUP BY p.id ORDER BY p.id""")
                    .mappings()
                    .all()
                )
            if action == "reserve":
                if not request:
                    raise ValueError("Missing request identifier")
                prior = sql(
                    """SELECT id FROM orders WHERE buyer=:user AND
                    (request_id=:req OR state='held') ORDER BY (request_id=:req) DESC LIMIT 1""",
                    user=user,
                    req=request,
                ).scalar()
                if prior:
                    return prior
                return sql(
                    """INSERT INTO orders(buyer,unit,price,request_id,state)
                    SELECT :user,u.id,p.stars,:req,'held' FROM units u JOIN plans p ON p.id=u.plan
                    WHERE p.id=:key AND NOT EXISTS
                    (SELECT 1 FROM orders WHERE unit=u.id AND state IN ('held','issued'))
                    ORDER BY u.id LIMIT 1 RETURNING id""",
                    user=user,
                    key=key,
                    req=request,
                ).scalar()
            if action in ("cancel", "issue"):
                sql(
                    """UPDATE orders SET state=:state WHERE id=:key AND buyer=:user
                AND state='held' AND expires>clock_timestamp()""",
                    key=key,
                    user=user,
                    state="issued" if action == "issue" else "cancelled",
                )
            if action not in ("issue", "cancel", "history", "detail"):
                raise ValueError(action)
            return (
                sql(
                    """SELECT o.id,o.price,o.state,p.title,
                CASE WHEN o.state='issued' THEN u.code END AS code
                FROM orders o JOIN units u ON u.id=o.unit JOIN plans p ON p.id=u.plan
                WHERE o.buyer=:user AND (:history OR o.id=:key)
                ORDER BY o.id DESC LIMIT 10""",
                    user=user,
                    key=key,
                    history=action == "history",
                )
                .mappings()
                .all()
            )
