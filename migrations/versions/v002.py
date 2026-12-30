from alembic import op

from store.infra.db import install_identity

revision = "002"
down_revision = "001"


def upgrade():
    install_identity(op, "demo")


def downgrade():
    raise RuntimeError("Restore a verified backup instead")
