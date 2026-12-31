"""Delivery attempts, versioned documents, activation tasks and order tickets."""

from alembic import op
from sqlalchemy import CheckConstraint, MetaData

revision = "core005"
down_revision = "core004"


def widen(pg):
    checks = {
        "membership_roles": (
            "role",
            "role IN ('owner','admin','finance','support','operator','customer')",
        ),
        "order_items": ("delivery", "delivery IN ('license','manual','file')"),
    }
    if pg:
        for name, (col, check) in checks.items():
            op.execute(f"""ALTER TABLE {name} DROP CONSTRAINT {name}_{col}_check,
                         ADD CONSTRAINT {name}_{col}_check CHECK({check})""")
        return
    c = op.get_bind()
    meta = MetaData()
    names = [*checks, "allocations"]
    meta.reflect(bind=c, only=names)
    for name, (col, check) in checks.items():
        table = meta.tables[name]
        (old,) = [
            k
            for k in table.constraints
            if isinstance(k, CheckConstraint) and str(k.sqltext).startswith(col)
        ]
        table.constraints.remove(old)
        table.append_constraint(CheckConstraint(check))
    for name in reversed(names):
        op.execute(f"CREATE TEMP TABLE backup_{name} AS SELECT * FROM {name}")
        meta.tables[name].drop(c)
    for name in names:
        meta.tables[name].create(c)
        op.execute(f"INSERT INTO {name} SELECT * FROM backup_{name}")
        op.execute(f"DROP TABLE temp.backup_{name}")
    if c.exec_driver_sql("PRAGMA foreign_key_check").first():
        raise RuntimeError("Delivery migration foreign key violation")


def upgrade():
    pg = op.get_bind().dialect.name == "postgresql"
    pk = "BIGSERIAL" if pg else "INTEGER"
    ts = "timestamptz" if pg else "timestamp"
    widen(pg)
    op.execute("""ALTER TABLE variants ADD COLUMN delivery_kind text NOT NULL DEFAULT 'license'
                    CHECK(delivery_kind IN ('license','manual','file'))""")
    op.execute("ALTER TABLE variants ADD COLUMN file_version integer")
    op.execute("""CREATE TABLE documents(
        variant_id bigint NOT NULL REFERENCES variants, version integer NOT NULL CHECK(version>0),
        file_id text NOT NULL, PRIMARY KEY(variant_id,version))""")
    op.execute("""CREATE TABLE order_files(
        order_id bigint PRIMARY KEY REFERENCES order_items,variant_id bigint NOT NULL, version integer NOT NULL,
        FOREIGN KEY(variant_id,version) REFERENCES documents(variant_id,version))""")
    op.execute(f"""CREATE TABLE manual_tasks(
        order_id bigint PRIMARY KEY REFERENCES order_items, due_at {ts} NOT NULL,
        operator_id bigint REFERENCES users(telegram_id), proof text, activated_at {ts},
        alert_after {ts}, alerts integer NOT NULL DEFAULT 0,
        CHECK((proof IS NULL AND activated_at IS NULL) OR
              (operator_id IS NOT NULL AND activated_at IS NOT NULL AND proof IS NOT NULL)))""")
    op.execute(
        "CREATE INDEX manual_due ON manual_tasks(alert_after) WHERE activated_at IS NULL"
    )
    op.execute(f"""CREATE TABLE delivery_attempts(
        lease text PRIMARY KEY, order_id bigint NOT NULL REFERENCES order_items,
        item_id bigint NOT NULL REFERENCES inventory_items, started_at {ts} NOT NULL,
        finished_at {ts}, outcome text, message_id bigint)""")
    op.execute(
        "CREATE INDEX delivery_history ON delivery_attempts(order_id,started_at)"
    )
    op.execute(f"""CREATE TABLE resend_requests(
        request_id text PRIMARY KEY, order_id bigint NOT NULL REFERENCES order_items,
        actor bigint NOT NULL, requested_at {ts} NOT NULL)""")
    op.execute("CREATE INDEX resend_by_order ON resend_requests(order_id,requested_at)")
    op.execute(f"""CREATE TABLE tickets(
        id {pk} PRIMARY KEY, order_id bigint NOT NULL REFERENCES orders,
        topic text NOT NULL CHECK(topic IN ('financial','delivery')),
        state text NOT NULL CHECK(state IN ('open','working','waiting','closed')),
        team text NOT NULL CHECK(team IN ('support','finance')),
        created_at {ts} NOT NULL, updated_at {ts} NOT NULL)""")
    op.execute(
        "CREATE UNIQUE INDEX one_open_ticket ON tickets(order_id,topic) WHERE state<>'closed'"
    )
    op.execute("CREATE INDEX ticket_queue ON tickets(team,state,updated_at)")
    op.execute(f"""CREATE TABLE ticket_events(
        id {pk} PRIMARY KEY,ticket_id bigint NOT NULL REFERENCES tickets,
        actor bigint NOT NULL, action text NOT NULL, body text NOT NULL,
        created_at {ts} NOT NULL, request_id text NOT NULL, UNIQUE(actor,request_id))""")


def downgrade():
    raise RuntimeError("Restore a verified pre-upgrade backup instead")
