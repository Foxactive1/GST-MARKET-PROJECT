"""Identidade por loja e tombstones de deleção (Etapa 3).

Desenho (ver LEIA-ME-ETAPA3.md):

- **Identidade**: o id gerado no frontend é o ``external_id``, único
  por loja ``(store_id, external_id)``. A PK ``id`` é a identidade
  interna. Linha nova usa ``id = external_id`` quando esse valor está
  livre globalmente (comportamento histórico, URLs/relatórios
  intactos); se outra loja já usa o mesmo id local, a linha nova
  ganha um UUID interno e o id local vive só em ``external_id``.
  Assim o mesmo id local sincroniza em duas lojas sem colidir, e
  nenhuma FK existente muda de tipo ou de alvo.
- **Tombstone sempre vence**: registro com linha em
  ``sync_tombstones`` nunca é recriado/atualizado pelo snapshot,
  mesmo vindo de dispositivo com base antiga (ou de resolução de
  conflito "manter local" com cópia velha). Não há "desfazer
  exclusão" do mesmo id: recriar o cadastro gera id novo (UUID no
  frontend). Deleção repetida é idempotente.
- **Soft-delete com preservação de histórico**: a linha relacional
  ganha ``deleted_at`` e sai das leituras/CRUD, mas continua existindo
  para as FKs (itens de venda/pedido, transações). Unicidades são
  liberadas para reuso (código do produto, CPF/código de fidelidade,
  CNPJ viram NULL; número do pedido ganha sufixo ``#del-...`` porque a
  coluna é NOT NULL e o número pode ser reutilizado). Cliente é
  anonimizado (nome/CPF/contato/nascimento apagados, ``raw_data``
  expurgado) porque venda histórica não pode perder o vínculo, mas
  também não deve reter dado pessoal de quem foi excluído.
"""
import uuid
from datetime import datetime, timezone

from . import db

# Entidades sincronizáveis que aceitam tombstone -> nome da classe.
ENTITY_MODELS = {
    "supplier": "Supplier",
    "client": "Client",
    "product": "Product",
    "cashier_session": "CashierSession",
    "sale": "Sale",
    "purchase_order": "PurchaseOrder",
    "fidelity_transaction": "FidelityTransaction",
    "price_history": "PriceHistory",
}

# Aliases aceitos no payload de deleções (nome da seção do snapshot).
ENTITY_ALIASES = {
    "suppliers": "supplier",
    "clients": "client",
    "products": "product",
    "pdvSession": "cashier_session",
    "sales": "sale",
    "pedidos": "purchase_order",
    "purchaseOrders": "purchase_order",
    "fidelityTransactions": "fidelity_transaction",
    "priceHistory": "price_history",
}

# Cadastro protegido: operador não cria/altera pelo snapshot, logo
# também não deleta (a deleção é recusada e reportada, sem bloquear o
# restante do sync; a fila do dispositivo a reenvia até um admin
# sincronizar do mesmo aparelho).
ADMIN_ONLY_DELETE_ENTITIES = {"supplier", "product", "price_history"}


def normalize_entity(value):
    """Nome canônico da entidade ou None se desconhecida."""
    if not isinstance(value, str):
        return None
    value = value.strip()
    if value in ENTITY_MODELS:
        return value
    return ENTITY_ALIASES.get(value)


def entity_model(entity):
    from . import models
    return getattr(models, ENTITY_MODELS[entity])


def find_by_external(model, store_id, external_id, include_deleted=True):
    """Linha da loja pelo id local (external_id).

    Fallback legado: linha criada por código pré-Etapa 3 (external_id
    NULL, id = id local) é encontrada e adotada (external_id = id),
    o que mantém o deploy rolante backend antigo -> novo seguro.
    """
    if not external_id:
        return None
    query = model.query.filter_by(store_id=store_id,
                                  external_id=external_id)
    if not include_deleted:
        query = query.filter(model.deleted_at.is_(None))
    row = query.first()
    if row is None:
        legacy = model.query.filter(
            model.store_id == store_id,
            model.id == external_id,
            model.external_id.is_(None),
        )
        if not include_deleted:
            legacy = legacy.filter(model.deleted_at.is_(None))
        row = legacy.first()
        if row is not None:
            row.external_id = external_id
    return row


def new_internal_id(model, external_id):
    """PK interna para linha nova: o próprio id local se livre.

    Se outra loja já usa esse id como PK, gera UUID — é exatamente o
    caso que antes derrubava o sync da segunda loja com 500.
    """
    if external_id and db.session.get(model, external_id) is None:
        return external_id
    return str(uuid.uuid4())


def tombstone_keys(store_id):
    """Conjunto {(entity, external_id)} deletado nesta loja."""
    from .models import SyncTombstone
    return {
        (row.entity, row.external_id)
        for row in SyncTombstone.query.filter_by(store_id=store_id).all()
    }


def _soft_delete_row(entity, row, when):
    """Marca deleted_at e aplica a semântica por entidade.

    Idempotente: linha já deletada não é tocada de novo (a
    anonimização/liberação de unicidade acontece uma única vez).
    """
    if row is None or row.deleted_at is not None:
        return False
    row.deleted_at = when
    if entity == "client":
        # Anonimização: o vínculo com vendas/fidelidade permanece,
        # o dado pessoal não. raw_data guardava o objeto original
        # inteiro (com CPF etc.), então é expurgado também.
        row.nome = "Cliente excluído"
        row.cpf = None
        row.phone = None
        row.email = None
        row.birth_date = None
        row.fidelity_code = None
        row.points = 0
        row.active = False
        row.raw_data = {"id": row.external_id or row.id, "deleted": True}
    elif entity == "supplier":
        # Nome preservado para leitura de pedidos históricos;
        # CNPJ/contato liberados (CNPJ pode ser recadastrado).
        row.cnpj = None
        row.phone = None
        row.email = None
        row.address = None
        row.active = False
        if isinstance(row.raw_data, dict):
            raw = dict(row.raw_data)
            for key in ("cnpj", "phone", "fone", "email", "address",
                        "endereco"):
                raw.pop(key, None)
            raw["deleted"] = True
            row.raw_data = raw
    elif entity == "product":
        # Nome/preço preservados (histórico); código liberado para
        # reuso em produto novo. Estoque (inventory) permanece como
        # registro, fora das leituras porque o produto está deletado.
        row.code = None
        row.active = False
    elif entity == "purchase_order":
        # number é NOT NULL e único por loja: sufixo libera o número
        # original (que o frontend pode reutilizar) sem apagar a
        # linha nem os itens. O número original fica em raw_data.
        suffix = f"#del-{(row.external_id or row.id)[:8]}"
        if not row.number.endswith(suffix):
            row.number = (row.number + suffix)[:40]
    # sale, cashier_session, fidelity_transaction, price_history:
    # só deleted_at. Venda/transação histórica nunca é apagada
    # fisicamente nem tem itens removidos pelo tombstone.
    return True


def apply_tombstone(store_id, entity, external_id, applied_version=None,
                    origin="snapshot", user_id=None,
                    client_deleted_at=None):
    """Registra/aplica uma deleção. Não faz commit.

    Retorna ``(tombstone, created)``. Repetir a mesma deleção devolve
    o tombstone existente (``created=False``) e não altera nada —
    inclusive o ``applied_version`` original, que é a referência da
    semântica de restauração de backup.
    """
    from .models import SyncTombstone
    tombstone = SyncTombstone.query.filter_by(
        store_id=store_id, entity=entity, external_id=external_id,
    ).first()
    created = False
    if tombstone is None:
        tombstone = SyncTombstone(
            store_id=store_id, entity=entity, external_id=external_id,
            client_deleted_at=client_deleted_at,
            applied_version=applied_version, origin=origin,
            user_id=user_id,
        )
        db.session.add(tombstone)
        created = True
    row = find_by_external(entity_model(entity), store_id, external_id)
    _soft_delete_row(entity, row, datetime.now(timezone.utc))
    db.session.flush()
    return tombstone, created


def current_state_version(store_id):
    from .models import StoreState
    row = StoreState.query.filter_by(store_id=store_id).first()
    return row.version if row else 0


# Seção do snapshot -> entidade, para expurgar o payload armazenado.
_PAYLOAD_SECTIONS = {
    "suppliers": "supplier",
    "clients": "client",
    "products": "product",
    "sales": "sale",
    "pedidos": "purchase_order",
    "purchaseOrders": "purchase_order",
    "fidelityTransactions": "fidelity_transaction",
    "priceHistory": "price_history",
}


def strip_tombstoned_from_payload(payload, keys):
    """Remove registros tombstonados do snapshot que será armazenado.

    Sem isto, o relacional ficaria correto mas o payload (o que a PWA
    lê em GET /api/state) continuaria trazendo o excluído de volta
    para a interface de qualquer dispositivo que restaurasse. O
    snapshot enviado pelo cliente não é alterado na resposta — só a
    cópia gravada em store_state/histórico. Retorna quantos registros
    foram removidos. Cotações legadas sem id não são identificáveis
    aqui e permanecem (o tombstone ainda bloqueia a normalização).
    """
    if not isinstance(payload, dict) or not keys:
        return 0
    removed = 0
    for section, entity in _PAYLOAD_SECTIONS.items():
        rows = payload.get(section)
        if not isinstance(rows, list):
            continue
        kept = [
            row for row in rows
            if not (isinstance(row, dict)
                    and (entity, str(row.get("id") or "").strip()) in keys)
        ]
        removed += len(rows) - len(kept)
        if len(kept) != len(rows):
            payload[section] = kept
    session = payload.get("pdvSession")
    if isinstance(session, dict):
        session_id = str(session.get("id")
                         or session.get("sessionId") or "").strip()
        if ("cashier_session", session_id) in keys:
            payload["pdvSession"] = None
            removed += 1
    return removed
