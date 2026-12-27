"""CRUD REST endpoints for GST Market business resources.

Todos os endpoints:
- Exigem JWT (@jwt_required)
- Filtram por store_id do usuário logado (isolamento multi-tenant)
- Só aceitam escrita para admin (role='admin')
- Retornam {items: [...]} para listas, {item: {...}} para item único

Etapa 3: o ``id`` exposto é o ``external_id`` (id local do frontend,
único por loja); a PK interna nunca vaza para o cliente. Leituras
ignoram linhas soft-deletadas (``deleted_at``) e DELETE de
produto/cliente/fornecedor grava tombstone (backend/tombstones.py),
para o próximo snapshot de um dispositivo antigo não ressuscitar o
registro. Categorias continuam com delete físico: são derivadas do
texto do produto no snapshot e não têm id local sincronizado.
"""
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from flask import Blueprint, jsonify, request
from flask_jwt_extended import get_jwt_identity, jwt_required

from . import db
from .models import (
    Category, Client, Inventory, Product, PurchaseOrder, PurchaseOrderItem,
    Sale, SaleItem, StockMovement, Supplier,
)
from .tombstones import (
    apply_tombstone, current_state_version, find_by_external,
)

resources = Blueprint("resources", __name__, url_prefix="/api")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _current_user():
    from .models import User
    user = db.session.get(User, get_jwt_identity())
    if not user or not user.active or user.role not in ("admin", "operador"):
        return None
    return user


def _require_admin():
    user = _current_user()
    if not user:
        return None, (jsonify(error="Sessão inválida."), 401)
    if user.role != "admin":
        return None, (jsonify(error="Acesso restrito a administradores."), 403)
    return user, None


def _external_id(row):
    return row.external_id or row.id


def _find(model, store_id, external_id, include_deleted=False):
    return find_by_external(model, store_id, external_id,
                            include_deleted=include_deleted)


def _delete_with_tombstone(user, entity, model, external_id, label):
    """DELETE = tombstone + soft-delete (idempotente)."""
    row = _find(model, user.store_id, external_id, include_deleted=True)
    if not row:
        return jsonify(error=f"{label} não encontrado."), 404
    already = row.deleted_at is not None
    apply_tombstone(user.store_id, entity, _external_id(row),
                    applied_version=current_state_version(user.store_id),
                    origin="crud", user_id=user.id)
    db.session.commit()
    return jsonify(deleted=True, soft=True, tombstone=True,
                   already_deleted=already)


def _decimal_or_none(value):
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except (InvalidOperation, TypeError, ValueError):
        return None


def _serialize_product(p, supplier_external_by_internal=None):
    supplier_id = p.supplier_id
    if supplier_id and supplier_external_by_internal is not None:
        supplier_id = supplier_external_by_internal.get(
            supplier_id, supplier_id)
    elif supplier_id:
        supplier = db.session.get(Supplier, supplier_id)
        supplier_id = _external_id(supplier) if supplier else supplier_id
    return {
        "id": _external_id(p), "code": p.code, "nome": p.nome,
        "category_id": p.category_id, "categoria": p.categoria,
        "unit": p.unit,
        "preco": float(p.preco or 0),
        "cost": float(p.cost) if p.cost is not None else None,
        "qtd": float(p.qtd or 0),
        "min_stock": float(p.min_stock or 0),
        "max_stock": float(p.max_stock) if p.max_stock is not None else None,
        "supplier_id": supplier_id,
        "expires_on": p.expires_on.isoformat() if p.expires_on else None,
        "sold": float(p.sold or 0),
        "active": p.active,
        "created_at": p.created_at.isoformat() if p.created_at else None,
        "updated_at": p.updated_at.isoformat() if p.updated_at else None,
    }


def _serialize_client(c):
    return {
        "id": _external_id(c), "nome": c.nome, "cpf": c.cpf,
        "phone": c.phone, "email": c.email,
        "birth_date": c.birth_date.isoformat() if c.birth_date else None,
        "fidelity_code": c.fidelity_code,
        "points": c.points,
        "total_purchases": float(c.total_purchases or 0),
        "active": c.active,
        "created_at": c.created_at.isoformat() if c.created_at else None,
    }


def _serialize_supplier(s):
    return {
        "id": _external_id(s), "nome": s.nome, "cnpj": s.cnpj,
        "phone": s.phone, "email": s.email,
        "address": s.address, "active": s.active,
        "created_at": s.created_at.isoformat() if s.created_at else None,
    }


def _serialize_category(c):
    return {"id": c.id, "name": c.name,
            "created_at": c.created_at.isoformat() if c.created_at else None}


# ---------------------------------------------------------------------------
# CATEGORIES
# ---------------------------------------------------------------------------
@resources.get("/categories")
@jwt_required()
def list_categories():
    user = _current_user()
    if not user:
        return jsonify(error="Sessão inválida."), 401
    items = Category.query.filter_by(store_id=user.store_id).order_by(Category.name).all()
    return jsonify(items=[_serialize_category(c) for c in items])


@resources.post("/categories")
@jwt_required()
def create_category():
    user, err = _require_admin()
    if err: return err
    body = request.get_json(silent=True) or {}
    name = str(body.get("name") or "").strip()
    if not name or len(name) > 120:
        return jsonify(error="Informe o nome da categoria (máx. 120)."), 400
    if Category.query.filter_by(store_id=user.store_id, name=name).first():
        return jsonify(error="Categoria já existe."), 409
    cat = Category(store_id=user.store_id, name=name)
    db.session.add(cat)
    db.session.commit()
    return jsonify(item=_serialize_category(cat)), 201


@resources.put("/categories/<string:cid>")
@jwt_required()
def update_category(cid):
    user, err = _require_admin()
    if err: return err
    cat = Category.query.filter_by(id=cid, store_id=user.store_id).first()
    if not cat:
        return jsonify(error="Categoria não encontrada."), 404
    body = request.get_json(silent=True) or {}
    name = str(body.get("name") or "").strip()
    if not name or len(name) > 120:
        return jsonify(error="Informe o nome da categoria (máx. 120)."), 400
    cat.name = name
    db.session.commit()
    return jsonify(item=_serialize_category(cat))


@resources.delete("/categories/<string:cid>")
@jwt_required()
def delete_category(cid):
    user, err = _require_admin()
    if err: return err
    cat = Category.query.filter_by(id=cid, store_id=user.store_id).first()
    if not cat:
        return jsonify(error="Categoria não encontrada."), 404
    db.session.delete(cat)
    db.session.commit()
    return jsonify(deleted=True)


# ---------------------------------------------------------------------------
# PRODUCTS
# ---------------------------------------------------------------------------
@resources.get("/products")
@jwt_required()
def list_products():
    user = _current_user()
    if not user:
        return jsonify(error="Sessão inválida."), 401
    q = Product.query.filter_by(store_id=user.store_id) \
        .filter(Product.deleted_at.is_(None))
    search = request.args.get("search", "").strip()
    if search:
        like = f"%{search.lower()}%"
        q = q.filter(db.or_(db.func.lower(Product.nome).like(like),
                            db.func.lower(Product.code).like(like)))
    active_only = request.args.get("active", "true").lower() != "false"
    if active_only:
        q = q.filter_by(active=True)
    try:
        limit = min(max(int(request.args.get("limit", 500)), 1), 1000)
    except (TypeError, ValueError):
        limit = 500
    items = q.order_by(Product.nome).limit(limit).all()
    supplier_map = {
        row.id: _external_id(row)
        for row in Supplier.query.filter_by(store_id=user.store_id).all()
    }
    return jsonify(items=[_serialize_product(p, supplier_map)
                          for p in items])


@resources.get("/products/<string:pid>")
@jwt_required()
def get_product(pid):
    user = _current_user()
    if not user:
        return jsonify(error="Sessão inválida."), 401
    p = _find(Product, user.store_id, pid)
    if not p:
        return jsonify(error="Produto não encontrado."), 404
    return jsonify(item=_serialize_product(p))


def _apply_product_body(product, body, store_id=None):
    """Aplica campos do body ao product. Retorna (ok, mensagem)."""
    if "nome" in body:
        nome = str(body["nome"]).strip()
        if not nome or len(nome) > 200:
            return False, "Nome do produto inválido (máx. 200)."
        product.nome = nome
    if "code" in body:
        product.code = str(body["code"] or "").strip()[:80] or None
    if "categoria" in body:
        product.categoria = str(body["categoria"] or "").strip()[:120] or None
    if "category_id" in body:
        category_id = str(body["category_id"] or "").strip() or None
        if category_id and store_id and not Category.query.filter_by(
                id=category_id, store_id=store_id).first():
            return False, "Categoria não encontrada nesta loja."
        product.category_id = category_id
    if "unit" in body:
        product.unit = str(body["unit"] or "UN").strip()[:20]
    if "preco" in body:
        preco = _decimal_or_none(body["preco"])
        if preco is None or preco < 0:
            return False, "Preço inválido."
        product.preco = preco
    if "cost" in body:
        product.cost = _decimal_or_none(body["cost"])
    if "qtd" in body:
        qtd = _decimal_or_none(body["qtd"])
        if qtd is None or qtd < 0:
            return False, "Quantidade inválida."
        product.qtd = qtd
    if "min_stock" in body:
        product.min_stock = _decimal_or_none(body["min_stock"]) or Decimal("0")
    if "max_stock" in body:
        product.max_stock = _decimal_or_none(body["max_stock"])
    if "supplier_id" in body:
        supplier_external = str(body["supplier_id"] or "").strip() or None
        if supplier_external and store_id:
            supplier = _find(Supplier, store_id, supplier_external)
            if not supplier:
                return False, "Fornecedor não encontrado nesta loja."
            product.supplier_id = supplier.id
        else:
            product.supplier_id = supplier_external
    if "active" in body:
        product.active = bool(body["active"])
    return True, None


@resources.post("/products")
@jwt_required()
def create_product():
    user, err = _require_admin()
    if err: return err
    body = request.get_json(silent=True) or {}
    p = Product(store_id=user.store_id, nome="")
    ok, msg = _apply_product_body(p, body, store_id=user.store_id)
    if not ok:
        return jsonify(error=msg), 400
    if not p.nome:
        return jsonify(error="Nome do produto obrigatório."), 400
    if p.code and Product.query.filter_by(
            store_id=user.store_id, code=p.code).filter(
            Product.deleted_at.is_(None)).first():
        return jsonify(error="Já existe produto com esse código."), 409
    db.session.add(p)
    db.session.flush()
    # Criado pelo CRUD: external_id = id interno gerado, para o
    # snapshot que adotar este id encontrar a mesma linha.
    p.external_id = p.id
    db.session.commit()
    return jsonify(item=_serialize_product(p)), 201


@resources.put("/products/<string:pid>")
@jwt_required()
def update_product(pid):
    user, err = _require_admin()
    if err: return err
    p = _find(Product, user.store_id, pid)
    if not p:
        return jsonify(error="Produto não encontrado."), 404
    body = request.get_json(silent=True) or {}
    ok, msg = _apply_product_body(p, body, store_id=user.store_id)
    if not ok:
        return jsonify(error=msg), 400
    if p.code and Product.query.filter(
            Product.store_id == user.store_id, Product.code == p.code,
            Product.id != p.id,
            Product.deleted_at.is_(None)).first():
        db.session.rollback()
        return jsonify(error="Já existe produto com esse código."), 409
    db.session.commit()
    return jsonify(item=_serialize_product(p))


@resources.delete("/products/<string:pid>")
@jwt_required()
def delete_product(pid):
    user, err = _require_admin()
    if err: return err
    # Tombstone + soft-delete: preserva histórico de vendas e impede
    # ressurreição pelo snapshot de outro dispositivo.
    return _delete_with_tombstone(user, "product", Product, pid,
                                  "Produto")


# ---------------------------------------------------------------------------
# CLIENTS
# ---------------------------------------------------------------------------
@resources.get("/clients")
@jwt_required()
def list_clients():
    user = _current_user()
    if not user:
        return jsonify(error="Sessão inválida."), 401
    q = Client.query.filter_by(store_id=user.store_id) \
        .filter(Client.deleted_at.is_(None))
    search = request.args.get("search", "").strip()
    if search:
        like = f"%{search.lower()}%"
        q = q.filter(db.or_(db.func.lower(Client.nome).like(like),
                            db.func.lower(Client.cpf).like(like)))
    items = q.order_by(Client.nome).limit(500).all()
    return jsonify(items=[_serialize_client(c) for c in items])


@resources.post("/clients")
@jwt_required()
def create_client():
    user = _current_user()
    if not user:
        return jsonify(error="Sessão inválida."), 401
    body = request.get_json(silent=True) or {}
    nome = str(body.get("nome") or "").strip()
    if not nome or len(nome) > 160:
        return jsonify(error="Informe o nome do cliente."), 400
    c = Client(store_id=user.store_id, nome=nome)
    c.cpf = str(body.get("cpf") or "").strip() or None
    c.phone = str(body.get("phone") or "").strip() or None
    c.email = str(body.get("email") or "").strip() or None
    if c.cpf and Client.query.filter_by(
            store_id=user.store_id, cpf=c.cpf).filter(
            Client.deleted_at.is_(None)).first():
        return jsonify(error="CPF já cadastrado."), 409
    db.session.add(c)
    db.session.flush()
    c.external_id = c.id
    db.session.commit()
    return jsonify(item=_serialize_client(c)), 201


@resources.put("/clients/<string:cid>")
@jwt_required()
def update_client(cid):
    user = _current_user()
    if not user:
        return jsonify(error="Sessão inválida."), 401
    c = _find(Client, user.store_id, cid)
    if not c:
        return jsonify(error="Cliente não encontrado."), 404
    body = request.get_json(silent=True) or {}
    if "nome" in body:
        c.nome = str(body["nome"]).strip()[:160] or c.nome
    if "phone" in body:  c.phone = str(body["phone"] or "").strip() or None
    if "email" in body:  c.email = str(body["email"] or "").strip() or None
    if "cpf" in body:    c.cpf = str(body["cpf"] or "").strip() or None
    if "active" in body: c.active = bool(body["active"])
    if c.cpf and Client.query.filter(
            Client.store_id == user.store_id, Client.cpf == c.cpf,
            Client.id != c.id, Client.deleted_at.is_(None)).first():
        db.session.rollback()
        return jsonify(error="CPF já cadastrado."), 409
    db.session.commit()
    return jsonify(item=_serialize_client(c))


@resources.delete("/clients/<string:cid>")
@jwt_required()
def delete_client(cid):
    user, err = _require_admin()
    if err: return err
    return _delete_with_tombstone(user, "client", Client, cid,
                                  "Cliente")


# ---------------------------------------------------------------------------
# SUPPLIERS
# ---------------------------------------------------------------------------
@resources.get("/suppliers")
@jwt_required()
def list_suppliers():
    user = _current_user()
    if not user:
        return jsonify(error="Sessão inválida."), 401
    items = (Supplier.query.filter_by(store_id=user.store_id)
             .filter(Supplier.deleted_at.is_(None))
             .order_by(Supplier.nome).all())
    return jsonify(items=[_serialize_supplier(s) for s in items])


@resources.post("/suppliers")
@jwt_required()
def create_supplier():
    user, err = _require_admin()
    if err: return err
    body = request.get_json(silent=True) or {}
    nome = str(body.get("nome") or "").strip()
    if not nome:
        return jsonify(error="Informe o nome do fornecedor."), 400
    s = Supplier(store_id=user.store_id, nome=nome)
    s.cnpj = str(body.get("cnpj") or "").strip() or None
    s.phone = str(body.get("phone") or "").strip() or None
    s.email = str(body.get("email") or "").strip() or None
    s.address = str(body.get("address") or "").strip() or None
    if s.cnpj and Supplier.query.filter_by(
            store_id=user.store_id, cnpj=s.cnpj).filter(
            Supplier.deleted_at.is_(None)).first():
        return jsonify(error="CNPJ já cadastrado."), 409
    db.session.add(s)
    db.session.flush()
    s.external_id = s.id
    db.session.commit()
    return jsonify(item=_serialize_supplier(s)), 201


@resources.put("/suppliers/<string:sid>")
@jwt_required()
def update_supplier(sid):
    user, err = _require_admin()
    if err: return err
    s = _find(Supplier, user.store_id, sid)
    if not s:
        return jsonify(error="Fornecedor não encontrado."), 404
    body = request.get_json(silent=True) or {}
    if "nome" in body:    s.nome = str(body["nome"]).strip()[:160] or s.nome
    if "phone" in body:   s.phone = str(body["phone"] or "").strip() or None
    if "email" in body:   s.email = str(body["email"] or "").strip() or None
    if "cnpj" in body:    s.cnpj = str(body["cnpj"] or "").strip() or None
    if "address" in body: s.address = str(body["address"] or "").strip() or None
    if "active" in body:  s.active = bool(body["active"])
    if s.cnpj and Supplier.query.filter(
            Supplier.store_id == user.store_id, Supplier.cnpj == s.cnpj,
            Supplier.id != s.id,
            Supplier.deleted_at.is_(None)).first():
        db.session.rollback()
        return jsonify(error="CNPJ já cadastrado."), 409
    db.session.commit()
    return jsonify(item=_serialize_supplier(s))


@resources.delete("/suppliers/<string:sid>")
@jwt_required()
def delete_supplier(sid):
    user, err = _require_admin()
    if err: return err
    return _delete_with_tombstone(user, "supplier", Supplier, sid,
                                  "Fornecedor")

# ---------------------------------------------------------------------------
# STOCK MOVEMENTS — append-only audit ledger
# ---------------------------------------------------------------------------
_STOCK_MOVEMENT_TYPES = {"entrada", "saida", "ajuste", "devolucao", "perda"}


def _stock_movement_matches(existing, product, movement_type,
                              quantity, unit_cost, reason, reference,
                              occurred_at, raw_data):
    """Return True only when an idempotent retry repeats the same event."""
    try:
        stored_date = existing.occurred_at
        if stored_date.tzinfo is None:
            stored_date = stored_date.replace(tzinfo=timezone.utc)
        else:
            stored_date = stored_date.astimezone(timezone.utc)
        expected_date = occurred_at.astimezone(timezone.utc)
        return (
            existing.product_id == product.id
            and existing.movement_type == movement_type
            and Decimal(str(existing.quantity)) == quantity
            and (
                (existing.unit_cost is None and unit_cost is None)
                or (
                    existing.unit_cost is not None
                    and unit_cost is not None
                    and Decimal(str(existing.unit_cost)) == unit_cost
                )
            )
            and existing.reason == reason
            and existing.reference == reference
            and stored_date == expected_date
            and (existing.raw_data or {}) == raw_data
        )
    except (AttributeError, InvalidOperation, TypeError, ValueError):
        return False


def _serialize_stock_movement(movement):
    raw = movement.raw_data if isinstance(movement.raw_data, dict) else {}
    return {
        "id": movement.id,
        "productId": raw.get("product_external_id"),
        "product_id": movement.product_id,
        "type": movement.movement_type,
        "quantity": float(movement.quantity),
        "unitCost": float(movement.unit_cost) if movement.unit_cost is not None else None,
        "reason": movement.reason,
        "reference": movement.reference,
        "date": movement.occurred_at.isoformat() if movement.occurred_at else None,
        "userId": movement.user_id,
        "oldStock": raw.get("old_stock"),
        "newStock": raw.get("new_stock"),
    }


@resources.post("/stock-movements")
@jwt_required()
def create_stock_movement():
    """Append an idempotent audit event; stock balance is changed elsewhere."""
    user = _current_user()
    if not user:
        return jsonify(error="Sessão inválida."), 401

    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify(error="Corpo JSON inválido."), 400

    movement_id = str(body.get("id") or "").strip()
    product_external_id = str(body.get("productId") or "").strip()
    movement_type = str(body.get("type") or "").strip().lower()
    if not movement_id or len(movement_id) > 100:
        return jsonify(error="Identificador da movimentação inválido."), 400
    if not product_external_id or len(product_external_id) > 100:
        return jsonify(error="Produto obrigatório ou identificador inválido."), 400
    if movement_type not in _STOCK_MOVEMENT_TYPES:
        return jsonify(error="Tipo de movimentação inválido."), 400

    try:
        quantity = Decimal(str(body.get("quantity")))
    except (InvalidOperation, TypeError, ValueError):
        return jsonify(error="Quantidade inválida."), 400
    if not quantity.is_finite() or quantity <= 0 or quantity > Decimal("99999999999.999"):
        return jsonify(error="Quantidade deve ser positiva e estar dentro do limite permitido."), 400
    if quantity.as_tuple().exponent < -3:
        return jsonify(error="Quantidade aceita no máximo três casas decimais."), 400

    unit_cost = None
    if body.get("unitCost") not in (None, ""):
        try:
            unit_cost = Decimal(str(body["unitCost"]))
        except (InvalidOperation, TypeError, ValueError):
            return jsonify(error="Custo unitário inválido."), 400
        if not unit_cost.is_finite() or unit_cost < 0 or unit_cost > Decimal("999999999999.99"):
            return jsonify(error="Custo unitário inválido."), 400

    reason = str(body.get("reason") or "").strip() or None
    reference = str(body.get("reference") or "").strip() or None
    if reason and len(reason) > 160:
        return jsonify(error="Motivo excede 160 caracteres."), 400
    if reference and len(reference) > 100:
        return jsonify(error="Referência excede 100 caracteres."), 400

    occurred_at = datetime.now(timezone.utc)
    if body.get("date"):
        try:
            occurred_at = datetime.fromisoformat(
                str(body["date"]).replace("Z", "+00:00"))
            if occurred_at.tzinfo is None:
                occurred_at = occurred_at.replace(tzinfo=timezone.utc)
            else:
                occurred_at = occurred_at.astimezone(timezone.utc)
        except (TypeError, ValueError):
            return jsonify(error="Data da movimentação inválida."), 400

    product = _find(Product, user.store_id, product_external_id)
    if not product:
        return jsonify(error="Produto não encontrado nesta loja."), 404

    raw_data = {
        "product_external_id": product_external_id,
        "product_name": str(body.get("productName") or product.nome)[:200],
    }
    for source, target in (("oldStock", "old_stock"), ("newStock", "new_stock")):
        if source in body:
            try:
                value = Decimal(str(body[source]))
                if not value.is_finite():
                    raise InvalidOperation()
                raw_data[target] = float(value)
            except (InvalidOperation, TypeError, ValueError):
                return jsonify(error=f"Campo {source} inválido."), 400

    # A PK global funciona como chave de idempotência: o retry só é aceito
    # quando repete o mesmo evento. Reutilização do ID com outro conteúdo
    # é conflito explícito, não um ACK silencioso do evento anterior.
    existing = db.session.get(StockMovement, movement_id)
    if existing:
        if existing.store_id != user.store_id:
            return jsonify(error="Identificador de movimentação já utilizado.",
                           code="IDEMPOTENCY_CONFLICT"), 409
        if not _stock_movement_matches(
                existing, product, movement_type, quantity, unit_cost,
                reason, reference, occurred_at, raw_data):
            return jsonify(
                error="O ID da movimentação já foi utilizado com outro conteúdo.",
                code="IDEMPOTENCY_CONFLICT"), 409
        return jsonify(item=_serialize_stock_movement(existing)), 200

    movement = StockMovement(
        id=movement_id,
        store_id=user.store_id,
        product_id=product.id,
        user_id=user.id,
        movement_type=movement_type,
        quantity=quantity,
        unit_cost=unit_cost,
        reason=reason,
        reference=reference,
        occurred_at=occurred_at,
        raw_data=raw_data,
    )
    db.session.add(movement)
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        # A concurrent retry may have inserted the same id. Return it only
        # when it belongs to this tenant; never disclose another tenant row.
        existing = db.session.get(StockMovement, movement_id)
        if existing and existing.store_id == user.store_id:
            if _stock_movement_matches(
                    existing, product, movement_type, quantity, unit_cost,
                    reason, reference, occurred_at, raw_data):
                return jsonify(item=_serialize_stock_movement(existing)), 200
            return jsonify(
                error="O ID da movimentação já foi utilizado com outro conteúdo.",
                code="IDEMPOTENCY_CONFLICT"), 409
        if existing:
            return jsonify(error="Identificador de movimentação já utilizado.",
                           code="IDEMPOTENCY_CONFLICT"), 409
        raise
    return jsonify(item=_serialize_stock_movement(movement)), 201


@resources.get("/stock-movements")
@jwt_required()
def list_stock_movements():
    user = _current_user()
    if not user:
        return jsonify(error="Sessão inválida."), 401

    query = StockMovement.query.filter_by(store_id=user.store_id)
    product_external_id = request.args.get("product_id", "").strip()
    if product_external_id:
        product = _find(Product, user.store_id, product_external_id)
        if not product:
            return jsonify(items=[], total=0, limit=0, offset=0), 200
        query = query.filter_by(product_id=product.id)

    try:
        limit = min(200, max(1, int(request.args.get("limit", 100))))
        offset = max(0, int(request.args.get("offset", 0)))
    except (TypeError, ValueError):
        return jsonify(error="Paginação inválida."), 400

    total = query.count()
    items = (query.order_by(
        StockMovement.occurred_at.desc(), StockMovement.id.desc())
        .offset(offset).limit(limit).all())
    return jsonify(
        items=[_serialize_stock_movement(item) for item in items],
        total=total, limit=limit, offset=offset,
    )
