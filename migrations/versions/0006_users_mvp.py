"""Usuários MVP: troca obrigatória + último login.

Revision ID: 0006_users_mvp
Revises: 0005_store_identity_tombstones

Aditiva e idempotente, mesmo padrão das 0004/0005:

- ``users.must_change_password`` (boolean, NOT NULL, default false):
  ligado na criação com senha temporária, na redefinição pelo admin
  e na restauração de backup. Backfill: usuário já com a
  senha-placeholder de restauração (``!backup-restore-reset-required``,
  Etapa 2) nasce marcado, para a tela de usuários mostrar a pendência
  e a sessão antiga dele ficar limitada à troca de senha.
- ``users.last_login`` (timestamptz, anulável): último login com
  sucesso; NULL em quem nunca entrou (sem backfill inventado).

Nenhuma coluna existente é alterada; ``username`` continua único por
loja — login multi-loja resolve pela senha e pelo campo Loja, sem
renomear ninguém. Rodar de novo é no-op (inspector confere antes).
Ver LEIA-ME-USUARIOS.md para a ordem de deploy junto das Etapas 1-3.
"""
import sqlalchemy as sa
from alembic import op

revision = "0006_users_mvp"
down_revision = "0005_store_identity_tombstones"
branch_labels = None
depends_on = None

# Mesmo placeholder de backend/backup.py (não importar o app aqui:
# migração precisa rodar mesmo se o código da aplicação mudar).
RESTORED_PASSWORD_PLACEHOLDER = "!backup-restore-reset-required"


def _columns(table):
    inspector = sa.inspect(op.get_bind())
    if table not in inspector.get_table_names():
        return None
    return {c["name"] for c in inspector.get_columns(table)}


def upgrade():
    columns = _columns("users")
    if columns is None:
        return
    if "must_change_password" not in columns:
        op.add_column("users", sa.Column(
            "must_change_password", sa.Boolean(), nullable=False,
            server_default=sa.false()))
    if "last_login" not in columns:
        op.add_column("users", sa.Column(
            "last_login", sa.DateTime(timezone=True), nullable=True))
    # Backfill idempotente: senha travada por restauração antiga
    # fica marcada para troca obrigatória.
    op.execute(sa.text(
        "UPDATE users SET must_change_password = :flag "
        "WHERE password_hash = :placeholder"
    ).bindparams(flag=True, placeholder=RESTORED_PASSWORD_PLACEHOLDER))


def downgrade():
    # Downgrade perde o marcador de troca obrigatória e o last_login:
    # senhas temporárias vigentes continuam válidas sem troca forçada.
    # Só rode com backend/frontend também revertidos.
    columns = _columns("users")
    if columns is None:
        return
    with op.batch_alter_table("users") as batch:
        if "last_login" in columns:
            batch.drop_column("last_login")
        if "must_change_password" in columns:
            batch.drop_column("must_change_password")
