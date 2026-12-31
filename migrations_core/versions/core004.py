"""Private Stars invoices, payment inbox, double-entry journal and durable jobs."""

from alembic import op
from sqlalchemy import CheckConstraint, MetaData

revision = "core004"
down_revision = "core003"

# Match the checks known to core003. Other checks and all FKs are retained.
CHECKS = {
    "membership_roles": ("role", "owner admin finance customer"),
    "orders": (
        "state",
        "reserved payment_pending cancelled expired paid review refunded",
    ),
    "order_events": (
        "event",
        "reserved payment_pending cancelled expired paid review refunded",
    ),
    "inventory_items": ("state", "available quarantined reserved allocated"),
    "inventory_movements": (
        "action",
        "receive quarantine release reserve cancel expire allocate",
    ),
}


def widen_checks(pg):
    c = op.get_bind()
    meta = MetaData()
    if not pg:
        # SQLite cannot alter an existing CHECK. Back up the entire FK closure
        # inside the migration transaction, then restore in dependency order.
        names = [*CHECKS, "order_items", "allocations", "reservation_requests"]
        meta.reflect(bind=c, only=names)
    for name, (col, values) in CHECKS.items():
        check = f"{col} IN ({','.join(repr(x) for x in values.split())})"
        if pg:
            op.execute(f"""ALTER TABLE {name} DROP CONSTRAINT {name}_{col}_check,
                        ADD CONSTRAINT {name}_{col}_check CHECK({check})""")
        else:
            table = meta.tables[name]
            (old,) = [
                k
                for k in table.constraints
                if isinstance(k, CheckConstraint)
                and str(k.sqltext).lower().startswith(col + " in")
            ]
            table.constraints.remove(old)
            table.append_constraint(CheckConstraint(check))
    if not pg:
        tables = [t for t in meta.sorted_tables if t.name in names]
        for t in reversed(tables):
            op.execute(f"CREATE TEMP TABLE backup_{t.name} AS SELECT * FROM {t.name}")
            t.drop(c)
        for t in tables:
            t.create(c)
            op.execute(f"INSERT INTO {t.name} SELECT * FROM backup_{t.name}")
            op.execute(f"DROP TABLE temp.backup_{t.name}")
        if c.exec_driver_sql("PRAGMA foreign_key_check").first():
            raise RuntimeError("Unexpected foreign key violation")


def upgrade():
    pg = op.get_bind().dialect.name == "postgresql"
    pk = "BIGSERIAL" if pg else "INTEGER"
    ts = "timestamptz" if pg else "timestamp"
    widen_checks(pg)
    op.execute("""CREATE TABLE bot_binding(
        store_id integer PRIMARY KEY REFERENCES stores, bot_id bigint NOT NULL UNIQUE,
        test_server boolean NOT NULL)""")
    op.execute(f"""CREATE TABLE invoices(
        order_id bigint PRIMARY KEY REFERENCES orders, bot_id bigint NOT NULL REFERENCES bot_binding(bot_id),
        payload text UNIQUE NOT NULL, created_at {ts} NOT NULL,
        checkout_id text UNIQUE, approved_at {ts})""")
    op.execute(f"""CREATE TABLE payments(
        id {pk} PRIMARY KEY, charge text NOT NULL UNIQUE, order_id bigint REFERENCES orders,
        bot_id bigint NOT NULL REFERENCES bot_binding(bot_id), payer bigint NOT NULL,
        payload text NOT NULL, currency text NOT NULL, amount bigint NOT NULL CHECK(amount>0),
        disposition text NOT NULL CHECK(disposition IN ('applied','review')),
        reason text NOT NULL, received_at {ts} NOT NULL)""")
    op.execute(
        "CREATE UNIQUE INDEX one_payment_per_order ON payments(order_id) WHERE disposition='applied'"
    )
    op.execute("CREATE INDEX payment_day ON payments(received_at)")
    op.execute(f"""CREATE TABLE refunds(
        payment_id bigint PRIMARY KEY REFERENCES payments,
        state text NOT NULL CHECK(state IN ('draft','queued','sending','unknown','confirmed')),
        actor bigint, reason text NOT NULL, token text UNIQUE, created_at {ts} NOT NULL,
        sent_at {ts}, confirmed_at {ts})""")
    # One row encodes both legs in the same currency. An unbalanced entry
    # cannot be represented, even if a process crashes during posting.
    op.execute(f"""CREATE TABLE ledger_entries(
        payment_id bigint NOT NULL REFERENCES payments, kind text NOT NULL CHECK(kind IN ('receipt','refund')),
        currency text NOT NULL, amount bigint NOT NULL CHECK(amount>0),
        debit text NOT NULL, credit text NOT NULL CHECK(credit<>debit),
        posted_at {ts} NOT NULL, PRIMARY KEY(payment_id,kind))""")
    op.execute(f"""CREATE TABLE inbox(
        bot_id bigint NOT NULL REFERENCES bot_binding(bot_id), update_id bigint NOT NULL,
        kind text NOT NULL, body text NOT NULL, charge text, created_at {ts} NOT NULL,
        result text, completed_at {ts}, PRIMARY KEY(bot_id,update_id))""")
    op.execute(
        "CREATE INDEX pending_inbox ON inbox(created_at) WHERE completed_at IS NULL"
    )
    op.execute(
        "CREATE INDEX early_refunds ON inbox(bot_id,charge) WHERE result='unmatched_refund'"
    )
    op.execute(f"""CREATE TABLE outbox(
        id {pk} PRIMARY KEY, kind text NOT NULL CHECK(kind IN ('invoice','deliver','refund','notify')),
        reference bigint NOT NULL, status text NOT NULL DEFAULT 'ready'
        CHECK(status IN ('ready','sending','done','blocked','unknown','failed')),
        attempts integer NOT NULL DEFAULT 0, available_at {ts} NOT NULL,
        lease text, UNIQUE(kind,reference))""")
    op.execute("CREATE INDEX pending_outbox ON outbox(status,available_at)")
    op.execute(f"""CREATE TABLE daily_reports(
        day date PRIMARY KEY, result text NOT NULL, checked_at {ts} NOT NULL)""")


def downgrade():
    raise RuntimeError("Restore a verified pre-upgrade backup instead")
