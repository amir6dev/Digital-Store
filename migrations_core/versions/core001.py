from alembic import op

from store.infra.db import install_identity

revision = "core001"
down_revision = None


def upgrade():
    install_identity(op, "core")
    pg = op.get_bind().dialect.name == "postgresql"
    pk = "BIGSERIAL" if pg else "INTEGER"
    timestamp = "timestamptz" if pg else "timestamp"
    op.execute("""CREATE TABLE stores(id integer PRIMARY KEY CHECK(id=1),
    name text NOT NULL, active boolean NOT NULL DEFAULT true,created_at timestamp DEFAULT CURRENT_TIMESTAMP)""")
    op.execute(f"""CREATE TABLE users(id {pk} PRIMARY KEY, telegram_id bigint UNIQUE NOT NULL CHECK(telegram_id>0),
    created_at {timestamp} NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
    op.execute(f"""CREATE TABLE memberships(id {pk} PRIMARY KEY, store_id integer NOT NULL REFERENCES stores,
    user_id bigint NOT NULL REFERENCES users, active boolean NOT NULL DEFAULT true, UNIQUE(store_id,user_id))""")
    op.execute("""CREATE TABLE membership_roles(membership_id bigint NOT NULL REFERENCES memberships,
    role text NOT NULL CHECK(role IN ('owner','admin','customer')), PRIMARY KEY(membership_id,role))""")
    op.execute(f"""CREATE TABLE audit_logs(id {pk} PRIMARY KEY,store_id integer NOT NULL REFERENCES stores,
    actor bigint NOT NULL, action text NOT NULL, target bigint NOT NULL, result text NOT NULL,
    reason text NOT NULL, trace_id text UNIQUE NOT NULL, created_at {timestamp} NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
    op.execute("INSERT INTO stores(id,name) VALUES(1,'Digital Store')")


def downgrade():
    raise RuntimeError("Restore a verified backup instead")
