"""Opt-in subscription terms, immutable activations and durable expiry notices."""

from alembic import op

revision = "core006"
down_revision = "core005"


def upgrade():
    pg = op.get_bind().dialect.name == "postgresql"
    pk = "BIGSERIAL" if pg else "INTEGER"
    ts = "timestamptz" if pg else "timestamp"
    op.execute(
        "ALTER TABLE variants ADD COLUMN term_unit text CHECK(term_unit IN ('day','month'))"
    )
    op.execute("""ALTER TABLE variants ADD COLUMN term_count integer
        CHECK((term_unit IS NULL AND term_count IS NULL) OR
        (term_unit IS NOT NULL AND term_count IS NOT NULL AND
        term_count BETWEEN 1 AND CASE WHEN term_unit='month' THEN 120 ELSE 3650 END))""")
    op.execute("""CREATE TABLE order_terms(
        order_id bigint PRIMARY KEY REFERENCES order_items,
        term_unit text NOT NULL CHECK(term_unit IN ('day','month')),
        term_count integer NOT NULL CHECK(term_count BETWEEN 1 AND
            CASE WHEN term_unit='month' THEN 120 ELSE 3650 END))""")
    op.execute(f"""CREATE TABLE subscriptions(
        id {pk} PRIMARY KEY, buyer_id bigint NOT NULL REFERENCES memberships,
        variant_id bigint NOT NULL REFERENCES variants, starts_at {ts}, ends_at {ts},
        reminders boolean NOT NULL DEFAULT true, UNIQUE(buyer_id,variant_id),
        CHECK((starts_at IS NULL AND ends_at IS NULL) OR
        (starts_at IS NOT NULL AND ends_at IS NOT NULL AND starts_at<ends_at)))""")
    op.execute("CREATE INDEX subscription_expiry ON subscriptions(ends_at)")
    op.execute(f"""CREATE TABLE renewals(
        order_id bigint PRIMARY KEY REFERENCES order_terms, subscription_id bigint NOT NULL REFERENCES subscriptions,
        activated_at {ts} NOT NULL)""")
    op.execute(
        "CREATE INDEX renewal_history ON renewals(subscription_id,activated_at,order_id)"
    )
    op.execute(f"""CREATE TABLE reminders(
        id {pk} PRIMARY KEY,subscription_id bigint NOT NULL REFERENCES subscriptions,
        ends_at {ts} NOT NULL, offset_days integer NOT NULL CHECK(offset_days IN (7,3,1,0)),
        due_at {ts} NOT NULL, available_at {ts} NOT NULL,
        status text NOT NULL CHECK(status IN ('ready','sending','cancelled','sent','failed')),
        attempts integer NOT NULL DEFAULT 0,lease text, sent_at {ts},
        UNIQUE(subscription_id,ends_at,offset_days))""")
    op.execute(
        "CREATE INDEX due_reminders ON reminders(available_at,id) WHERE status IN ('ready','sending')"
    )


def downgrade():
    raise RuntimeError("Restore a verified pre-upgrade backup instead")
