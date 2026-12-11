"""Add regional metadata to stores and price history.

Revision ID: 0003_region_price_metadata
Revises: 0002_retail_tables

All operations are additive and idempotent so this revision can safely
reconcile databases where some or all of these columns/indexes already exist.
"""
import sqlalchemy as sa
from alembic import op

revision = "0003_region_price_metadata"
down_revision = "0002_retail_tables"
branch_labels = None
depends_on = None


def _inspector():
    # Recreate the inspector after DDL so its metadata cache cannot be stale.
    return sa.inspect(op.get_bind())


def _column_exists(table_name, column_name):
    inspector = _inspector()
    if table_name not in inspector.get_table_names():
        return False
    return any(column["name"] == column_name
               for column in inspector.get_columns(table_name))


def _index_exists(table_name, index_name):
    inspector = _inspector()
    if table_name not in inspector.get_table_names():
        return False
    return any(index["name"] == index_name
               for index in inspector.get_indexes(table_name))


def upgrade():
    # stores.city
    if not _column_exists("stores", "city"):
        op.add_column("stores", sa.Column("city", sa.String(length=80), nullable=True))
    if not _index_exists("stores", "ix_stores_city"):
        op.create_index("ix_stores_city", "stores", ["city"], unique=False)

    # price_history regional/source metadata
    if not _column_exists("price_history", "observed_city"):
        op.add_column(
            "price_history",
            sa.Column("observed_city", sa.String(length=80), nullable=True),
        )
    if not _column_exists("price_history", "source_type"):
        op.add_column(
            "price_history",
            sa.Column("source_type", sa.String(length=20), nullable=True),
        )

    if not _index_exists("price_history", "ix_price_history_region_lookup"):
        op.create_index(
            "ix_price_history_region_lookup",
            "price_history",
            ["store_id", "observed_city", "product_name", "observed_at"],
            unique=False,
        )
    if not _index_exists("price_history", "ix_price_history_product_time"):
        op.create_index(
            "ix_price_history_product_time",
            "price_history",
            ["store_id", "product_name", "observed_at"],
            unique=False,
        )


def downgrade():
    # Deliberately retain these additive columns/indexes on downgrade.
    # Removing them could discard regional price data already written.
    pass
