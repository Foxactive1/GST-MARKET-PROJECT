"""add region + source_type  columns to price_history and city to stores"""
import sqlalchemy as sa
from alembic import op

revision = "add_region_cols"
down_revision = None  # ajuste para o ID da revisão anterior
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("stores", sa.Column("city", sa.String(80), nullable=True))
    op.add_column("price_history", sa.Column("observed_city", sa.String(80), nullable=True))
    op.add_column("price_history", sa.Column("source_type", sa.String(20), nullable=True))
    op.create_index(
        "ix_price_history_region_lookup",
        "price_history",
        ["store_id", "observed_city", "product_name", "observed_at"],
    )


def downgrade():
    op.drop_index("ix_price_history_region_lookup", table_name="price_history")
    op.drop_column("price_history", "source_type")
    op.drop_column("price_history", "observed_city")
    op.drop_column("stores", "city")
