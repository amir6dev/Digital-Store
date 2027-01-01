from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, event, inspect, text

ROOT = Path(__file__).resolve().parents[2]
LEGACY = {"plans", "units", "orders", "alembic_version"}
CORE = {
    "stores",
    "users",
    "memberships",
    "membership_roles",
    "audit_logs",
    "alembic_version",
}
CATALOG = {
    "categories",
    "products",
    "variants",
    "variant_prices",
    "suppliers",
    "purchase_batches",
    "inventory_items",
    "inventory_movements",
    "key_registry",
    "staged_items",
    "rejected_rows",
}
ORDERS = {
    "orders",
    "order_items",
    "allocations",
    "order_events",
    "reservation_requests",
}
FINANCE = {
    "bot_binding",
    "invoices",
    "payments",
    "refunds",
    "ledger_entries",
    "inbox",
    "outbox",
    "daily_reports",
}
DELIVERY = {
    "documents",
    "order_files",
    "manual_tasks",
    "delivery_attempts",
    "resend_requests",
    "tickets",
    "ticket_events",
}
SUBSCRIPTIONS = {"order_terms", "subscriptions", "renewals", "reminders"}
IDENTITY = "environment_identity"


class SchemaError(RuntimeError):
    pass


def database(settings):
    engine = create_engine(
        settings.url.get_secret_value(),
        hide_parameters=True,
        pool_pre_ping=True,
        execution_options={
            "reservation_minutes": settings.reservation_minutes,
            "stars_mode": settings.stars_mode,
        },
    )
    if engine.dialect.name == "sqlite":

        @event.listens_for(engine, "connect")
        def foreign_keys(dbapi, record):
            dbapi.execute("PRAGMA foreign_keys=ON")

    return engine


def check_legacy_demo(c, inspector):
    # Old installations predate the environment marker. Validate before adoption.
    expected = {
        "plans": {"id", "title", "stars"},
        "units": {"id", "plan", "code", "added_by"},
        "orders": {
            "id",
            "unit",
            "buyer",
            "price",
            "request_id",
            "state",
            "created_at",
            "expires",
        },
    }
    for table, names in expected.items():
        if {col["name"] for col in inspector.get_columns(table)} != names:
            raise SchemaError("Unknown demo columns")
    unique = {
        idx["name"]: idx["column_names"]
        for idx in inspector.get_indexes("orders")
        if idx["unique"]
    }
    if unique.get("one_sale") != ["unit"] or unique.get("one_hold") != ["buyer"]:
        raise SchemaError("Missing reservation constraints")
    if c.scalar(
        text(
            "SELECT 1 FROM units WHERE code IS NULL OR substr(code,1,5) != 'DEMO-' LIMIT 1"
        )
    ):
        raise SchemaError("Unexpected demo stock")


def check_schema(c, s, *, migrating=False):
    inspector = inspect(c)
    tables = set(inspector.get_table_names())
    if inspector.get_view_names():
        raise SchemaError("Unexpected views")
    if not tables and migrating:
        return
    if "alembic_version" not in tables:
        raise SchemaError("Unknown schema")
    versions = c.scalars(text("select version_num from alembic_version")).all()
    if len(versions) != 1:
        raise SchemaError("Expected a single migration head")
    version = versions[0]
    if migrating and s.demo and tables == LEGACY and version == "001":
        check_legacy_demo(c, inspector)
        return
    allowed = (
        {"002": LEGACY}
        if s.demo
        else {"core006": CORE | CATALOG | ORDERS | FINANCE | DELIVERY | SUBSCRIPTIONS}
    )
    if migrating and not s.demo:
        allowed["core001"] = CORE
        allowed["core002"] = CORE | CATALOG
        allowed["core005"] = CORE | CATALOG | ORDERS | FINANCE | DELIVERY
        allowed["core004"] = CORE | CATALOG | ORDERS | FINANCE
        allowed["core003"] = CORE | CATALOG | ORDERS
    if version not in allowed or tables != allowed[version] | {IDENTITY}:
        raise SchemaError("Unexpected structure or revision")
    row = c.execute(text("select kind, environment from environment_identity")).one()
    if tuple(row) != ("demo" if s.demo else "core", s.env):
        raise SchemaError("Environment mismatch")


def migrate(engine, s):
    config = Config()
    config.set_main_option(
        "script_location", str(ROOT / ("migrations" if s.demo else "migrations_core"))
    )
    with engine.begin() as c:
        if c.dialect.name == "postgresql":
            c.execute(text("SELECT pg_advisory_xact_lock(761400)"))
        else:
            # SQLite legacy transaction mode does not start a transaction for DDL.
            c.exec_driver_sql("BEGIN IMMEDIATE")
        check_schema(c, s, migrating=True)
        config.attributes.update(connection=c, environment=s.env)
        command.upgrade(config, "head")
        check_schema(c, s)
        if engine.url.username == "store_migrate" and c.dialect.name == "postgresql":
            grant_runtime(c, s)


def install_identity(op, kind):
    op.execute("""CREATE TABLE environment_identity(
        singleton integer PRIMARY KEY CHECK(singleton=1),
        kind text NOT NULL, environment text NOT NULL,
        created_at timestamp NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
    op.get_bind().execute(
        text(
            "INSERT INTO environment_identity(singleton,kind,environment) VALUES(1,:kind,:env)"
        ),
        dict(kind=kind, env=op.get_context().config.attributes["environment"]),
    )


def grant_runtime(c, s):
    # Only for the dedicated Compose database, after identity validation.
    c.exec_driver_sql(
        "GRANT SELECT ON environment_identity, alembic_version TO store_app"
    )
    if s.demo:
        c.exec_driver_sql("GRANT SELECT ON plans TO store_app")
        c.exec_driver_sql("GRANT SELECT, INSERT ON units TO store_app")
        c.exec_driver_sql("GRANT SELECT, INSERT, UPDATE ON orders TO store_app")
    else:
        c.exec_driver_sql("GRANT SELECT, UPDATE(active) ON stores TO store_app")
        c.exec_driver_sql(
            "GRANT SELECT, INSERT ON users, memberships, audit_logs TO store_app"
        )
        c.exec_driver_sql(
            "GRANT SELECT, INSERT, DELETE ON membership_roles TO store_app"
        )
        c.exec_driver_sql(
            "GRANT SELECT, INSERT, UPDATE ON categories, products, variants, suppliers, purchase_batches TO store_app"
        )
        c.exec_driver_sql(
            "GRANT SELECT, INSERT, UPDATE(state) ON inventory_items TO store_app"
        )
        c.exec_driver_sql("GRANT SELECT, INSERT, DELETE ON staged_items TO store_app")
        c.exec_driver_sql(
            "GRANT SELECT, INSERT ON variant_prices, inventory_movements, rejected_rows, key_registry TO store_app"
        )
        c.exec_driver_sql("GRANT SELECT, INSERT, UPDATE(state) ON orders TO store_app")
        c.exec_driver_sql(
            "GRANT SELECT, INSERT ON order_items, order_events TO store_app"
        )
        c.exec_driver_sql(
            "GRANT SELECT, INSERT, UPDATE(released_at) ON allocations TO store_app"
        )
        c.exec_driver_sql(
            "GRANT SELECT, INSERT, UPDATE(result,order_id), DELETE ON reservation_requests TO store_app"
        )
        c.exec_driver_sql(
            "GRANT SELECT, INSERT ON bot_binding, payments, ledger_entries TO store_app"
        )
        c.exec_driver_sql(
            "GRANT SELECT, INSERT, UPDATE(checkout_id,approved_at) ON invoices TO store_app"
        )
        c.exec_driver_sql(
            "GRANT SELECT, INSERT, UPDATE(result,completed_at) ON inbox TO store_app"
        )
        c.exec_driver_sql(
            "GRANT SELECT, INSERT, UPDATE ON refunds, outbox, daily_reports TO store_app"
        )
        c.exec_driver_sql(
            "GRANT SELECT, INSERT ON documents, order_files, resend_requests, ticket_events TO store_app"
        )
        c.exec_driver_sql(
            "GRANT SELECT, INSERT, UPDATE(operator_id,proof,activated_at,alert_after,alerts) ON manual_tasks TO store_app"
        )
        c.exec_driver_sql(
            "GRANT SELECT, INSERT, UPDATE(outcome,message_id,finished_at) ON delivery_attempts TO store_app"
        )
        c.exec_driver_sql(
            "GRANT SELECT, INSERT, UPDATE(team,state,updated_at) ON tickets TO store_app"
        )
        c.exec_driver_sql("GRANT SELECT, INSERT ON order_terms, renewals TO store_app")
        c.exec_driver_sql(
            "GRANT SELECT, INSERT, UPDATE(starts_at,ends_at,reminders) ON subscriptions TO store_app"
        )
        c.exec_driver_sql(
            "GRANT SELECT, INSERT, UPDATE(status,available_at,attempts,lease,sent_at) ON reminders TO store_app"
        )
    c.exec_driver_sql("GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO store_app")
