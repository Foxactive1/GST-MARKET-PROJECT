"""Identidade por loja + tombstones de deleção (Etapa 3).

Revision ID: 0005_store_identity_tombstones
Revises: 0004_backup_tables

Aditiva e idempotente, mesmo padrão da 0004:

- Nas 8 tabelas sincronizáveis (suppliers, clients, products,
  cashier_sessions, sales, purchase_orders, fidelity_transactions,
  price_history): adiciona ``external_id`` (id local do frontend) e
  ``deleted_at`` (soft-delete), faz backfill ``external_id = id``
  (antes da Etapa 3 o id local ia direto na PK) e cria o índice único
  ``(store_id, external_id)``. A PK e as FKs existentes NÃO mudam:
  quando o mesmo id local aparecer em outra loja, a linha nova ganha
  UUID interno e o id local vive em ``external_id``.
- Cria ``sync_tombstones`` (deleções propagadas; registro tombstonado
  não ressuscita via snapshot antigo).

Segurança do índice único: antes desta migração a PK era global, logo
não existem dois ``(store_id, id)`` iguais — o backfill não pode gerar
duplicidade em ``(store_id, external_id)``.

Rodar de novo é no-op (tudo é conferido no inspector). Nenhuma coluna
existente é alterada ou removida. Ver LEIA-ME-ETAPA3.md para a ordem
de deploy (backup Etapa 2 -> migração -> backend -> frontend).
"""
import sqlalchemy as sa
from alembic import op

revision = "0005_store_identity_tombstones"
down_revision = "0004_backup_tables"
branch_labels = None
depends_on = None

# Tabela -> nome do índice único (store_id, external_id). Os nomes são
# os mesmos das UniqueConstraints em backend/models.py, para banco
# criado via create_all e banco migrado convergirem.
SYNCABLE_TABLES = {
    "suppliers": "uq_suppliers_store_external",
    "clients": "uq_clients_store_external",
    "products": "uq_products_store_external",
    "cashier_sessions": "uq_cashier_sessions_store_external",
    "sales": "uq_sales_store_external",
    "purchase_orders": "uq_purchase_orders_store_external",
    "fidelity_transactions": "uq_fidelity_transactions_store_external",
    "price_history": "uq_price_history_store_external",
}


def _inspector():
    return sa.inspect(op.get_bind())


def _table_exists(name):
    return name in _inspector().get_table_names()


def _columns(table):
    return {c["name"] for c in _inspector().get_columns(table)}


def _index_names(table):
    names = {i["name"] for i in _inspector().get_indexes(table)}
    names |= {u["name"] for u in
              _inspector().get_unique_constraints(table)}
    return names


def upgrade():
    for table, index_name in SYNCABLE_TABLES.items():
        if not _table_exists(table):
            continue
        columns = _columns(table)
        if "external_id" not in columns:
            op.add_column(table, sa.Column(
                "external_id", sa.String(length=100), nullable=True))
        if "deleted_at" not in columns:
            op.add_column(table, sa.Column(
                "deleted_at", sa.DateTime(timezone=True), nullable=True))
        # Backfill: id local histórico vira external_id. Só onde está
        # NULL, para reexecução não sobrescrever linha já migrada.
        op.execute(sa.text(
            f'UPDATE "{table}" SET external_id = id '
            "WHERE external_id IS NULL"))
        if index_name not in _index_names(table):
            op.create_index(index_name, table,
                            ["store_id", "external_id"], unique=True)

    if not _table_exists("sync_tombstones"):
        op.create_table(
            "sync_tombstones",
            sa.Column("id", sa.String(length=36), primary_key=True),
            sa.Column("store_id", sa.String(length=36),
                      sa.ForeignKey("stores.id", ondelete="CASCADE"),
                      nullable=False),
            sa.Column("entity", sa.String(length=40), nullable=False),
            sa.Column("external_id", sa.String(length=100),
                      nullable=False),
            sa.Column("client_deleted_at", sa.DateTime(timezone=True),
                      nullable=True),
            sa.Column("applied_version", sa.Integer(), nullable=True),
            sa.Column("origin", sa.String(length=24), nullable=False,
                      server_default="snapshot"),
            sa.Column("user_id", sa.String(length=36),
                      sa.ForeignKey("users.id", ondelete="SET NULL"),
                      nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True),
                      nullable=False),
            sa.UniqueConstraint(
                "store_id", "entity", "external_id",
                name="uq_sync_tombstones_store_entity_external"),
        )
        op.create_index("ix_sync_tombstones_store_id",
                        "sync_tombstones", ["store_id"])


def downgrade():
    # Downgrade perde os tombstones e os marcadores de soft-delete:
    # registros excluídos voltam a poder ressuscitar via snapshot.
    # Só rode com backup Etapa 2 recente e backend/frontend também
    # revertidos (ver LEIA-ME-ETAPA3.md, rollback).
    if _table_exists("sync_tombstones"):
        op.drop_table("sync_tombstones")
    for table, index_name in SYNCABLE_TABLES.items():
        if not _table_exists(table):
            continue
        if index_name in _index_names(table):
            # No banco migrado é índice; no create_all é constraint.
            # drop_index cobre o caminho da migração (SQLite/Postgres).
            try:
                op.drop_index(index_name, table_name=table)
            except Exception:
                with op.batch_alter_table(table) as batch:
                    batch.drop_constraint(index_name, type_="unique")
        columns = _columns(table)
        with op.batch_alter_table(table) as batch:
            if "deleted_at" in columns:
                batch.drop_column("deleted_at")
            if "external_id" in columns:
                batch.drop_column("external_id")
