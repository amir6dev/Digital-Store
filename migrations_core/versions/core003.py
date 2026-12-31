"""One order line per buyer reservation, durable requests, events and allocations."""

from alembic import op

revision = "core003"
down_revision = "core002"


def extend_stock(pg):
    states = "CHECK(state IN ('available','quarantined','reserved'))"
    actions = "CHECK(action IN ('receive','quarantine','release','reserve','cancel','expire'))"
    if pg:
        op.execute(f"""ALTER TABLE inventory_items DROP CONSTRAINT inventory_items_state_check,
          ADD CONSTRAINT inventory_items_state_check {states}""")
        op.execute(f"""ALTER TABLE inventory_movements DROP CONSTRAINT inventory_movements_action_check,
          ADD CONSTRAINT inventory_movements_action_check {actions}""")
        return

    # SQLite cannot alter a CHECK. Replace child and parent in FK-safe order,
    # retaining the original IDs, ciphertext, timestamps and movement history.
    op.execute(f"""CREATE TABLE stock_next(
        id INTEGER PRIMARY KEY, batch_id bigint NOT NULL REFERENCES purchase_batches,row_no integer NOT NULL,
        fingerprint text NOT NULL, ciphertext text NOT NULL,
        key_version integer NOT NULL REFERENCES key_registry,expires_on date,
        state text NOT NULL DEFAULT 'available' {states},
        created_at timestamp NOT NULL DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(fingerprint),UNIQUE(batch_id,row_no))""")
    op.execute("""INSERT INTO stock_next SELECT id,batch_id,row_no,fingerprint,ciphertext,
        key_version,expires_on,state,created_at FROM inventory_items""")
    op.execute(f"""CREATE TABLE movements_next(
        id INTEGER PRIMARY KEY,item_id bigint NOT NULL REFERENCES stock_next,
        action text NOT NULL {actions}, actor bigint NOT NULL,reason text NOT NULL,
        created_at timestamp NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
    op.execute("""INSERT INTO movements_next SELECT id,item_id,action,actor,reason,created_at
        FROM inventory_movements""")
    op.execute("DROP TABLE inventory_movements")
    op.execute("DROP TABLE inventory_items")
    op.execute("ALTER TABLE stock_next RENAME TO inventory_items")
    op.execute("ALTER TABLE movements_next RENAME TO inventory_movements")
    op.execute(
        "CREATE INDEX stock_by_batch ON inventory_items(batch_id,state,expires_on)"
    )
    op.execute("CREATE INDEX movements_by_item ON inventory_movements(item_id,id)")


def upgrade():
    pg = op.get_bind().dialect.name == "postgresql"
    pk = "BIGSERIAL" if pg else "INTEGER"
    ts = "timestamptz" if pg else "timestamp"
    extend_stock(pg)
    op.execute(f"""CREATE TABLE orders(
        id {pk} PRIMARY KEY, public_id text NOT NULL UNIQUE,
        buyer_id bigint NOT NULL REFERENCES memberships, terms_version integer NOT NULL,
        state text NOT NULL CHECK(state IN ('reserved','payment_pending','cancelled','expired')),
        created_at {ts} NOT NULL, expires_at {ts} NOT NULL CHECK(expires_at>created_at),
        UNIQUE(id,buyer_id))""")
    op.execute("""CREATE UNIQUE INDEX one_active_order ON orders(buyer_id)
        WHERE state IN ('reserved','payment_pending')""")
    op.execute("CREATE INDEX buyer_history ON orders(buyer_id,id DESC)")
    op.execute(
        "CREATE INDEX due_reservations ON orders(expires_at,id) WHERE state='reserved'"
    )
    op.execute("""CREATE TABLE order_items(
        order_id bigint PRIMARY KEY REFERENCES orders, variant_id bigint NOT NULL,
        sku text NOT NULL, product text NOT NULL, title text NOT NULL, description text NOT NULL,
        duration_days integer NOT NULL CHECK(duration_days>=0),
        delivery text NOT NULL CHECK(delivery='license'), currency text NOT NULL CHECK(currency='XTR'),
        stars integer NOT NULL CHECK(stars>0), price_version integer NOT NULL,
        FOREIGN KEY(variant_id,price_version) REFERENCES variant_prices(variant_id,version))""")
    op.execute(f"""CREATE TABLE allocations(
        order_id bigint PRIMARY KEY REFERENCES order_items(order_id),
        item_id bigint NOT NULL REFERENCES inventory_items,
        reserved_at {ts} NOT NULL, released_at {ts},
        CHECK(released_at IS NULL OR released_at>=reserved_at))""")
    op.execute(
        "CREATE UNIQUE INDEX one_live_allocation ON allocations(item_id) WHERE released_at IS NULL"
    )
    op.execute(f"""CREATE TABLE order_events(
        id {pk} PRIMARY KEY, order_id bigint NOT NULL REFERENCES orders,
        event text NOT NULL CHECK(event IN ('reserved','cancelled','expired','payment_pending')),
        actor bigint, created_at {ts} NOT NULL, UNIQUE(order_id,event))""")
    op.execute(f"""CREATE TABLE reservation_requests(
        token text PRIMARY KEY, buyer_id bigint NOT NULL REFERENCES memberships,
        variant_id bigint NOT NULL REFERENCES variants, quote text NOT NULL,
        valid_until {ts} NOT NULL, result text, order_id bigint,
        FOREIGN KEY(order_id,buyer_id) REFERENCES orders(id,buyer_id),
        CHECK((result IS NULL AND order_id IS NULL) OR
           (result IS NOT NULL AND ((result IN ('reserved','existing') AND order_id IS NOT NULL) OR
            (result IN ('unavailable','changed','sold_out','stale') AND order_id IS NULL)))))""")
    op.execute(
        "CREATE INDEX open_quotes ON reservation_requests(valid_until) WHERE result IS NULL"
    )


def downgrade():
    raise RuntimeError("Restore a verified pre-upgrade backup instead")
