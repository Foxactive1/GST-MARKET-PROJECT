"""Bootstrap the retail relational schema.

Revision ID: 0002_retail_tables
Revises: 0001_initial

This revision restores the historical revision identifier already recorded by
existing Neon installations. For fresh installations, it creates the remaining
tables from the SQLAlchemy model metadata. Existing tables are not dropped or
rewritten (create_all uses checkfirst=True).

The following revision (0003_region_price_metadata) applies the small set of
additive columns/indexes that may be absent from older installations.
"""
from alembic import op

revision = "0002_retail_tables"
down_revision = "0001_initial"
branch_labels = None
depends_on = None


def upgrade():
    # Import all model declarations so SQLAlchemy metadata is complete.
    from backend import db
    from backend import models  # noqa: F401

    # Creates only missing tables; never drops or truncates existing data.
    db.metadata.create_all(bind=op.get_bind(), checkfirst=True)


def downgrade():
    # Intentionally non-destructive: this bootstrap may have encountered
    # pre-existing production tables, so dropping them would risk data loss.
    pass
