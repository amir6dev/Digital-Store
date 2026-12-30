"""Catalog, append-only prices, stock intake and quarantine for the single store."""

from alembic import op

revision = "core002"
down_revision = "core001"


def upgrade():
    pg = op.get_bind().dialect.name == "postgresql"
    pk = "BIGSERIAL" if pg else "INTEGER"
    ts = "timestamptz" if pg else "timestamp"
    stamp = f"created_at {ts} NOT NULL DEFAULT CURRENT_TIMESTAMP"
    for table in ("categories", "suppliers"):
        op.execute(f"""CREATE TABLE {table}(
            id {pk} PRIMARY KEY, store_id integer NOT NULL DEFAULT 1 REFERENCES stores,
            title text NOT NULL, active boolean NOT NULL DEFAULT true, {stamp},
            UNIQUE(store_id,title))""")
    op.execute(f"""CREATE TABLE products(
        id {pk} PRIMARY KEY, category_id bigint NOT NULL REFERENCES categories,
        title text NOT NULL, description text NOT NULL, active boolean NOT NULL DEFAULT true,
        {stamp}, UNIQUE(category_id,title))""")
    op.execute(f"""CREATE TABLE variants(
        id {pk} PRIMARY KEY, product_id bigint NOT NULL REFERENCES products,
        sku text NOT NULL UNIQUE, title text NOT NULL,
        duration_days integer NOT NULL CHECK(duration_days BETWEEN 0 AND 36500),
        low_stock integer NOT NULL CHECK(low_stock>=0),
        published boolean NOT NULL DEFAULT false, {stamp}, UNIQUE(product_id,title))""")
    op.execute(f"""CREATE TABLE variant_prices(
        variant_id bigint NOT NULL REFERENCES variants, version integer NOT NULL CHECK(version>0),
        stars integer NOT NULL CHECK(stars>0),actor bigint NOT NULL, {stamp},
        PRIMARY KEY(variant_id,version))""")
    op.execute(f"""CREATE TABLE purchase_batches(
        id {pk} PRIMARY KEY, supplier_id bigint NOT NULL REFERENCES suppliers,
        variant_id bigint NOT NULL REFERENCES variants, reference text NOT NULL,
        unit_cost_micros bigint NOT NULL CHECK(unit_cost_micros>=0),currency text NOT NULL,
        purchased_on date NOT NULL, actor bigint NOT NULL, {stamp},
        status text NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','confirmed','cancelled')),
        decided_by bigint,decided_at {ts})""")
    op.execute("""CREATE TABLE key_registry(
        key_version integer PRIMARY KEY CHECK(key_version>0), key_tag text NOT NULL,
        fingerprint_tag text NOT NULL)""")
    op.execute("""CREATE TABLE rejected_rows(
        batch_id bigint NOT NULL REFERENCES purchase_batches,row_no integer NOT NULL,
        reason text NOT NULL,PRIMARY KEY(batch_id,row_no))""")
    # Keep pending rows out of sellable inventory until a manager confirms.
    fields = """batch_id bigint NOT NULL REFERENCES purchase_batches,row_no integer NOT NULL,
        fingerprint text NOT NULL, ciphertext text NOT NULL,
        key_version integer NOT NULL REFERENCES key_registry,expires_on date"""
    op.execute(f"""CREATE TABLE staged_items({fields},
        PRIMARY KEY(batch_id,row_no),UNIQUE(batch_id,fingerprint))""")
    op.execute(f"""CREATE TABLE inventory_items(id {pk} PRIMARY KEY,{fields},
        state text NOT NULL DEFAULT 'available' CHECK(state IN ('available','quarantined')),
        {stamp}, UNIQUE(fingerprint),UNIQUE(batch_id,row_no))""")
    op.execute(f"""CREATE TABLE inventory_movements(
        id {pk} PRIMARY KEY,item_id bigint NOT NULL REFERENCES inventory_items,
        action text NOT NULL CHECK(action IN ('receive','quarantine','release')),
        actor bigint NOT NULL, reason text NOT NULL,{stamp})""")
    op.execute(
        "CREATE INDEX stock_by_batch ON inventory_items(batch_id,state,expires_on)"
    )
    op.execute(
        "CREATE INDEX purchases_by_variant ON purchase_batches(variant_id,status)"
    )
    op.execute("CREATE INDEX movements_by_item ON inventory_movements(item_id,id)")


def downgrade():
    raise RuntimeError("Restore a verified pre-upgrade backup instead")
