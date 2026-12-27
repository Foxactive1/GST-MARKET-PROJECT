"""Add versioned JSONB backup tables (Etapa 2).

Revision ID: 0004_backup_tables
Revises: 0003_region_price_metadata

Aditiva e idempotente: cria ``store_state_history`` (snapshot por versão,
com checksum) e ``store_backups`` (exportação completa das tabelas da
loja em documento JSONB versionado) apenas se ainda não existirem.
Nenhuma tabela existente é alterada.
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0004_backup_tables"
down_revision = "0003_region_price_metadata"
branch_labels = None
depends_on = None


def _json_type():
    # JSONB no PostgreSQL/Neon, JSON nos demais (SQLite de testes),
    # mesmo padrão de backend/models.py.
    return sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def _table_exists(name):
    return name in sa.inspect(op.get_bind()).get_table_names()


def upgrade():
    if not _table_exists("store_state_history"):
        op.create_table(
            "store_state_history",
            sa.Column("id", sa.String(length=36), primary_key=True),
            sa.Column("store_id", sa.String(length=36),
                      sa.ForeignKey("stores.id", ondelete="CASCADE"),
                      nullable=False),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("payload", _json_type(), nullable=False),
            sa.Column("checksum_sha256", sa.String(length=64),
                      nullable=False),
            sa.Column("source", sa.String(length=24), nullable=False,
                      server_default="snapshot"),
            sa.Column("device_id", sa.String(length=100), nullable=True),
            sa.Column("user_id", sa.String(length=36),
                      sa.ForeignKey("users.id", ondelete="SET NULL"),
                      nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True),
                      nullable=False),
        )
        op.create_index("ix_store_state_history_store_id",
                        "store_state_history", ["store_id"])
        op.create_index("ix_store_state_history_store_version",
                        "store_state_history", ["store_id", "version"])

    if not _table_exists("store_backups"):
        op.create_table(
            "store_backups",
            sa.Column("id", sa.String(length=36), primary_key=True),
            sa.Column("store_id", sa.String(length=36),
                      sa.ForeignKey("stores.id", ondelete="CASCADE"),
                      nullable=False),
            sa.Column("schema_version", sa.Integer(), nullable=False,
                      server_default="1"),
            sa.Column("source", sa.String(length=24), nullable=False,
                      server_default="manual"),
            sa.Column("document", _json_type(), nullable=False),
            sa.Column("checksum_sha256", sa.String(length=64),
                      nullable=False),
            sa.Column("table_counts", _json_type(), nullable=False),
            sa.Column("created_by", sa.String(length=36),
                      sa.ForeignKey("users.id", ondelete="SET NULL"),
                      nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True),
                      nullable=False),
        )
        op.create_index("ix_store_backups_store_id",
                        "store_backups", ["store_id"])


def downgrade():
    # Downgrade apaga o histórico de backups: só rode com cópia externa
    # dos documentos (GET /api/admin/backups/<id>) já guardada.
    if _table_exists("store_backups"):
        op.drop_table("store_backups")
    if _table_exists("store_state_history"):
        op.drop_table("store_state_history")
