"""Isolated demonstration store. No real licenses or payments."""

from alembic import op

revision = "001"
down_revision = None


def upgrade():
    sqlite = op.get_bind().dialect.name == "sqlite"

    def ddl(q):
        if sqlite:
            q = (
                q.replace("serial PRIMARY KEY", "integer PRIMARY KEY")
                .replace(
                    "now()+ interval '10 minutes'", "(datetime('now','+10 minutes'))"
                )
                .replace("now()", "CURRENT_TIMESTAMP")
            )
        op.execute(q)

    ddl("""CREATE TABLE plans(
    id serial PRIMARY KEY, title text NOT NULL UNIQUE,
    stars int NOT NULL CHECK(stars>0))""")
    ddl("""CREATE TABLE units(
    id serial PRIMARY KEY, plan int NOT NULL REFERENCES plans,
    code text NOT NULL UNIQUE CHECK(code LIKE 'DEMO-%'),
    added_by bigint NOT NULL)""")
    ddl("""CREATE TABLE orders(
    id serial PRIMARY KEY, buyer bigint NOT NULL, unit int NOT NULL REFERENCES units,
    price int NOT NULL CHECK(price>0), request_id text NOT NULL UNIQUE,
    state text NOT NULL CHECK(state IN ('held','cancelled','expired','issued')),
    created_at timestamptz NOT NULL DEFAULT now(),
    expires timestamptz NOT NULL DEFAULT now()+ interval '10 minutes')""")
    op.execute(
        "CREATE UNIQUE INDEX one_sale ON orders(unit) WHERE state IN ('held','issued')"
    )
    op.execute("CREATE UNIQUE INDEX one_hold ON orders(buyer) WHERE state='held'")
    op.execute("CREATE INDEX history ON orders(buyer,id DESC)")
    op.execute(
        "INSERT INTO plans(title,stars) VALUES ('مجوز نمونه · یک ماهه',50),('مجوز نمونه · سه ماهه',120)"
    )
    op.execute("""INSERT INTO units(plan,code,added_by)
    SELECT id, 'DEMO-' || id || '-' || n, 0 FROM plans CROSS JOIN (SELECT 1 AS n UNION ALL SELECT 2) nums""")


def downgrade():
    for table in ("orders", "units", "plans"):
        op.drop_table(table)
