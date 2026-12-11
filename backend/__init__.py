"""Flask API for GST Market, backed by PostgreSQL/Neon.

Price intelligence layer:
- ``/api/prices/history``       → registro de cotações (já existia)
- ``/api/prices/average``       → média por produto, por loja
- ``/api/prices/average-by-region`` → média por produto, por região (Franca, Ribeirão Preto, ...)
- ``/api/prices/external``      → enriquecimento opcional (Google Shopping via SerpAPI)
- ``/api/price-search``         → mantido para compatibilidade, degrada graciosamente sem token ML
"""
import json
import os
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from urllib.error import HTTPError, URLError
from urllib.parse import quote_plus, urlencode
from urllib.request import Request as UrlRequest, urlopen

from .resources import resources as resources_bp
app.register_blueprint(resources_bp)
from dotenv import load_dotenv
from flask import Flask, jsonify, request
from flask_cors import CORS
from flask_jwt_extended import JWTManager, create_access_token, get_jwt_identity, jwt_required
from flask_migrate import Migrate
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import func, text
from sqlalchemy.dialects.postgresql import JSONB
from werkzeug.security import check_password_hash, generate_password_hash

load_dotenv()
db = SQLAlchemy()
migrate = Migrate()
jwt = JWTManager()


# ---------------------------------------------------------------------------
# Constantes de integração externa
# ---------------------------------------------------------------------------
_BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Safari/537.36"
)

# Cache em memória por processo (Gunicorn sync = 1 worker → cache efetivo).
# Se escalar para múltiplos workers, troque por Redis/Flask-Caching.
_PRICE_SEARCH_CACHE: dict[str, tuple[float, list]] = {}
_PRICE_SEARCH_CACHE_TTL = 300.0
_PRICE_SEARCH_CACHE_MAX = 500

_GENERIC_PRICE_CACHE: dict[str, tuple[float, list]] = {}
_GENERIC_PRICE_CACHE_TTL = 3600.0
_GENERIC_PRICE_CACHE_MAX = 200

_SOURCE_TYPES = {"own_store", "competitor", "supplier", "market_survey"}


def _is_production():
    return os.getenv("APP_ENV", "").strip().lower() in {"production", "prod"}


def _database_url():
    value = os.getenv("DATABASE_URL", "").strip()
    if not value:
        if _is_production():
            raise RuntimeError("DATABASE_URL é obrigatória em produção; configure o PostgreSQL/Neon.")
        value = "sqlite:///gst-market-dev.db"
    if value.startswith("postgres://"):
        value = value.replace("postgres://", "postgresql+psycopg://", 1)
    elif value.startswith("postgresql://"):
        value = value.replace("postgresql://", "postgresql+psycopg://", 1)
    return value


def create_app(test_config=None):
    app = Flask(__name__)
    production = _is_production()
    app.config.update(
        SECRET_KEY=os.getenv("SECRET_KEY") or (None if production else "dev-only-change-me"),
        SQLALCHEMY_DATABASE_URI=_database_url(),
        SQLALCHEMY_TRACK_MODIFICATIONS=False,
        SQLALCHEMY_ENGINE_OPTIONS={"pool_pre_ping": True, "pool_recycle": 300},
        JWT_SECRET_KEY=os.getenv("JWT_SECRET_KEY") or os.getenv("SECRET_KEY") or (None if production else "dev-only-change-me"),
        JWT_ACCESS_TOKEN_EXPIRES=timedelta(hours=8),
        MAX_CONTENT_LENGTH=16 * 1024 * 1024,
    )
    if test_config:
        app.config.update(test_config)
    if not app.config.get("SECRET_KEY") or not app.config.get("JWT_SECRET_KEY"):
        raise RuntimeError("Configure SECRET_KEY e JWT_SECRET_KEY no ambiente de produção.")

    db.init_app(app)
    migrate.init_app(app, db)
    jwt.init_app(app)

    raw_origins = os.getenv("CORS_ORIGINS", "")
    origins = [origin.strip() for origin in raw_origins.split(",") if origin.strip()]
    if production and not origins:
        raise RuntimeError("Configure CORS_ORIGINS com a origem HTTPS do frontend em produção.")
    CORS(app, resources={r"/api/*": {"origins": origins or ["http://localhost:8000", "http://127.0.0.1:8000"]}},
         allow_headers=["Content-Type", "Authorization", "If-Match"],
         methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"])

    from .models import PriceHistory, Product, Store, StoreState, User  # register SQLAlchemy models

    # -----------------------------------------------------------------------
    # Health
    # -----------------------------------------------------------------------
    @app.get("/api/health")
    def health():
        try:
            db.session.execute(text("SELECT 1"))
            return jsonify(status="ok", database="connected"), 200
        except Exception:
            db.session.rollback()
            app.logger.exception("Database health check failed")
            return jsonify(status="unavailable", database="disconnected"), 503

    # -----------------------------------------------------------------------
    # Auth
    # -----------------------------------------------------------------------
    @app.post("/api/auth/login")
    def login():
        payload = request.get_json(silent=True) or {}
        username = str(payload.get("username", "")).strip()
        password = str(payload.get("password", ""))
        if not username or not password:
            return jsonify(error="Informe usuário e senha."), 400
        user = User.query.filter_by(username=username.lower(), active=True).first()
        if user and user.role not in ("admin", "operador"):
            user = None
        if not user or not check_password_hash(user.password_hash, password):
            return jsonify(error="Usuário ou senha inválidos."), 401
        token = create_access_token(identity=user.id, additional_claims={"store_id": user.store_id, "role": user.role})
        return jsonify(
            access_token=token,
            user={"id": user.id, "username": user.username, "nome": user.name, "email": user.email,
                  "role": user.role, "store_id": user.store_id},
            expires_in=28800,
        )

    def authenticated_user():
        """Load the principal from the database; JWT claims alone are not authoritative."""
        user = db.session.get(User, get_jwt_identity())
        if not user or not user.active or user.role not in ("admin", "operador"):
            return None
        return user

    @app.get("/api/auth/me")
    @jwt_required()
    def me():
        user = authenticated_user()
        if not user:
            return jsonify(error="Sessão inválida."), 401
        return jsonify(user={"id": user.id, "username": user.username, "nome": user.name, "email": user.email,
                             "role": user.role, "store_id": user.store_id})

    def current_store_id():
        user = authenticated_user()
        return user.store_id if user else None

    # -----------------------------------------------------------------------
    # Mercado Livre (compatibilidade) — degrada graciosamente sem token
    # -----------------------------------------------------------------------
    @app.get("/api/price-search")
    @jwt_required()
    def price_search():
        """Busca no Mercado Livre. Erros upstream viram 200 + warning (nunca 502)."""
        user = authenticated_user()
        if not user:
            return jsonify(error="Sessão inválida."), 401
        if user.role != "admin":
            return jsonify(error="Acesso restrito a administradores."), 403
        query = str(request.args.get("q", "")).strip()
        if len(query) < 2:
            return jsonify(error="Informe ao menos 2 caracteres para pesquisar."), 400
        if len(query) > 100:
            return jsonify(error="A pesquisa deve ter no máximo 100 caracteres."), 400

        manual_links = {
            "mercadolivre": f"https://lista.mercadolivre.com.br/{quote_plus(query)}",
            "google_shopping": f"https://www.google.com/search?tbm=shop&q={quote_plus(query)}",
        }

        cache_key = query.lower()
        cached = _PRICE_SEARCH_CACHE.get(cache_key)
        if cached and time.monotonic() - cached[0] < _PRICE_SEARCH_CACHE_TTL:
            return jsonify(query=query, provider="Mercado Livre",
                           results=cached[1], manual_links=manual_links, cached=True), 200

        url = "https://api.mercadolibre.com/sites/MLB/search?" + urlencode({"q": query, "limit": 10})
        headers = {
            "Accept": "application/json",
            "Accept-Language": "pt-BR,pt;q=0.9",
            "User-Agent": _BROWSER_USER_AGENT,
        }
        access_token = os.getenv("MERCADOLIBRE_ACCESS_TOKEN", "").strip()
        if access_token:
            headers["Authorization"] = "Bearer " + access_token

        try:
            upstream_request = UrlRequest(url, headers=headers, method="GET")
            with urlopen(upstream_request, timeout=10) as upstream:
                payload = json.loads(upstream.read().decode("utf-8"))
        except HTTPError as error:
            try:
                upstream_error = json.loads(error.read().decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                upstream_error = {}
            if not isinstance(upstream_error, dict):
                upstream_error = {}
            provider_code = str(upstream_error.get("code") or "UPSTREAM_HTTP_ERROR")[:120]
            blocked_by = str(upstream_error.get("blocked_by") or "")[:80] or None
            request_id = (
                error.headers.get("x-request-id")
                or error.headers.get("x-correlation-id")
                if error.headers else None
            )
            if error.code == 403:
                message = ("O Mercado Livre bloqueou a pesquisa por política de autorização. "
                           "Use os links manuais para consultar.")
            elif error.code == 401:
                message = "A credencial do Mercado Livre foi recusada."
            elif error.code == 429:
                message = "O Mercado Livre limitou as consultas. Tente em instantes."
            else:
                message = "O Mercado Livre recusou a pesquisa."
            app.logger.warning(
                "Mercado Livre price search failed: status=%s code=%s blocked_by=%s request_id=%s",
                error.code, provider_code, blocked_by, request_id,
            )
            return jsonify(
                query=query, provider="Mercado Livre", results=[], cached=False,
                warning=message, code=provider_code, provider_status=error.code,
                blocked_by=blocked_by, request_id=request_id,
                manual_links=manual_links,
            ), 200
        except (TimeoutError, URLError):
            app.logger.warning("Mercado Livre price search unreachable: q=%r", query)
            return jsonify(
                query=query, provider="Mercado Livre", results=[], cached=False,
                warning="Mercado Livre indisponível agora.",
                code="UPSTREAM_UNREACHABLE", manual_links=manual_links,
            ), 200
        except (ValueError, UnicodeDecodeError):
            app.logger.exception("Invalid response from Mercado Livre price search")
            return jsonify(
                query=query, provider="Mercado Livre", results=[], cached=False,
                warning="Resposta inválida do Mercado Livre.",
                code="UPSTREAM_INVALID_RESPONSE", manual_links=manual_links,
            ), 200
        except Exception:
            app.logger.exception("Mercado Livre price search failed")
            return jsonify(
                query=query, provider="Mercado Livre", results=[], cached=False,
                warning="Falha ao consultar preços externos.",
                code="UPSTREAM_ERROR", manual_links=manual_links,
            ), 200

        results = []
        for item in payload.get("results", []):
            try:
                price_value = float(item.get("price") or 0)
            except (TypeError, ValueError):
                continue
            title = str(item.get("title") or "").strip()
            if not title or price_value <= 0:
                continue
            seller = item.get("seller") or {}
            seller_name = str(seller.get("nickname") or "").strip()
            if not seller_name and seller.get("id"):
                seller_name = "Vendedor " + str(seller["id"])
            results.append({
                "id": str(item.get("id") or ""),
                "title": title[:240],
                "price": price_value,
                "seller": {"nickname": seller_name or "Mercado Livre"},
                "permalink": str(item.get("permalink") or ""),
                "thumbnail": str(item.get("thumbnail") or ""),
                "currency_id": str(item.get("currency_id") or "BRL"),
            })

        if len(_PRICE_SEARCH_CACHE) >= _PRICE_SEARCH_CACHE_MAX:
            _PRICE_SEARCH_CACHE.clear()
        _PRICE_SEARCH_CACHE[cache_key] = (time.monotonic(), results)

        return jsonify(query=query, provider="Mercado Livre", results=results,
                       manual_links=manual_links, cached=False), 200

    # -----------------------------------------------------------------------
    # Diagnóstico Mercado Livre (mantido)
    # -----------------------------------------------------------------------
    def probe_mercadolivre(path, access_token):
        probe_headers = {
            "Accept": "application/json",
            "Accept-Language": "pt-BR,pt;q=0.9",
            "User-Agent": _BROWSER_USER_AGENT,
        }
        if access_token:
            probe_headers["Authorization"] = "Bearer " + access_token
        probe_url = "https://api.mercadolibre.com" + path
        probe_request = UrlRequest(probe_url, headers=probe_headers, method="GET")
        try:
            with urlopen(probe_request, timeout=8) as upstream:
                status = getattr(upstream, "status", 200)
                response_headers = upstream.headers
                raw_body = upstream.read()
        except HTTPError as error:
            status = error.code
            response_headers = error.headers
            raw_body = error.read()
        except (TimeoutError, URLError):
            return {"status": None, "ok": False, "code": "CONNECTION_ERROR",
                    "message": "Não foi possível conectar ao Mercado Livre."}
        except Exception:
            app.logger.exception("Mercado Livre diagnostic probe failed")
            return {"status": None, "ok": False, "code": "PROBE_ERROR",
                    "message": "Falha ao executar o diagnóstico."}

        try:
            body = json.loads(raw_body.decode("utf-8")) if raw_body else {}
        except (ValueError, UnicodeDecodeError):
            body = {}
        if not isinstance(body, dict):
            body = {}
        headers = response_headers or {}
        result = {"status": status, "ok": 200 <= status < 300}
        code = body.get("code")
        blocked_by = body.get("blocked_by")
        if code:
            result["code"] = str(code)[:120]
        if blocked_by:
            result["blocked_by"] = str(blocked_by)[:80]
        if body.get("message"):
            result["message"] = str(body["message"])[:300]
        request_id = headers.get("x-request-id") or headers.get("x-correlation-id")
        if request_id:
            result["request_id"] = str(request_id)[:160]
        return result

    @app.get("/api/admin/integrations/mercadolivre/diagnostics")
    @jwt_required()
    def mercadolivre_diagnostics():
        user = authenticated_user()
        if not user:
            return jsonify(error="Sessão inválida."), 401
        if user.role != "admin":
            return jsonify(error="Acesso restrito a administradores."), 403

        access_token = os.getenv("MERCADOLIBRE_ACCESS_TOKEN", "").strip()
        checks = {}
        if access_token:
            checks["authentication"] = probe_mercadolivre("/users/me", access_token)
        else:
            checks["authentication"] = {
                "status": "skipped", "ok": False, "code": "TOKEN_NOT_CONFIGURED",
                "message": "MERCADOLIBRE_ACCESS_TOKEN não está configurado.",
            }
        checks["search"] = probe_mercadolivre(
            "/sites/MLB/search?" + urlencode({"q": "arroz", "limit": 1}),
            access_token,
        )
        return jsonify(provider="Mercado Livre", token_configured=bool(access_token), checks=checks), 200

    # -----------------------------------------------------------------------
    # Price history (registro de cotações)
    # -----------------------------------------------------------------------
    def serialize_price_history(item):
        raw = item.raw_data if isinstance(item.raw_data, dict) else {}
        return {
            "id": item.id,
            "productName": item.product_name,
            "price": float(item.price),
            "store": item.source or "—",
            "date": item.observed_at.isoformat(),
            "productId": raw.get("productId"),
            "source": item.source,
            "observedCity": getattr(item, "observed_city", None),
            "sourceType": getattr(item, "source_type", None),
        }

    def parse_observed_at(value):
        if not value:
            return datetime.now(timezone.utc)
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed
        except (TypeError, ValueError):
            raise ValueError("Data da cotação inválida.")

    @app.route("/api/prices/history", methods=["GET", "POST", "DELETE"])
    @jwt_required()
    def price_history_collection():
        user = authenticated_user()
        if not user:
            return jsonify(error="Sessão inválida."), 401
        if user.role != "admin":
            return jsonify(error="Acesso restrito a administradores."), 403

        if request.method == "GET":
            try:
                limit = min(max(int(request.args.get("limit", 200)), 1), 200)
            except (TypeError, ValueError):
                return jsonify(error="Parâmetro limit inválido."), 400
            query = PriceHistory.query.filter_by(store_id=user.store_id)
            items = query.order_by(PriceHistory.observed_at.desc()).limit(limit).all()
            serialized = [serialize_price_history(item) for item in items]
            product_id = request.args.get("product_id")
            if product_id:
                serialized = [item for item in serialized if item.get("productId") == product_id]
            return jsonify(items=serialized), 200

        if request.method == "DELETE":
            try:
                PriceHistory.query.filter_by(store_id=user.store_id).delete(synchronize_session=False)
                db.session.commit()
                return jsonify(deleted=True), 200
            except Exception:
                db.session.rollback()
                app.logger.exception("Price history clear failed")
                return jsonify(error="Não foi possível limpar o histórico remoto."), 500

        body = request.get_json(silent=True) or {}
        items = body.get("items") if isinstance(body, dict) and "items" in body else [body]
        if not isinstance(items, list) or len(items) > 200:
            return jsonify(error="Envie até 200 registros em items."), 400

        created = 0
        try:
            for entry in items:
                if not isinstance(entry, dict):
                    return jsonify(error="Cada cotação deve ser um objeto."), 400
                name = str(entry.get("productName") or entry.get("title") or "").strip()
                if not name or len(name) > 200:
                    return jsonify(error="Nome do produto obrigatório (máximo 200 caracteres)."), 400
                try:
                    price = Decimal(str(entry.get("price"))).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                except (InvalidOperation, TypeError, ValueError):
                    return jsonify(error="Preço inválido."), 400
                if not price.is_finite() or price <= 0:
                    return jsonify(error="O preço deve ser maior que zero."), 400

                record_id = str(entry.get("id") or "").strip()
                if not record_id:
                    import uuid
                    record_id = str(uuid.uuid4())
                if len(record_id) > 100:
                    return jsonify(error="Identificador da cotação inválido."), 400
                if PriceHistory.query.filter_by(store_id=user.store_id, id=record_id).first():
                    continue

                raw = dict(entry)
                requested_product_id = str(entry.get("productId") or "").strip() or None
                linked_product = None
                if requested_product_id:
                    linked_product = Product.query.filter_by(
                        id=requested_product_id, store_id=user.store_id
                    ).first()

                source = str(entry.get("source") or entry.get("store") or "—").strip()[:160]
                try:
                    observed_at = parse_observed_at(entry.get("date") or entry.get("observed_at"))
                except ValueError as error:
                    return jsonify(error=str(error)), 400

                observed_city = str(entry.get("observedCity") or entry.get("observed_city") or "").strip() or None
                if observed_city and len(observed_city) > 80:
                    return jsonify(error="Cidade de observação muito longa (máximo 80)."), 400

                source_type = str(entry.get("sourceType") or entry.get("source_type") or "").strip() or None
                if source_type and source_type not in _SOURCE_TYPES:
                    return jsonify(error=f"sourceType inválido. Use: {sorted(_SOURCE_TYPES)}"), 400

                db.session.add(PriceHistory(
                    id=record_id,
                    store_id=user.store_id,
                    product_id=linked_product.id if linked_product else None,
                    product_name=name,
                    price=price,
                    source=source,
                    observed_at=observed_at,
                    observed_city=observed_city,
                    source_type=source_type,
                    raw_data=raw,
                ))
                created += 1

            db.session.commit()
        except Exception:
            db.session.rollback()
            app.logger.exception("Price history save failed")
            return jsonify(error="Não foi possível salvar o histórico de preços."), 500

        return jsonify(created=created, received=len(items)), 201

    @app.get("/api/prices/history/<string:history_id>")
    @jwt_required()
    def price_history_detail(history_id):
        user = authenticated_user()
        if not user:
            return jsonify(error="Sessão inválida."), 401
        if user.role != "admin":
            return jsonify(error="Acesso restrito a administradores."), 403
        item = PriceHistory.query.filter_by(id=history_id, store_id=user.store_id).first()
        if not item:
            return jsonify(error="Cotação não encontrada."), 404
        return jsonify(item=serialize_price_history(item)), 200

    @app.delete("/api/prices/history/<string:history_id>")
    @jwt_required()
    def delete_price_history_item(history_id):
        user = authenticated_user()
        if not user:
            return jsonify(error="Sessão inválida."), 401
        if user.role != "admin":
            return jsonify(error="Acesso restrito a administradores."), 403
        item = PriceHistory.query.filter_by(id=history_id, store_id=user.store_id).first()
        if not item:
            return jsonify(error="Cotação não encontrada."), 404
        db.session.delete(item)
        db.session.commit()
        return jsonify(deleted=True), 200

    # -----------------------------------------------------------------------
    # Média por produto (agregação simples)
    # -----------------------------------------------------------------------
    @app.get("/api/prices/average")
    @jwt_required()
    def price_average():
        """Preço médio, mínimo e máximo por produto, calculado do histórico local."""
        user = authenticated_user()
        if not user:
            return jsonify(error="Sessão inválida."), 401

        product_name = str(request.args.get("product", "")).strip()
        if len(product_name) < 2:
            return jsonify(error="Informe ao menos 2 caracteres do produto."), 400

        try:
            days = min(max(int(request.args.get("days", 30)), 1), 365)
        except (TypeError, ValueError):
            return jsonify(error="Parâmetro days inválido."), 400

        since = datetime.now(timezone.utc) - timedelta(days=days)
        pattern = f"%{product_name.lower()}%"

        rows = (
            db.session.query(
                PriceHistory.product_name,
                func.avg(PriceHistory.price).label("avg_price"),
                func.min(PriceHistory.price).label("min_price"),
                func.max(PriceHistory.price).label("max_price"),
                func.count(PriceHistory.id).label("samples"),
            )
            .filter(
                PriceHistory.store_id == user.store_id,
                PriceHistory.observed_at >= since,
                func.lower(PriceHistory.product_name).like(pattern),
            )
            .group_by(PriceHistory.product_name)
            .order_by(func.count(PriceHistory.id).desc())
            .limit(20)
            .all()
        )

        items = [
            {
                "productName": row.product_name,
                "avgPrice": round(float(row.avg_price), 2),
                "minPrice": round(float(row.min_price), 2),
                "maxPrice": round(float(row.max_price), 2),
                "samples": row.samples,
            }
            for row in rows
        ]

        return jsonify(
            product=product_name,
            period_days=days,
            items=items,
            has_data=bool(items),
            hint=None if items else (
                f"Nenhum preço registrado nos últimos {days} dias. "
                "Registre cotações em /api/prices/history."
            ),
        ), 200

    # -----------------------------------------------------------------------
    # Média por região (Franca, Ribeirão Preto, ...)
    # -----------------------------------------------------------------------
    @app.get("/api/prices/average-by-region")
    @jwt_required()
    def price_average_by_region():
        """Compara preço médio/mín/máx de um produto entre regiões.

        Query params:
            product      (obrigatório) — substring do nome do produto
            regions      (opcional)    — CSV: "Franca,Ribeirão Preto"
            days         (opcional)    — janela em dias, default 30
            source_type  (opcional)    — own_store|competitor|supplier|market_survey
        """
        user = authenticated_user()
        if not user:
            return jsonify(error="Sessão inválida."), 401

        product = str(request.args.get("product", "")).strip()
        if len(product) < 2:
            return jsonify(error="Informe ao menos 2 caracteres do produto."), 400

        try:
            days = min(max(int(request.args.get("days", 30)), 1), 365)
        except (TypeError, ValueError):
            return jsonify(error="days inválido."), 400

        regions_param = request.args.get("regions", "").strip()
        wanted_regions = [r.strip() for r in regions_param.split(",") if r.strip()] or None
        source_type = (request.args.get("source_type") or "").strip() or None
        if source_type and source_type not in _SOURCE_TYPES:
            return jsonify(error=f"source_type inválido. Use: {sorted(_SOURCE_TYPES)}"), 400

        since = datetime.now(timezone.utc) - timedelta(days=days)

        # Se observed_city for NULL, herda a cidade da loja.
        region_expr = func.coalesce(PriceHistory.observed_city, Store.city)

        q = (
            db.session.query(
                region_expr.label("region"),
                func.avg(PriceHistory.price).label("avg_price"),
                func.min(PriceHistory.price).label("min_price"),
                func.max(PriceHistory.price).label("max_price"),
                func.count(PriceHistory.id).label("samples"),
            )
            .join(Store, Store.id == PriceHistory.store_id)
            .filter(
                PriceHistory.store_id == user.store_id,
                PriceHistory.observed_at >= since,
                func.lower(PriceHistory.product_name).like(f"%{product.lower()}%"),
                region_expr.isnot(None),
            )
        )
        if wanted_regions:
            q = q.filter(region_expr.in_(wanted_regions))
        if source_type:
            q = q.filter(PriceHistory.source_type == source_type)

        rows = q.group_by(region_expr).order_by(region_expr).all()

        by_region = [
            {
                "region": row.region,
                "avgPrice": round(float(row.avg_price), 2),
                "minPrice": round(float(row.min_price), 2),
                "maxPrice": round(float(row.max_price), 2),
                "samples": row.samples,
            }
            for row in rows
        ]

        spread = None
        if len(by_region) >= 2:
            avgs = [r["avgPrice"] for r in by_region]
            spread = {
                "diff_abs": round(max(avgs) - min(avgs), 2),
                "diff_pct": round((max(avgs) - min(avgs)) / min(avgs) * 100, 1) if min(avgs) > 0 else None,
            }

        return jsonify(
            product=product,
            period_days=days,
            source_type=source_type,
            regions=by_region,
            spread=spread,
            has_data=bool(by_region),
            hint=None if by_region else (
                f"Sem cotações de '{product}' nas regiões solicitadas no período de {days} dias."
            ),
        ), 200

    # -----------------------------------------------------------------------
    # Enriquecimento externo (Google Shopping via SerpAPI — OPCIONAL)
    # -----------------------------------------------------------------------
    @app.get("/api/prices/external")
    @jwt_required()
    def price_external():
        """Consulta externa opcional. Sem chave, devolve apenas os links manuais."""
        user = authenticated_user()
        if not user:
            return jsonify(error="Sessão inválida."), 401

        query = str(request.args.get("q", "")).strip()
        if len(query) < 2:
            return jsonify(error="Informe ao menos 2 caracteres."), 400

        manual_links = {
            "mercadolivre": f"https://lista.mercadolivre.com.br/{quote_plus(query)}",
            "google_shopping": f"https://www.google.com/search?tbm=shop&q={quote_plus(query)}",
        }

        serpapi_key = os.getenv("SERPAPI_KEY", "").strip()
        if not serpapi_key:
            return jsonify(
                query=query, provider="google_shopping", results=[],
                manual_links=manual_links,
                warning="Consulta externa não configurada. Use os links manuais.",
                code="PROVIDER_NOT_CONFIGURED",
            ), 200

        cache_key = query.lower()
        cached = _GENERIC_PRICE_CACHE.get(cache_key)
        if cached and time.monotonic() - cached[0] < _GENERIC_PRICE_CACHE_TTL:
            return jsonify(query=query, provider="google_shopping",
                           results=cached[1], manual_links=manual_links, cached=True), 200

        try:
            serp_url = "https://serpapi.com/search.json?" + urlencode({
                "engine": "google_shopping", "q": query,
                "gl": "br", "hl": "pt-br", "num": 10,
                "api_key": serpapi_key,
            })
            with urlopen(UrlRequest(serp_url, headers={"User-Agent": _BROWSER_USER_AGENT}), timeout=12) as r:
                payload = json.loads(r.read().decode("utf-8"))
        except Exception:
            app.logger.exception("SerpAPI search failed")
            return jsonify(query=query, provider="google_shopping", results=[],
                           manual_links=manual_links,
                           warning="Consulta externa indisponível agora.",
                           code="UPSTREAM_ERROR"), 200

        results = [
            {
                "title": str(item.get("title") or "")[:240],
                "price": float(item.get("extracted_price") or 0),
                "source": str(item.get("source") or "Google Shopping"),
                "link": str(item.get("product_link") or ""),
                "thumbnail": str(item.get("thumbnail") or ""),
            }
            for item in payload.get("shopping_results", [])
            if item.get("extracted_price")
        ]

        if len(_GENERIC_PRICE_CACHE) >= _GENERIC_PRICE_CACHE_MAX:
            _GENERIC_PRICE_CACHE.clear()
        _GENERIC_PRICE_CACHE[cache_key] = (time.monotonic(), results)

        return jsonify(query=query, provider="google_shopping",
                       results=results, manual_links=manual_links, cached=False), 200

    # -----------------------------------------------------------------------
    # Sugestão de preço
    # -----------------------------------------------------------------------
    @app.post("/api/prices/suggestion")
    @jwt_required()
    def price_suggestion():
        user = authenticated_user()
        if not user:
            return jsonify(error="Sessão inválida."), 401
        if user.role != "admin":
            return jsonify(error="Acesso restrito a administradores."), 403
        body = request.get_json(silent=True) or {}
        try:
            cost = Decimal(str(body.get("cost", 0)))
            margin = Decimal(str(body.get("target_margin", 0.20)))
            current_price = Decimal(str(body.get("current_price", 0)))
            competitors = body.get("competitor_prices") or []
            if not isinstance(competitors, list) or len(competitors) > 100:
                raise ValueError
            prices = [Decimal(str(value)) for value in competitors]
            if any(not value.is_finite() or value <= 0 for value in prices):
                raise ValueError
            if not cost.is_finite() or cost < 0 or not margin.is_finite() or margin < 0 or margin >= 1:
                raise ValueError
            if not current_price.is_finite() or current_price < 0:
                raise ValueError
        except (InvalidOperation, TypeError, ValueError):
            return jsonify(error="Informe custo, margem e preços concorrentes válidos."), 400

        margin_floor = (cost / (Decimal("1") - margin)) if cost > 0 else Decimal("0")
        lowest = min(prices) if prices else Decimal("0")
        competitive_target = max(Decimal("0"), lowest - Decimal("0.05")) if lowest else Decimal("0")
        suggested = max(margin_floor, competitive_target) if (margin_floor or competitive_target) else current_price
        quantize = lambda value: value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        effective_margin = ((suggested - cost) / suggested) if suggested > 0 and cost > 0 else None
        return jsonify(
            suggested_price=float(quantize(suggested)),
            minimum_price=float(quantize(margin_floor)),
            market_lowest=float(quantize(lowest)),
            target_margin=float(margin),
            effective_margin=float(quantize(effective_margin)) if effective_margin is not None else None,
            comparable_count=len(prices),
        ), 200

    # -----------------------------------------------------------------------
    # State (key-value JSON com versionamento)
    # -----------------------------------------------------------------------
    @app.get("/api/state")
    @jwt_required()
    def get_state():
        store_id = current_store_id()
        if not store_id:
            return jsonify(error="Sessão inválida."), 401
        row = StoreState.query.filter_by(store_id=store_id).first()
        return jsonify(state=row.payload if row else None, version=row.version if row else 0,
                       updated_at=row.updated_at.isoformat() if row else None)

    @app.put("/api/state")
    @jwt_required()
    def put_state():
        body = request.get_json(silent=True) or {}
        payload = body.get("state")
        expected = body.get("version")
        if (not isinstance(payload, dict) or not isinstance(expected, int)
                or isinstance(expected, bool) or expected < 0):
            return jsonify(error="Envie state (objeto) e version (inteiro)."), 400
        store_id = current_store_id()
        if not store_id:
            return jsonify(error="Sessão inválida."), 401

        store = Store.query.filter_by(id=store_id).with_for_update().first()
        if not store:
            return jsonify(error="Loja não encontrada."), 401
        row = StoreState.query.filter_by(store_id=store_id).with_for_update().first()
        current_version = row.version if row else 0
        if expected != current_version:
            return jsonify(error="O estado remoto foi alterado em outra sessão.",
                           code="VERSION_CONFLICT", version=current_version,
                           state=row.payload if row else None), 409
        if row:
            row.payload = payload
            row.version += 1
        else:
            row = StoreState(store_id=store_id, payload=payload, version=1)
            db.session.add(row)
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
            current = StoreState.query.filter_by(store_id=store_id).first()
            if current and current.version != expected:
                return jsonify(error="O estado remoto foi alterado em outra sessão.",
                               code="VERSION_CONFLICT", version=current.version,
                               state=current.payload), 409
            app.logger.exception("State save failed")
            return jsonify(error="Não foi possível salvar no banco."), 500
        return jsonify(version=row.version, updated_at=row.updated_at.isoformat()), 200

    # -----------------------------------------------------------------------
    # Error handlers
    # -----------------------------------------------------------------------
    @app.errorhandler(413)
    def too_large(_error):
        return jsonify(error="O corpo da requisição excede 16 MB."), 413

    @app.errorhandler(500)
    def internal_error(_error):
        db.session.rollback()
        return jsonify(error="Erro interno do servidor."), 500

    # -----------------------------------------------------------------------
    # CLI
    # -----------------------------------------------------------------------
    @app.cli.command("create-admin")
    def create_admin():
        """Create the first store and administrator from interactive prompts."""
        import getpass
        from sqlalchemy import select
        if db.session.scalar(select(User.id).limit(1)):
            raise SystemExit("Já existe usuário cadastrado. Crie usuários adicionais pelo comando create-user.")
        store_name = input("Nome do mercado: ").strip()
        city = input("Cidade da loja (ex: Franca): ").strip() or None
        username = input("Usuário administrador: ").strip().lower()
        name = input("Nome do administrador: ").strip()
        email = input("E-mail (opcional): ").strip() or None
        password = getpass.getpass("Senha (mínimo 12 caracteres): ")
        if not store_name or not username or not name or len(password) < 12:
            raise SystemExit("Mercado, usuário e nome são obrigatórios; senha deve ter ao menos 12 caracteres.")
        store = Store(name=store_name, city=city)
        db.session.add(store)
        db.session.flush()
        db.session.add(User(store_id=store.id, username=username, name=name, email=email,
                            password_hash=generate_password_hash(password), role="admin"))
        db.session.commit()
        print("Administrador criado para o mercado:", store.name, "—", store.city or "(sem cidade)")

    @app.cli.command("create-user")
    def create_user():
        """Create an operator account for the existing store."""
        import getpass
        from sqlalchemy import select
        store = db.session.scalar(select(Store).order_by(Store.created_at).limit(1))
        if not store:
            raise SystemExit("Crie primeiro o administrador com flask create-admin.")
        username = input("Usuário novo: ").strip().lower()
        name = input("Nome: ").strip()
        email = input("E-mail (opcional): ").strip() or None
        role = input("Perfil [operador/admin] (operador): ").strip().lower() or "operador"
        password = getpass.getpass("Senha (mínimo 12 caracteres): ")
        if role not in ("admin", "operador") or len(password) < 12:
            raise SystemExit("Perfil inválido ou senha menor que 12 caracteres.")
        db.session.add(User(store_id=store.id, username=username, name=name, email=email,
                            password_hash=generate_password_hash(password), role=role))
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
            raise SystemExit("Usuário duplicado ou falha ao salvar.")
        print("Usuário criado:", username)

    return app