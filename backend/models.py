"""Tenant-scoped SQLAlchemy models for the GST Market database.

Etapa 3 (identidade por loja + tombstones): as tabelas sincronizáveis
(suppliers, clients, products, cashier_sessions, sales,
purchase_orders, fidelity_transactions, price_history) têm
``external_id`` — o id local gerado no frontend — único por loja
``(store_id, external_id)``, e ``deleted_at`` para soft-delete.
A PK ``id`` continua sendo a identidade interna: quando o mesmo id
local já existe em outra loja, a linha nova ganha um UUID interno e o
id local vive só em ``external_id`` (ver backend/tombstones.py).
``sync_tombstones`` registra cada deleção propagada para que snapshot
antigo de outro dispositivo não ressuscite o registro.
"""
import uuid
from datetime import datetime, timezone

from sqlalchemy import Index, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB

from . import db


def new_id():
    return str(uuid.uuid4())


_json_type = db.JSON().with_variant(JSONB, "postgresql")

# Tipos de observação de preço. Mantido como constante para validar no endpoint
# e como referência para quem for ler o schema.
PRICE_SOURCE_TYPES = ("own_store", "competitor", "supplier", "market_survey")


class Store(db.Model):
    __tablename__ = "stores"
    id = db.Column(db.String(36), primary_key=True, default=new_id)
    name = db.Column(db.String(160), nullable=False)
    # Cidade onde a loja está instalada. Usada como fallback quando o preço
    # registrado em PriceHistory não tem observed_city preenchido.
    city = db.Column(db.String(80), nullable=True, index=True)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))


class User(db.Model):
    __tablename__ = "users"
    id = db.Column(db.String(36), primary_key=True, default=new_id)
    store_id = db.Column(db.String(36), db.ForeignKey("stores.id", ondelete="CASCADE"), nullable=False, index=True)
    username = db.Column(db.String(80), nullable=False)
    name = db.Column(db.String(160), nullable=False)
    email = db.Column(db.String(254))
    password_hash = db.Column(db.String(256), nullable=False)
    role = db.Column(db.String(20), nullable=False, default="operador")
    active = db.Column(db.Boolean, nullable=False, default=True)
    # MVP usuários (migração 0006): troca obrigatória após criação com
    # senha temporária, redefinição pelo admin ou restauração de
    # backup. Enquanto True, só /api/auth/me e
    # /api/auth/change-password respondem (ver backend/__init__.py).
    must_change_password = db.Column(
        db.Boolean, nullable=False, default=False,
        server_default=db.false())
    # Último login com sucesso (NULL = nunca entrou).
    last_login = db.Column(db.DateTime(timezone=True), nullable=True)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))
    __table_args__ = (UniqueConstraint("store_id", "username", name="uq_users_store_username"),)


class Category(db.Model):
    __tablename__ = "categories"
    id = db.Column(db.String(36), primary_key=True, default=new_id)
    store_id = db.Column(db.String(36), db.ForeignKey("stores.id", ondelete="CASCADE"), nullable=False, index=True)
    name = db.Column(db.String(120), nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))
    __table_args__ = (UniqueConstraint("store_id", "name", name="uq_categories_store_name"),)


class Supplier(db.Model):
    __tablename__ = "suppliers"
    id = db.Column(db.String(36), primary_key=True, default=new_id)
    store_id = db.Column(db.String(36), db.ForeignKey("stores.id", ondelete="CASCADE"), nullable=False, index=True)
    # Etapa 3: id local do frontend, único por loja. NULL só em linhas
    # criadas por código pré-Etapa 3 antes do backfill da migração 0005.
    external_id = db.Column(db.String(100), nullable=True)
    deleted_at = db.Column(db.DateTime(timezone=True), nullable=True)
    nome = db.Column(db.String(160), nullable=False)
    cnpj = db.Column(db.String(24))
    phone = db.Column(db.String(40))
    email = db.Column(db.String(254))
    address = db.Column(db.Text)
    active = db.Column(db.Boolean, nullable=False, default=True)
    raw_data = db.Column(_json_type, nullable=False, default=dict)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))
    updated_at = db.Column(db.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc),
                           onupdate=lambda: datetime.now(timezone.utc))
    __table_args__ = (
        UniqueConstraint("store_id", "cnpj", name="uq_suppliers_store_cnpj"),
        UniqueConstraint("store_id", "external_id", name="uq_suppliers_store_external"),
    )


class Client(db.Model):
    __tablename__ = "clients"
    id = db.Column(db.String(36), primary_key=True, default=new_id)
    store_id = db.Column(db.String(36), db.ForeignKey("stores.id", ondelete="CASCADE"), nullable=False, index=True)
    # Etapa 3: id local do frontend, único por loja. NULL só em linhas
    # criadas por código pré-Etapa 3 antes do backfill da migração 0005.
    external_id = db.Column(db.String(100), nullable=True)
    deleted_at = db.Column(db.DateTime(timezone=True), nullable=True)
    nome = db.Column(db.String(160), nullable=False)
    cpf = db.Column(db.String(20))
    phone = db.Column(db.String(40))
    email = db.Column(db.String(254))
    birth_date = db.Column(db.Date)
    fidelity_code = db.Column(db.String(32))
    points = db.Column(db.Integer, nullable=False, default=0)
    total_purchases = db.Column(db.Numeric(14, 2), nullable=False, default=0)
    active = db.Column(db.Boolean, nullable=False, default=True)
    raw_data = db.Column(_json_type, nullable=False, default=dict)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))
    updated_at = db.Column(db.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc),
                           onupdate=lambda: datetime.now(timezone.utc))
    __table_args__ = (
        UniqueConstraint("store_id", "cpf", name="uq_clients_store_cpf"),
        UniqueConstraint("store_id", "fidelity_code", name="uq_clients_store_fidelity_code"),
        UniqueConstraint("store_id", "external_id", name="uq_clients_store_external"),
    )


class Product(db.Model):
    __tablename__ = "products"
    id = db.Column(db.String(36), primary_key=True, default=new_id)
    store_id = db.Column(db.String(36), db.ForeignKey("stores.id", ondelete="CASCADE"), nullable=False, index=True)
    # Etapa 3: id local do frontend, único por loja. NULL só em linhas
    # criadas por código pré-Etapa 3 antes do backfill da migração 0005.
    external_id = db.Column(db.String(100), nullable=True)
    deleted_at = db.Column(db.DateTime(timezone=True), nullable=True)
    code = db.Column(db.String(80))
    nome = db.Column(db.String(200), nullable=False)
    category_id = db.Column(db.String(36), db.ForeignKey("categories.id", ondelete="SET NULL"))
    categoria = db.Column(db.String(120))
    unit = db.Column(db.String(20), nullable=False, default="UN")
    preco = db.Column(db.Numeric(14, 2), nullable=False, default=0)
    cost = db.Column(db.Numeric(14, 2))
    qtd = db.Column(db.Numeric(14, 3), nullable=False, default=0)
    min_stock = db.Column(db.Numeric(14, 3), nullable=False, default=0)
    max_stock = db.Column(db.Numeric(14, 3))
    supplier_id = db.Column(db.String(36), db.ForeignKey("suppliers.id", ondelete="SET NULL"))
    expires_on = db.Column(db.Date)
    sold = db.Column(db.Numeric(14, 3), nullable=False, default=0)
    active = db.Column(db.Boolean, nullable=False, default=True)
    raw_data = db.Column(_json_type, nullable=False, default=dict)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))
    updated_at = db.Column(db.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc),
                           onupdate=lambda: datetime.now(timezone.utc))
    __table_args__ = (
        UniqueConstraint("store_id", "code", name="uq_products_store_code"),
        UniqueConstraint("store_id", "external_id", name="uq_products_store_external"),
    )


class Inventory(db.Model):
    __tablename__ = "inventory"
    store_id = db.Column(db.String(36), db.ForeignKey("stores.id", ondelete="CASCADE"), primary_key=True)
    product_id = db.Column(db.String(36), db.ForeignKey("products.id", ondelete="CASCADE"), primary_key=True)
    quantity = db.Column(db.Numeric(14, 3), nullable=False, default=0)
    min_stock = db.Column(db.Numeric(14, 3), nullable=False, default=0)
    updated_at = db.Column(db.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc),
                           onupdate=lambda: datetime.now(timezone.utc))


class CashierSession(db.Model):
    __tablename__ = "cashier_sessions"
    id = db.Column(db.String(100), primary_key=True)
    store_id = db.Column(db.String(36), db.ForeignKey("stores.id", ondelete="CASCADE"), nullable=False, index=True)
    # Etapa 3: id local do frontend, único por loja. NULL só em linhas
    # criadas por código pré-Etapa 3 antes do backfill da migração 0005.
    external_id = db.Column(db.String(100), nullable=True)
    deleted_at = db.Column(db.DateTime(timezone=True), nullable=True)
    operator_name = db.Column(db.String(160))
    opening_balance = db.Column(db.Numeric(14, 2), nullable=False, default=0)
    closing_balance = db.Column(db.Numeric(14, 2))
    total_sales = db.Column(db.Numeric(14, 2), nullable=False, default=0)
    sales_count = db.Column(db.Integer, nullable=False, default=0)
    status = db.Column(db.String(20), nullable=False, default="aberto")
    opened_at = db.Column(db.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))
    closed_at = db.Column(db.DateTime(timezone=True))
    raw_data = db.Column(_json_type, nullable=False, default=dict)


    __table_args__ = (UniqueConstraint("store_id", "external_id", name="uq_cashier_sessions_store_external"),)


class Sale(db.Model):
    __tablename__ = "sales"
    id = db.Column(db.String(100), primary_key=True)
    store_id = db.Column(db.String(36), db.ForeignKey("stores.id", ondelete="CASCADE"), nullable=False, index=True)
    # Etapa 3: id local do frontend, único por loja. NULL só em linhas
    # criadas por código pré-Etapa 3 antes do backfill da migração 0005.
    external_id = db.Column(db.String(100), nullable=True)
    deleted_at = db.Column(db.DateTime(timezone=True), nullable=True)
    client_id = db.Column(db.String(36), db.ForeignKey("clients.id", ondelete="SET NULL"))
    cashier_session_id = db.Column(db.String(100), db.ForeignKey("cashier_sessions.id", ondelete="SET NULL"))
    operator_name = db.Column(db.String(160))
    sold_at = db.Column(db.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))
    subtotal = db.Column(db.Numeric(14, 2), nullable=False, default=0)
    discount = db.Column(db.Numeric(14, 2), nullable=False, default=0)
    total = db.Column(db.Numeric(14, 2), nullable=False, default=0)
    payment_method = db.Column(db.String(40))
    amount_paid = db.Column(db.Numeric(14, 2))
    change_amount = db.Column(db.Numeric(14, 2))
    status = db.Column(db.String(20), nullable=False, default="concluida")
    notes = db.Column(db.Text)
    raw_data = db.Column(_json_type, nullable=False, default=dict)


    __table_args__ = (UniqueConstraint("store_id", "external_id", name="uq_sales_store_external"),)


class SaleItem(db.Model):
    __tablename__ = "sale_items"
    id = db.Column(db.BigInteger, primary_key=True, autoincrement=True)
    store_id = db.Column(db.String(36), db.ForeignKey("stores.id", ondelete="CASCADE"), nullable=False)
    sale_id = db.Column(db.String(100), db.ForeignKey("sales.id", ondelete="CASCADE"), nullable=False, index=True)
    product_id = db.Column(db.String(36), db.ForeignKey("products.id", ondelete="SET NULL"))
    product_name = db.Column(db.String(200), nullable=False)
    product_code = db.Column(db.String(80))
    quantity = db.Column(db.Numeric(14, 3), nullable=False)
    unit_price = db.Column(db.Numeric(14, 2), nullable=False)
    discount = db.Column(db.Numeric(14, 2), nullable=False, default=0)
    line_total = db.Column(db.Numeric(14, 2), nullable=False)
    raw_data = db.Column(_json_type, nullable=False, default=dict)


class StockMovement(db.Model):
    __tablename__ = "stock_movements"
    id = db.Column(db.String(100), primary_key=True)
    store_id = db.Column(db.String(36), db.ForeignKey("stores.id", ondelete="CASCADE"), nullable=False, index=True)
    product_id = db.Column(db.String(36), db.ForeignKey("products.id", ondelete="SET NULL"))
    user_id = db.Column(db.String(36), db.ForeignKey("users.id", ondelete="SET NULL"))
    movement_type = db.Column(db.String(24), nullable=False)
    quantity = db.Column(db.Numeric(14, 3), nullable=False)
    unit_cost = db.Column(db.Numeric(14, 2))
    reason = db.Column(db.String(160))
    reference = db.Column(db.String(100))
    occurred_at = db.Column(db.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))
    raw_data = db.Column(_json_type, nullable=False, default=dict)


class FidelityConfig(db.Model):
    __tablename__ = "fidelity_config"
    store_id = db.Column(db.String(36), db.ForeignKey("stores.id", ondelete="CASCADE"), primary_key=True)
    enabled = db.Column(db.Boolean, nullable=False, default=True)
    points_rate = db.Column(db.Numeric(12, 4), nullable=False, default=1)
    signup_bonus = db.Column(db.Integer, nullable=False, default=0)
    discount_points = db.Column(db.Integer, nullable=False, default=100)
    discount_value = db.Column(db.Numeric(12, 2), nullable=False, default=5)
    expiry_days = db.Column(db.Integer, nullable=False, default=365)
    birthday_bonus = db.Column(db.Boolean, nullable=False, default=False)
    first_purchase_bonus = db.Column(db.Boolean, nullable=False, default=False)
    updated_at = db.Column(db.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc),
                           onupdate=lambda: datetime.now(timezone.utc))


class FidelityTransaction(db.Model):
    __tablename__ = "fidelity_transactions"
    id = db.Column(db.String(100), primary_key=True)
    store_id = db.Column(db.String(36), db.ForeignKey("stores.id", ondelete="CASCADE"), nullable=False, index=True)
    # Etapa 3: id local do frontend, único por loja. NULL só em linhas
    # criadas por código pré-Etapa 3 antes do backfill da migração 0005.
    external_id = db.Column(db.String(100), nullable=True)
    deleted_at = db.Column(db.DateTime(timezone=True), nullable=True)
    client_id = db.Column(db.String(36), db.ForeignKey("clients.id", ondelete="CASCADE"), nullable=False, index=True)
    sale_id = db.Column(db.String(100), db.ForeignKey("sales.id", ondelete="SET NULL"))
    transaction_type = db.Column(db.String(24), nullable=False)
    points = db.Column(db.Integer, nullable=False)
    description = db.Column(db.String(240))
    expires_at = db.Column(db.DateTime(timezone=True))
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))
    raw_data = db.Column(_json_type, nullable=False, default=dict)


    __table_args__ = (UniqueConstraint("store_id", "external_id", name="uq_fidelity_transactions_store_external"),)


class PurchaseOrder(db.Model):
    __tablename__ = "purchase_orders"
    id = db.Column(db.String(100), primary_key=True)
    store_id = db.Column(db.String(36), db.ForeignKey("stores.id", ondelete="CASCADE"), nullable=False, index=True)
    # Etapa 3: id local do frontend, único por loja. NULL só em linhas
    # criadas por código pré-Etapa 3 antes do backfill da migração 0005.
    external_id = db.Column(db.String(100), nullable=True)
    deleted_at = db.Column(db.DateTime(timezone=True), nullable=True)
    supplier_id = db.Column(db.String(36), db.ForeignKey("suppliers.id", ondelete="SET NULL"))
    number = db.Column(db.String(40), nullable=False)
    status = db.Column(db.String(24), nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))
    sent_at = db.Column(db.DateTime(timezone=True))
    expected_at = db.Column(db.DateTime(timezone=True))
    received_at = db.Column(db.DateTime(timezone=True))
    estimated_total = db.Column(db.Numeric(14, 2), nullable=False, default=0)
    received_total = db.Column(db.Numeric(14, 2), nullable=False, default=0)
    notes = db.Column(db.Text)
    raw_data = db.Column(_json_type, nullable=False, default=dict)
    __table_args__ = (
        UniqueConstraint("store_id", "number", name="uq_purchase_orders_store_number"),
        UniqueConstraint("store_id", "external_id", name="uq_purchase_orders_store_external"),
    )


class PurchaseOrderItem(db.Model):
    __tablename__ = "purchase_order_items"
    id = db.Column(db.BigInteger, primary_key=True, autoincrement=True)
    store_id = db.Column(db.String(36), db.ForeignKey("stores.id", ondelete="CASCADE"), nullable=False)
    purchase_order_id = db.Column(db.String(100), db.ForeignKey("purchase_orders.id", ondelete="CASCADE"), nullable=False, index=True)
    product_id = db.Column(db.String(36), db.ForeignKey("products.id", ondelete="SET NULL"))
    product_name = db.Column(db.String(200), nullable=False)
    unit = db.Column(db.String(20))
    quantity_ordered = db.Column(db.Numeric(14, 3), nullable=False)
    quantity_received = db.Column(db.Numeric(14, 3), nullable=False, default=0)
    unit_cost = db.Column(db.Numeric(14, 2), nullable=False)
    suggested_price = db.Column(db.Numeric(14, 2))
    raw_data = db.Column(_json_type, nullable=False, default=dict)


class PriceHistory(db.Model):
    __tablename__ = "price_history"
    id = db.Column(db.String(100), primary_key=True)
    store_id = db.Column(db.String(36), db.ForeignKey("stores.id", ondelete="CASCADE"), nullable=False, index=True)
    # Etapa 3: id local do frontend, único por loja. NULL só em linhas
    # criadas por código pré-Etapa 3 antes do backfill da migração 0005.
    external_id = db.Column(db.String(100), nullable=True)
    deleted_at = db.Column(db.DateTime(timezone=True), nullable=True)
    product_id = db.Column(db.String(36), db.ForeignKey("products.id", ondelete="SET NULL"), index=True)
    product_name = db.Column(db.String(200), nullable=False)
    price = db.Column(db.Numeric(14, 2), nullable=False)
    source = db.Column(db.String(160))
    observed_at = db.Column(db.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))
    # Cidade onde o preço foi observado. Se NULL, herda Store.city via COALESCE
    # nas queries de agregação (ver /api/prices/average-by-region).
    observed_city = db.Column(db.String(80), nullable=True)
    # Distingue preço próprio (own_store) de preço de concorrente (competitor),
    # de custo de fornecedor (supplier) e de pesquisa de mercado (market_survey).
    source_type = db.Column(db.String(20), nullable=True)
    raw_data = db.Column(_json_type, nullable=False, default=dict)
    __table_args__ = (
        UniqueConstraint("store_id", "external_id", name="uq_price_history_store_external"),
        # Otimiza as consultas de média por região (store + cidade + produto + tempo).
        Index(
            "ix_price_history_region_lookup",
            "store_id", "observed_city", "product_name", "observed_at",
        ),
        # Otimiza as consultas de média simples por produto em uma loja.
        Index(
            "ix_price_history_product_time",
            "store_id", "product_name", "observed_at",
        ),
    )


class StoreState(db.Model):
    __tablename__ = "store_state"
    store_id = db.Column(db.String(36), db.ForeignKey("stores.id", ondelete="CASCADE"), primary_key=True)
    payload = db.Column(_json_type, nullable=False)
    version = db.Column(db.Integer, nullable=False, default=1)
    updated_at = db.Column(db.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc),
                           onupdate=lambda: datetime.now(timezone.utc))

class StoreStateHistory(db.Model):
    """Backup versionado do snapshot da PWA (Etapa 2).

    Uma linha por versão aceita de ``store_state``. Ao contrário de
    ``store_state`` (que guarda só a última versão), aqui cada sync aceito
    deixa uma cópia restaurável ponto-no-tempo, com checksum para detectar
    adulteração/corrupção antes de qualquer restauração.
    """
    __tablename__ = "store_state_history"
    id = db.Column(db.String(36), primary_key=True, default=new_id)
    store_id = db.Column(db.String(36), db.ForeignKey("stores.id", ondelete="CASCADE"),
                         nullable=False, index=True)
    version = db.Column(db.Integer, nullable=False)
    payload = db.Column(_json_type, nullable=False)
    checksum_sha256 = db.Column(db.String(64), nullable=False)
    # snapshot | state | restore
    source = db.Column(db.String(24), nullable=False, default="snapshot")
    device_id = db.Column(db.String(100))
    user_id = db.Column(db.String(36), db.ForeignKey("users.id", ondelete="SET NULL"))
    created_at = db.Column(db.DateTime(timezone=True), nullable=False,
                           default=lambda: datetime.now(timezone.utc))
    __table_args__ = (
        Index("ix_store_state_history_store_version", "store_id", "version"),
    )


class StoreBackup(db.Model):
    """Backup relacional completo de uma loja (Etapa 2).

    ``document`` é o documento JSONB versionado gerado por
    ``backend/backup.py``: todas as tabelas da loja, contagem e checksum
    por tabela e checksum global. ``users.password_hash`` nunca entra no
    documento. A restauração valida os checksums e, por padrão, roda em
    dry-run; aplicar exige confirmação explícita e gera antes um backup
    do estado atual (``source='pre-restore'``).
    """
    __tablename__ = "store_backups"
    id = db.Column(db.String(36), primary_key=True, default=new_id)
    store_id = db.Column(db.String(36), db.ForeignKey("stores.id", ondelete="CASCADE"),
                         nullable=False, index=True)
    schema_version = db.Column(db.Integer, nullable=False, default=1)
    # manual | scheduled | pre-restore
    source = db.Column(db.String(24), nullable=False, default="manual")
    document = db.Column(_json_type, nullable=False)
    checksum_sha256 = db.Column(db.String(64), nullable=False)
    table_counts = db.Column(_json_type, nullable=False, default=dict)
    created_by = db.Column(db.String(36), db.ForeignKey("users.id", ondelete="SET NULL"))
    created_at = db.Column(db.DateTime(timezone=True), nullable=False,
                           default=lambda: datetime.now(timezone.utc))


class SyncTombstone(db.Model):
    """Deleção propagada (Etapa 3): registro apagado não ressuscita.

    Uma linha por (loja, entidade, id local) deletado. O sync consulta
    esta tabela antes de extrair o snapshot: registro com tombstone é
    ignorado mesmo que um dispositivo com snapshot antigo o reenvie
    (tombstone sempre vence para o mesmo ``external_id``; recriar o
    cadastro gera um id novo no frontend). A linha relacional em si é
    soft-deletada (``deleted_at``), nunca apagada fisicamente pelo
    sync, para preservar FKs e histórico (itens de venda, pedidos).
    ``applied_version`` é a versão do snapshot em que a deleção foi
    aplicada (ou a versão vigente, em deleção via CRUD) e serve à
    semântica de restauração de backup (ver backend/backup.py).
    """
    __tablename__ = "sync_tombstones"
    id = db.Column(db.String(36), primary_key=True, default=new_id)
    store_id = db.Column(db.String(36), db.ForeignKey("stores.id", ondelete="CASCADE"),
                         nullable=False, index=True)
    # supplier | client | product | cashier_session | sale |
    # purchase_order | fidelity_transaction | price_history
    entity = db.Column(db.String(40), nullable=False)
    external_id = db.Column(db.String(100), nullable=False)
    # Relógio do dispositivo que deletou: só informativo, nunca ordena.
    client_deleted_at = db.Column(db.DateTime(timezone=True), nullable=True)
    applied_version = db.Column(db.Integer, nullable=True)
    # snapshot | crud | restore
    origin = db.Column(db.String(24), nullable=False, default="snapshot")
    user_id = db.Column(db.String(36), db.ForeignKey("users.id", ondelete="SET NULL"))
    created_at = db.Column(db.DateTime(timezone=True), nullable=False,
                           default=lambda: datetime.now(timezone.utc))
    __table_args__ = (
        UniqueConstraint("store_id", "entity", "external_id",
                         name="uq_sync_tombstones_store_entity_external"),
    )
