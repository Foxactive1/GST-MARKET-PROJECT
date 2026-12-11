"""Flask API for GST Market, backed by PostgreSQL/Neon."""
import json
import os
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request as UrlRequest, urlopen

from dotenv import load_dotenv
from flask import Flask, jsonify, request
from flask_cors import CORS
from flask_jwt_extended import JWTManager, create_access_token, get_jwt_identity, jwt_required
from flask_migrate import Migrate
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import text
from sqlalchemy.dialects.postgresql import JSONB
from werkzeug.security import check_password_hash, generate_password_hash

load_dotenv()
db = SQLAlchemy()
migrate = Migrate()
jwt = JWTManager()


# Mercado Livre bloqueia User-Agents "de biblioteca"; use um UA de navegador real.
_BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Safari/537.36"
)

# Cache em memória por processo (Gunicorn sync = 1 worker → cache efetivo).
# Se você escalar para múltiplos workers, troque por Redis/Flask-Caching.
_PRICE_SEARCH_CACHE: dict[str, tuple[float, list]] = {}
_PRICE_SEARCH_CACHE_TTL = 300.0   # 5 minutos
_PRICE_SEARCH_CACHE_MAX = 500     # evita crescimento ilimitado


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

    @app.get("/api/health")
    def health():
        try:
            db.session.execute(text("SELECT 1"))
            return jsonify(status="ok", database="connected"), 200
        except Exception:
            db.session.rollback()
            app.logger.exception("Database health check failed")
            return jsonify(status="unavailable", database="disconnected"), 503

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

    @app.get("/api/price-search")
    @jwt_required()
    def price_search():
        """Search Mercado Livre listings through the authenticated backend.

        Upstream failures (403/401/429/timeout/invalid body) are translated to a
        ``200`` response with ``results: []`` and a human-readable ``warning``
        so the frontend can degrade gracefully instead of treating the call as
        a network error.
        """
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

        # --- cache hit ---------------------------------------------------
        cache_key = query.lower()
        cached = _PRICE_SEARCH_CACHE.get(cache_key)
        if cached and time.monotonic() - cached[0] < _PRICE_SEARCH_CACHE_TTL:
            return jsonify(query=query, provider="Mercado Livre",
                           results=cached[1], cached=True), 200

        url = "https://api.mercadolibre.com/sites/MLB/search?" + urlencode({"q": query, "limit": 10})
        headers = {
            "Accept": "application/json",
            "Accept-Language": "pt-BR,pt;q=0.9",
            "User-Agent": _BROWSER_USER_AGENT,
        }
        access_token = os.getenv("MERCADOLIBRE_ACCESS_TOKEN", "").strip()
        if access_token:
            headers["Authorization"] = "Bearer " + access_token

        # Respostas de erro upstream viram 200 + warning para o frontend
        # renderizar "sem resultados / indisponível" em vez de estourar fetch.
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
                message = (
                    "O Mercado Livre bloqueou a pesquisa por uma política de autorização. "
                    "Verifique as permissões da aplicação e a conta vinculada."
                )
            elif error.code == 401:
                message = "A credencial do Mercado Livre foi recusada. Verifique o token configurado."
            elif error.code == 429:
                message = "O Mercado Livre limitou temporariamente as consultas. Tente novamente em instantes."
            else:
                message = "O Mercado Livre recusou a pesquisa. Tente novamente mais tarde."
            app.logger.warning(
                "Mercado Livre price search failed: status=%s code=%s blocked_by=%s request_id=%s",
                error.code, provider_code, blocked_by, request_id,
            )
            return jsonify(
                query=query,
                provider="Mercado Livre",
                results=[],
                cached=False,
                warning=message,
                code=provider_code,
                provider_status=error.code,
                blocked_by=blocked_by,
                request_id=request_id,
                retry_after=error.headers.get("Retry-After") if error.headers else None,
            ), 200
        except (TimeoutError, URLError):
            app.logger.warning("Mercado Livre price search unreachable: q=%r", query)
            return jsonify(
                query=query, provider="Mercado Livre", results=[], cached=False,
                warning="Não foi possível consultar o Mercado Livre agora. Tente novamente em instantes.",
                code="UPSTREAM_UNREACHABLE",
            ), 200
        except (ValueError, UnicodeDecodeError):
            app.logger.exception("Invalid response from Mercado Livre price search")
            return jsonify(
                query=query, provider="Mercado Livre", results=[], cached=False,
                warning="O Mercado Livre retornou uma resposta inválida.",
                code="UPSTREAM_INVALID_RESPONSE",
            ), 200
        except Exception:
            app.logger.exception("Mercado Livre price search failed")
            return jsonify(
                query=query, provider="Mercado Livre", results=[], cached=False,
                warning="Falha ao consultar preços externos.",
                code="UPSTREAM_ERROR",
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

        # Guarda no cache só quando a upstream respondeu (vazio ou não).
        # Erros não entram no cache para não "grudar" uma falha por 5 min.
        if len(_PRICE_SEARCH_CACHE) >= _PRICE_SEARCH_CACHE_MAX:
            _PRICE_SEARCH_CACHE.clear()
        _PRICE_SEARCH_CACHE[cache_key] = (time.monotonic(), results)

        return jsonify(query=query, provider="Mercado Livre",
                       results=results, cached=False), 200

    def probe_mercadolivre(path, access_token):
        """Probe an upstream endpoint and return only non-sensitive diagnostic metadata."""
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
        """Admin-only, read-only diagnostic; never returns credentials or user profile data."""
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
        return jsonify(
            provider="Mercado Livre",
            token_configured=bool(access_token),
            checks=checks,
        ), 200


    def serialize_price_history(item):
        raw = item.raw_data if isinstance(item.raw_data, dict) else {}
        return {
            "id": item.id,
            "productName": item.product_name,
            "price": float(item.price),
            "store": item.source or "Mercado Livre",
            "date": item.observed_at.isoformat(),
            "productId": raw.get("productId"),
            "source": item.source,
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

                source = str(entry.get("source") or entry.get("store") or "Mercado Livre").strip()[:160]
                try:
                    observed_at = parse_observed_at(entry.get("date") or entry.get("observed_at"))
                except ValueError as error:
                    return jsonify(error=str(error)), 400

                db.session.add(PriceHistory(
                    id=record_id,
                    store_id=user.store_id,
                    product_id=linked_product.id if linked_product else None,
                    product_name=name,
                    price=price,
                    source=source,
                    observed_at=observed_at,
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

        # Lock the parent row too: unlike a missing StoreState row, the Store
        # already exists, so PostgreSQL can serialize concurrent first writes.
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

    @app.errorhandler(413)
    def too_large(_error):
        return jsonify(error="O corpo da requisição excede 16 MB."), 413

    @app.errorhandler(500)
    def internal_error(_error):
        db.session.rollback()
        return jsonify(error="Erro interno do servidor."), 500

    @app.cli.command("create-admin")
    def create_admin():
        """Create the first store and administrator from interactive prompts."""
        import getpass
        from sqlalchemy import select
        if db.session.scalar(select(User.id).limit(1)):
            raise SystemExit("Já existe usuário cadastrado. Crie usuários adicionais pelo comando create-user.")
        store_name = input("Nome do mercado: ").strip()
        username = input("Usuário administrador: ").strip().lower()
        name = input("Nome do administrador: ").strip()
        email = input("E-mail (opcional): ").strip() or None
        password = getpass.getpass("Senha (mínimo 12 caracteres): ")
        if not store_name or not username or not name or len(password) < 12:
            raise SystemExit("Mercado, usuário e nome são obrigatórios; senha deve ter ao menos 12 caracteres.")
        store = Store(name=store_name)
        db.session.add(store)
        db.session.flush()
        db.session.add(User(store_id=store.id, username=username, name=name, email=email,
                            password_hash=generate_password_hash(password), role="admin"))
        db.session.commit()
        print("Administrador criado para o mercado:", store.name)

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