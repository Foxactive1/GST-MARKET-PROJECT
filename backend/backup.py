"""Backup JSONB versionado do GST Market (Etapa 2).

Duas camadas, conforme o plano de sincronização:

1. ``store_state_history`` — uma cópia do snapshot da PWA por versão aceita,
   com checksum SHA-256. Gravada na mesma transação do sync.
2. ``store_backups`` — exportação completa de TODAS as tabelas relacionais
   de uma loja num documento JSONB versionado (``schema_version``), com
   contagem e checksum por tabela e checksum global. Inclui dados criados
   só pelo CRUD relacional, que não estão no snapshot da PWA.

Segurança:
- ``users.password_hash`` NUNCA entra no documento. Ao restaurar, usuários
  voltam com um hash-placeholder inutilizável, ``must_change_password``
  ligado, e precisam que um admin redefina a senha (tela Usuários ou
  CLI ``reset-password``); a temporária é trocada no primeiro login.
- Restauração valida schema, contagens e checksums antes de tocar em
  qualquer linha; documento adulterado/corrompido é rejeitado.
- Restauração é dry-run por padrão. Aplicar exige confirmação explícita do
  chamador (endpoint admin com ``confirm="RESTAURAR"``) e gera antes um
  backup do estado atual (``source="pre-restore"``).
- Um backup só restaura na própria loja (``store_id`` precisa coincidir),
  para não vazar dados entre tenants.

Etapa 3 (identidade por loja + tombstones):
- ``schema_version`` 2: o documento inclui ``sync_tombstones`` e as
  colunas ``external_id``/``deleted_at`` das tabelas sincronizáveis.
  Backup v1 (pré-Etapa 3) continua restaurável: ``external_id`` é
  preenchido a partir do ``id`` (era o id local) e não há tombstones
  no documento.
- **Semântica de restauração x deleções**: restaurar um backup antigo
  NÃO desfaz deleções feitas depois dele. Tombstones atuais com
  ``applied_version`` maior que a versão do ``store_state`` do backup
  são preservados (união com os do backup; ``>=`` porque deleção via
  CRUD não avança a versão do snapshot) e reaplicados sobre os
  dados restaurados — inclusive re-anonimizar cliente excluído depois
  do backup. Quem precisa do cadastro de volta recria com id novo.
  O relatório traz ``tombstones_preserved`` (quantos).

Tipos não-JSON (Decimal, date, datetime, UUID, bytes) são codificados com
tag explícita ``{"__type__": ..., "value": ...}`` e decodificados de volta
ao tipo original na restauração, sem perda de precisão.
"""
import base64
import hashlib
import json
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal

from . import db

SCHEMA_VERSION = 2
SUPPORTED_SCHEMA_VERSIONS = (1, 2)
DOCUMENT_KIND = "gst-market-store-backup"
# Hash-placeholder: check_password_hash nunca valida contra ele. Usuário
# restaurado precisa redefinir a senha (flask create-user / fluxo admin).
RESTORED_PASSWORD_PLACEHOLDER = "!backup-restore-reset-required"
# Retenção do histórico de snapshot: últimas N versões por loja.
STATE_HISTORY_RETENTION = 30


class BackupError(Exception):
    """Erro de validação/restauração de backup (mensagem segura p/ cliente)."""

    def __init__(self, message, code="BACKUP_INVALID"):
        super().__init__(message)
        self.message = message
        self.code = code


def _models_in_fk_order():
    """Modelos exportáveis em ordem segura de inserção (pais antes de filhos).

    ``store_backups`` e ``store_state_history`` ficam fora de propósito:
    backup dentro de backup recursaria e o histórico é trilha, não estado.
    """
    from .models import (
        CashierSession, Category, Client, FidelityConfig,
        FidelityTransaction, Inventory, PriceHistory, Product,
        PurchaseOrder, PurchaseOrderItem, Sale, SaleItem, StockMovement,
        Store, StoreState, Supplier, SyncTombstone, User,
    )
    return [
        Store, User, Category, Supplier, Client, Product, Inventory,
        CashierSession, Sale, SaleItem, StockMovement, FidelityConfig,
        FidelityTransaction, PurchaseOrder, PurchaseOrderItem,
        PriceHistory, StoreState, SyncTombstone,
    ]


def _tables_for_schema(schema_version):
    """Tabelas esperadas por versão do documento (v1 não tinha
    ``sync_tombstones``)."""
    models = _models_in_fk_order()
    if schema_version == 1:
        models = [m for m in models
                  if m.__tablename__ != "sync_tombstones"]
    return models


# Colunas que nunca saem do servidor, por tabela.
_EXCLUDED_COLUMNS = {"users": {"password_hash"}}


def canonical_json(value):
    """JSON canônico (chaves ordenadas) — base reproduzível do checksum."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False)


def checksum_of(value):
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def encode_value(value):
    """Converte um valor de coluna para JSON sem perder tipo/precisão."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Decimal):
        return {"__type__": "decimal", "value": str(value)}
    if isinstance(value, datetime):
        return {"__type__": "datetime", "value": value.isoformat()}
    if isinstance(value, date):
        return {"__type__": "date", "value": value.isoformat()}
    if isinstance(value, uuid.UUID):
        return {"__type__": "uuid", "value": str(value)}
    if isinstance(value, (bytes, bytearray)):
        return {"__type__": "bytes",
                "value": base64.b64encode(bytes(value)).decode("ascii")}
    if isinstance(value, (dict, list)):
        # raw_data/payload JSONB: já é JSON, mas pode conter tipos aninhados
        # vindos do banco; codifica recursivamente por segurança.
        if isinstance(value, dict):
            return {str(k): encode_value(v) for k, v in value.items()}
        return [encode_value(v) for v in value]
    return {"__type__": "str", "value": str(value)}


def decode_value(value):
    """Inverso de :func:`encode_value`."""
    if isinstance(value, dict):
        tag = value.get("__type__")
        if tag == "decimal":
            return Decimal(value["value"])
        if tag == "datetime":
            return datetime.fromisoformat(value["value"])
        if tag == "date":
            return date.fromisoformat(value["value"])
        if tag == "uuid":
            return uuid.UUID(value["value"])
        if tag == "bytes":
            return base64.b64decode(value["value"])
        if tag == "str":
            return value["value"]
        return {k: decode_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [decode_value(v) for v in value]
    return value


def _row_sort_key(model, row):
    pk_cols = [c.name for c in model.__table__.primary_key.columns]
    return tuple(str(row.get(c)) for c in pk_cols)


def _export_table(model, store_id):
    excluded = _EXCLUDED_COLUMNS.get(model.__tablename__, set())
    columns = [c.name for c in model.__table__.columns
               if c.name not in excluded]
    query = model.query
    if model.__tablename__ == "stores":
        query = query.filter(model.id == store_id)
    else:
        query = query.filter(model.store_id == store_id)
    rows = []
    for obj in query.all():
        rows.append({name: encode_value(getattr(obj, name))
                     for name in columns})
    rows.sort(key=lambda r: _row_sort_key(model, r))
    return {"count": len(rows), "checksum_sha256": checksum_of(rows),
            "rows": rows}


def build_backup_document(store_id, source="manual", created_by=None):
    """Monta o documento de backup completo da loja (sem persistir)."""
    tables = {}
    for model in _models_in_fk_order():
        tables[model.__tablename__] = _export_table(model, store_id)
    document = {
        "kind": DOCUMENT_KIND,
        "schema_version": SCHEMA_VERSION,
        "store_id": store_id,
        "source": source,
        "created_by": created_by,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "tables": tables,
    }
    document["checksum_sha256"] = checksum_of(
        {k: document[k] for k in
         ("kind", "schema_version", "store_id", "tables")})
    return document


def create_store_backup(store_id, source="manual", created_by=None):
    """Exporta e persiste um ``StoreBackup``. Não faz commit."""
    from .models import StoreBackup
    document = build_backup_document(store_id, source=source,
                                     created_by=created_by)
    backup = StoreBackup(
        store_id=store_id,
        schema_version=SCHEMA_VERSION,
        source=source,
        document=document,
        checksum_sha256=document["checksum_sha256"],
        table_counts={name: t["count"]
                      for name, t in document["tables"].items()},
        created_by=created_by,
    )
    db.session.add(backup)
    db.session.flush()
    return backup


def validate_backup_document(document, expected_store_id=None):
    """Valida estrutura, contagens e checksums. Levanta BackupError.

    Retorna o relatório de validação (contagens por tabela) se íntegro.
    """
    if not isinstance(document, dict):
        raise BackupError("Documento de backup inválido.")
    if document.get("kind") != DOCUMENT_KIND:
        raise BackupError("Documento não é um backup do GST Market.")
    if document.get("schema_version") not in SUPPORTED_SCHEMA_VERSIONS:
        raise BackupError(
            "Versão de schema de backup não suportada: "
            f"{document.get('schema_version')!r}.")
    store_id = document.get("store_id")
    if not store_id or not isinstance(store_id, str):
        raise BackupError("Backup sem store_id.")
    if expected_store_id and store_id != expected_store_id:
        raise BackupError(
            "Backup pertence a outra loja; restauração recusada.",
            code="BACKUP_STORE_MISMATCH")
    tables = document.get("tables")
    if not isinstance(tables, dict):
        raise BackupError("Backup sem tabelas.")
    expected_tables = {m.__tablename__ for m in
                       _tables_for_schema(document["schema_version"])}
    if set(tables) != expected_tables:
        raise BackupError(
            "Conjunto de tabelas do backup diverge do esperado "
            f"(faltam {sorted(expected_tables - set(tables))}, "
            f"sobram {sorted(set(tables) - expected_tables)}).")
    counts = {}
    for name, table in tables.items():
        if not isinstance(table, dict) or not isinstance(
                table.get("rows"), list):
            raise BackupError(f"Tabela {name} malformada no backup.")
        rows = table["rows"]
        if table.get("count") != len(rows):
            raise BackupError(
                f"Contagem divergente na tabela {name}: "
                f"declarado {table.get('count')}, real {len(rows)}.")
        if table.get("checksum_sha256") != checksum_of(rows):
            raise BackupError(
                f"Checksum divergente na tabela {name}; "
                "backup corrompido ou adulterado.",
                code="BACKUP_CHECKSUM_MISMATCH")
        if name == "users" and any("password_hash" in r for r in rows):
            raise BackupError(
                "Backup contém password_hash; documento recusado por "
                "segurança.", code="BACKUP_CONTAINS_SECRET")
        counts[name] = len(rows)
    global_checksum = checksum_of(
        {k: document[k] for k in
         ("kind", "schema_version", "store_id", "tables")})
    if document.get("checksum_sha256") != global_checksum:
        raise BackupError(
            "Checksum global divergente; backup corrompido ou adulterado.",
            code="BACKUP_CHECKSUM_MISMATCH")
    return {"store_id": store_id,
            "schema_version": document["schema_version"],
            "table_counts": counts,
            "checksum_sha256": document["checksum_sha256"]}


def _current_counts(store_id):
    counts = {}
    for model in _models_in_fk_order():
        if model.__tablename__ == "stores":
            counts[model.__tablename__] = model.query.filter(
                model.id == store_id).count()
        else:
            counts[model.__tablename__] = model.query.filter(
                model.store_id == store_id).count()
    return counts


def restore_backup_document(document, store_id, dry_run=True):
    """Valida e (se ``dry_run=False``) restaura o backup na loja.

    Dry-run (padrão) só relata diferenças de contagem, sem tocar em nada.
    Aplicar substitui os dados da loja pelos do backup numa única
    transação do chamador (esta função faz flush, não commit) e confere as
    contagens finais; divergência levanta BackupError para rollback.
    O chamador é responsável por gerar o backup pré-restauração e por só
    chamar com ``dry_run=False`` após confirmação explícita do admin.
    """
    report = validate_backup_document(document, expected_store_id=store_id)

    # Etapa 3: deleções posteriores ao backup sobrevivem à restauração.
    # A referência é a versão do store_state dentro do backup: tombstone
    # atual com applied_version maior foi aplicado depois que o backup
    # foi tirado. Sem store_state no backup, a versão é 0 (preserva
    # todos). Tombstone sem applied_version (não deveria existir) é
    # preservado por segurança.
    from .models import SyncTombstone
    backup_state_rows = document["tables"].get("store_state", {}) \
        .get("rows", [])
    backup_state_version = max(
        (row.get("version") or 0 for row in backup_state_rows), default=0)
    backup_tombstone_keys = {
        (row.get("entity"), row.get("external_id"))
        for row in document["tables"].get("sync_tombstones", {})
        .get("rows", [])
    }
    preserved_tombstones = [
        {
            "entity": t.entity, "external_id": t.external_id,
            "client_deleted_at": t.client_deleted_at,
            "applied_version": t.applied_version,
            "origin": t.origin, "user_id": t.user_id,
        }
        for t in SyncTombstone.query.filter_by(store_id=store_id).all()
        if (t.entity, t.external_id) not in backup_tombstone_keys
        and (t.applied_version is None
             or t.applied_version >= backup_state_version)
    ]
    report["backup_state_version"] = backup_state_version
    report["tombstones_preserved"] = len(preserved_tombstones)

    current = _current_counts(store_id)
    report["dry_run"] = dry_run
    report["current_counts"] = current
    report["diff"] = {
        name: {"current": current[name], "backup": count,
               "delta": count - current[name]}
        for name, count in report["table_counts"].items()
    }
    if dry_run:
        report["applied"] = False
        return report

    models = _models_in_fk_order()
    # Apaga filhos antes dos pais; a linha da loja é atualizada, não apagada
    # (store_backups/store_state_history apontam para ela e devem sobreviver).
    for model in reversed(models):
        if model.__tablename__ == "stores":
            continue
        model.query.filter(model.store_id == store_id).delete(
            synchronize_session=False)
    db.session.flush()
    # Bulk delete não limpa o identity map: sem expirar, reinserir um id
    # que já estava carregado (ex.: o admin logado) gera conflito.
    db.session.expire_all()

    for model in models:
        # Backup v1 não tem sync_tombstones: tabela ausente = vazia.
        rows = document["tables"].get(
            model.__tablename__, {}).get("rows", [])
        valid_columns = {c.name for c in model.__table__.columns}
        for row in rows:
            values = {k: decode_value(v) for k, v in row.items()
                      if k in valid_columns}
            if model.__tablename__ == "stores":
                store = db.session.get(model, values["id"])
                if store is None:
                    db.session.add(model(**values))
                else:
                    for key, value in values.items():
                        if key != "id":
                            setattr(store, key, value)
                continue
            if model.__tablename__ == "users":
                # password_hash nunca veio no backup: conta volta
                # travada e marcada para troca obrigatória após a
                # redefinição pelo admin (MVP usuários). Backup antigo
                # sem as colunas novas também cai aqui.
                values["password_hash"] = RESTORED_PASSWORD_PLACEHOLDER
                values["must_change_password"] = True
            if model.__tablename__ == "sync_tombstones" \
                    and values.get("user_id"):
                backup_user_ids = {
                    row.get("id") for row in
                    document["tables"].get("users", {}).get("rows", [])}
                if values["user_id"] not in backup_user_ids:
                    values["user_id"] = None
            if "external_id" in valid_columns \
                    and not values.get("external_id"):
                # Backup v1 (ou linha legada): o id era o id local.
                values["external_id"] = values.get("id")
            db.session.add(model(**values))
        db.session.flush()

    # Reaplica as deleções posteriores ao backup sobre os dados
    # restaurados (soft-delete/anonimização de novo, se a linha voltou
    # com o backup) e grava os tombstones preservados.
    if preserved_tombstones:
        from .models import User
        from .tombstones import apply_tombstone
        for tombstone in preserved_tombstones:
            user_id = tombstone["user_id"]
            if user_id and db.session.get(User, user_id) is None:
                user_id = None
            apply_tombstone(
                store_id, tombstone["entity"],
                tombstone["external_id"],
                applied_version=tombstone["applied_version"],
                origin=tombstone["origin"],
                user_id=user_id,
                client_deleted_at=tombstone["client_deleted_at"])
        db.session.flush()

    # Payload restaurado também não traz excluído de volta para a PWA.
    from .models import StoreState
    from .tombstones import (strip_tombstoned_from_payload,
                             tombstone_keys)
    state_row = StoreState.query.filter_by(store_id=store_id).first()
    if state_row and isinstance(state_row.payload, dict):
        payload = dict(state_row.payload)
        if strip_tombstoned_from_payload(
                payload, tombstone_keys(store_id)):
            state_row.payload = payload
            db.session.flush()

    final = _current_counts(store_id)
    # Contagens conferem com o backup, exceto sync_tombstones, que
    # ganha os preservados; backup v1 nem tinha a tabela.
    expected_final = dict(report["table_counts"])
    if "sync_tombstones" in expected_final:
        expected_final["sync_tombstones"] += len(preserved_tombstones)
    if any(final[name] != count
           for name, count in expected_final.items()):
        raise BackupError(
            "Contagens pós-restauração divergem do backup; "
            "transação deve ser revertida.",
            code="BACKUP_RESTORE_MISMATCH")
    report["applied"] = True
    report["final_counts"] = final
    # Todos os usuários restaurados estão com a senha travada até um
    # admin redefinir (ver docstring do módulo).
    report["users_password_reset_required"] = final.get("users", 0)
    return report


def record_state_history(store_id, version, payload, source="snapshot",
                         user_id=None, device_id=None):
    """Grava uma versão do snapshot no histórico (mesma transação do sync).

    Aplica a retenção das últimas ``STATE_HISTORY_RETENTION`` versões.
    Não faz commit.
    """
    from .models import StoreStateHistory
    entry = StoreStateHistory(
        store_id=store_id, version=version, payload=payload,
        checksum_sha256=checksum_of(payload), source=source,
        user_id=user_id, device_id=device_id,
    )
    db.session.add(entry)
    db.session.flush()
    stale = (StoreStateHistory.query
             .filter_by(store_id=store_id)
             .order_by(StoreStateHistory.created_at.desc(),
                       StoreStateHistory.version.desc())
             .offset(STATE_HISTORY_RETENTION)
             .all())
    for old in stale:
        db.session.delete(old)
    return entry
