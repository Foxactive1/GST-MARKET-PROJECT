"""add region + source_type columns to price_history and city to stores

Este arquivo originalmente se chamava 0002_retail_tables.py mas continha o
revision "add_region_cols". Renomeie o arquivo para ficar consistente com o
revision (ex.: 0003_region_cols.py) OU ajuste o campo revision — ambos
precisam concordar com o down_revision da próxima migration.

Idempotente: cada operação checa se a coluna/índice já existe antes de criar,
para ser seguro em bancos cujo estado real pode divergir do esperado pelo
Alembic.
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect

# IMPORTANTE: o revision é o identificador único desta migration.
# O arquivo pode ter qualquer nome, mas este valor precisa ser único.
revision = "0002_retail_tables"

# IMPORTANTE: precisa apontar para o revision da migration ANTERIOR.
# No seu caso, provavelmente é o revision interno de 0002_retail_tables.
# Substitua abaixo pelo valor correto — veja instruções no final.
down_revision = "0002_retail_tables"

branch_labels = None
depends_on = None


def _column_exists(inspector, table, column):
    return any(c["name"] == column for c in inspector.get_columns(table))


def _index_exists(inspector, table, index):
    return any(i["name"] == index for i in inspector.get_indexes(table))


def upgrade():
    bind = op.get_bind()
    inspector = inspect(bind)

    # ---------------------------------------------------------------------
    # 1) stores.city
    # ---------------------------------------------------------------------
    if not _column_exists(inspector, "stores", "city"):
        op.add_column("stores", sa.Column("city", sa.String(80), nullable=True))
    if not _index_exists(inspector, "stores", "ix_stores_city"):
        op.create_index("ix_stores_city", "stores", ["city"])

    # ---------------------------------------------------------------------
    # 2) price_history.observed_city + source_type
    # ---------------------------------------------------------------------
    if not _column_exists(inspector, "price_history", "observed_city"):
        op.add_column(
            "price_history",
            sa.Column("observed_city", sa.String(80), nullable=True),
        )
    if not _column_exists(inspector, "price_history", "source_type"):
        op.add_column(
            "price_history",
            sa.Column("source_type", sa.String(20), nullable=True),
        )

    # ---------------------------------------------------------------------
    # 3) Índices de agregação por região
    # ---------------------------------------------------------------------
    if not _index_exists(inspector, "price_history", "ix_price_history_region_lookup"):
        op.create_index(
            "ix_price_history_region_lookup",
            "price_history",
            ["store_id", "observed_city", "product_name", "observed_at"],
        )
    if not _index_exists(inspector, "price_history", "ix_price_history_product_time"):
        op.create_index(
            "ix_price_history_product_time",
            "price_history",
            ["store_id", "product_name", "observed_at"],
        )


def downgrade():
    bind = op.get_bind()
    inspector = inspect(bind)

    if _index_exists(inspector, "price_history", "ix_price_history_product_time"):
        op.drop_index("ix_price_history_product_time", table_name="price_history")
    if _index_exists(inspector, "price_history", "ix_price_history_region_lookup"):
        op.drop_index("ix_price_history_region_lookup", table_name="price_history")
    if _column_exists(inspector, "price_history", "source_type"):
        op.drop_column("price_history", "source_type")
    if _column_exists(inspector, "price_history", "observed_city"):
        op.drop_column("price_history", "observed_city")
    if _index_exists(inspector, "stores", "ix_stores_city"):
        op.drop_index("ix_stores_city", table_name="stores")
    if _column_exists(inspector, "stores", "city"):
        op.drop_column("stores", "city")