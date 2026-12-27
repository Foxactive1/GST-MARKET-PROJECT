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

from dotenv import load_dotenv
from flask import Flask, jsonify, request
from flask_cors import CORS
from flask_jwt_extended import (JWTManager, create_access_token,
                                get_jwt_identity, jwt_required,
                                verify_jwt_in_request)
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


def _env_int(name, default):
    try:
        return int(os.getenv(name, "") or default)
    except (TypeError, ValueError):
        return default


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
        # Rate limit de login (MVP usuários): falhas por usuário+loja
        # e por IP, janela e bloqueio em segundos. Relógio injetável
        # via LOGIN_RATE_LIMIT_CLOCK (testes); None = time.monotonic.
        LOGIN_RATE_LIMIT_MAX_ATTEMPTS=_env_int(
            "LOGIN_RATE_LIMIT_MAX_ATTEMPTS", 5),
        LOGIN_RATE_LIMIT_IP_MAX_ATTEMPTS=_env_int(
            "LOGIN_RATE_LIMIT_IP_MAX_ATTEMPTS", 20),
        LOGIN_RATE_LIMIT_WINDOW_SECONDS=_env_int(
            "LOGIN_RATE_LIMIT_WINDOW_SECONDS", 900),
        LOGIN_RATE_LIMIT_BLOCK_SECONDS=_env_int(
            "LOGIN_RATE_LIMIT_BLOCK_SECONDS", 900),
        LOGIN_RATE_LIMIT_CLOCK=None,
        # Atrás de proxy confiável (Render), o IP real vem em
        # X-Forwarded-For; só confie com TRUST_PROXY_HEADERS=1, senão
        # o header é forjável por quem acessa o backend direto.
        TRUST_PROXY_HEADERS=os.getenv(
            "TRUST_PROXY_HEADERS", "").strip() in {"1", "true", "yes"},
        # Módulo fiscal isolado: desligado por padrão e sem emissão ativa.
        FISCAL_MODULE_ENABLED=os.getenv(
            "FISCAL_MODULE_ENABLED", "false").strip().lower() in {"1", "true", "yes", "on"},
        FISCAL_EMISSION_ENABLED=os.getenv(
            "FISCAL_EMISSION_ENABLED", "false").strip().lower() in {"1", "true", "yes", "on"},
        FISCAL_ENVIRONMENT=os.getenv("FISCAL_ENVIRONMENT", "homologation").strip().lower(),
        FISCAL_PROVIDER=os.getenv("FISCAL_PROVIDER", "").strip().lower(),
    )
    if test_config:
        app.config.update(test_config)
    if not app.config.get("SECRET_KEY") or not app.config.get("JWT_SECRET_KEY"):
        raise RuntimeError("Configure SECRET_KEY e JWT_SECRET_KEY no ambiente de produção.")

    db.init_app(app)
    migrate.init_app(app, db)
    jwt.init_app(app)

    # Importar e registrar blueprints somente após inicializar db evita ciclo
    # backend -> resources -> backend.db durante o carregamento do pacote.
    from .resources import resources as resources_bp
    app.register_blueprint(resources_bp)
    # O módulo fiscal só registra rotas quando explicitamente habilitado.
    # Nenhuma migration, certificado ou integração externa é exigida desligado.
    if app.config.get("FISCAL_MODULE_ENABLED", False):
        from .fiscal import fiscal_bp
        app.register_blueprint(fiscal_bp)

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
    # Auth + usuários (MVP escopo (a), análise 2026-12-17)
    # -----------------------------------------------------------------------
    from .users import (LoginRateLimiter, clean_store_name,
                        normalize_store_name, normalize_username,
                        serialize_user, validate_password)
    login_limiter = LoginRateLimiter(
        max_attempts=app.config["LOGIN_RATE_LIMIT_MAX_ATTEMPTS"],
        window_seconds=app.config["LOGIN_RATE_LIMIT_WINDOW_SECONDS"],
        block_seconds=app.config["LOGIN_RATE_LIMIT_BLOCK_SECONDS"],
        clock=app.config.get("LOGIN_RATE_LIMIT_CLOCK"))
    app.extensions["login_rate_limiter"] = login_limiter
    # Hash descartável: login de usuário inexistente paga o mesmo
    # custo de verificação de um existente (timing não vaza existência).
    _dummy_password_hash = generate_password_hash(
        "usuario-inexistente-timing")

    def _client_ip():
        if app.config.get("TRUST_PROXY_HEADERS"):
            forwarded = request.headers.get("X-Forwarded-For", "")
            if forwarded.strip():
                return forwarded.split(",")[0].strip()
        return request.remote_addr or "sem-ip"

    def _rate_limited_response(retry_after):
        response = jsonify(
            error="Muitas tentativas de login. Aguarde alguns "
                  "minutos e tente novamente.",
            code="LOGIN_RATE_LIMITED", retry_after_seconds=retry_after)
        response.status_code = 429
        response.headers["Retry-After"] = str(retry_after)
        return response

    def _store_name(store_id):
        store = db.session.get(Store, store_id)
        return store.name if store else None

    # Enquanto must_change_password, a sessão só serve para trocar a
    # senha: todas as demais rotas /api (sync, CRUD, preços, backup,
    # gestão de usuários) respondem 403 MUST_CHANGE_PASSWORD. Vale
    # também para JWT emitido antes da redefinição pelo admin — o
    # estado vem do banco a cada requisição, como active/role já
    # vinham. Quem não está nesse estado não é afetado (sync normal).
    _MUST_CHANGE_ALLOWLIST = {"/api/health", "/api/auth/login",
                              "/api/auth/me",
                              "/api/auth/change-password"}

    @app.before_request
    def _enforce_must_change_password():
        if request.method == "OPTIONS" \
                or not request.path.startswith("/api/") \
                or request.path in _MUST_CHANGE_ALLOWLIST \
                or "Authorization" not in request.headers:
            return None
        try:
            verify_jwt_in_request(optional=True)
            identity = get_jwt_identity()
        except Exception:
            return None  # token inválido: a rota responde 401
        if not identity:
            return None
        user = db.session.get(User, identity)
        if user and user.active and user.must_change_password:
            return jsonify(
                error="Troque a senha temporária para continuar.",
                code="MUST_CHANGE_PASSWORD"), 403
        return None

    @app.post("/api/auth/login")
    def login():
        """Login resolvendo a loja.

        ``username`` é único por loja. Campo opcional ``store``
        (nome da loja, sem diferenciar caixa/acentos/espaços extras,
        ou store_id) desambigua quando o mesmo
        username existe em mais de uma loja; sem ele, a senha
        desambigua e só há 409 STORE_REQUIRED se a mesma senha
        conferir em mais de uma loja. Erro de credencial é sempre o
        mesmo 401 genérico — não vaza existência de usuário/loja.
        """
        payload = request.get_json(silent=True) or {}
        username = normalize_username(payload.get("username"))
        password = payload.get("password")
        password = password if isinstance(password, str) else ""
        store_hint = str(payload.get("store")
                         or payload.get("store_name")
                         or payload.get("store_id") or "").strip()
        if not username or not password:
            return jsonify(error="Informe usuário e senha."), 400

        user_key = (f"user:{normalize_store_name(store_hint)}"
                    f":{username}")
        ip_key = f"ip:{_client_ip()}"
        retry_after = max(
            login_limiter.retry_after(user_key),
            login_limiter.retry_after(
                ip_key,
                max_attempts=app.config[
                    "LOGIN_RATE_LIMIT_IP_MAX_ATTEMPTS"]))
        if retry_after:
            return _rate_limited_response(retry_after)

        query = User.query.filter_by(username=username, active=True)
        candidates = [u for u in query.all()
                      if u.role in ("admin", "operador")]
        if store_hint:
            # Comparação normalizada em Python (caixa/acentos/espaços):
            # o nome gravado preserva acentos, mas digitar sem acento
            # ou com espaço a mais não pode virar "usuário inválido".
            # store_id continua exato. Loja inexistente só zera os
            # candidatos e cai no mesmo 401 genérico.
            hint_key = normalize_store_name(store_hint)
            store_ids = {u.store_id for u in candidates}
            stores = {store.id: store for store in Store.query.filter(
                Store.id.in_(store_ids)).all()} if store_ids else {}
            candidates = [
                u for u in candidates
                if u.store_id == store_hint
                or normalize_store_name(
                    stores[u.store_id].name
                    if u.store_id in stores else "") == hint_key]
        if not candidates:
            check_password_hash(_dummy_password_hash, password)
            matches = []
        else:
            matches = [u for u in candidates
                       if check_password_hash(u.password_hash, password)]
        if not matches:
            login_limiter.record_failure(user_key)
            login_limiter.record_failure(
                ip_key,
                max_attempts=app.config[
                    "LOGIN_RATE_LIMIT_IP_MAX_ATTEMPTS"])
            return jsonify(error="Usuário ou senha inválidos."), 401
        if len(matches) > 1:
            # Senha correta em mais de uma loja: pede a loja sem
            # contar como falha nem emitir token ambíguo.
            return jsonify(
                error="Informe o nome da loja para concluir o login.",
                code="STORE_REQUIRED"), 409
        user = matches[0]
        login_limiter.record_success(user_key)
        user.last_login = datetime.now(timezone.utc)
        db.session.commit()
        token = create_access_token(
            identity=user.id,
            additional_claims={"store_id": user.store_id,
                               "role": user.role})
        return jsonify(
            access_token=token,
            user=serialize_user(user, _store_name(user.store_id)),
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
        return jsonify(user=serialize_user(
            user, _store_name(user.store_id)))

    @app.post("/api/auth/change-password")
    @jwt_required()
    def change_password():
        """Troca da própria senha (voluntária ou obrigatória).

        Exige a senha atual (a temporária, no fluxo obrigatório) e a
        política existente (mínimo 12), diferente da atual. Sucesso
        limpa ``must_change_password`` e libera as demais rotas.
        Usuário com senha travada por restauração de backup não tem
        senha atual válida: um admin redefine (ou a CLI
        ``reset-password``) e a troca acontece no login seguinte.
        """
        from .backup import RESTORED_PASSWORD_PLACEHOLDER
        user = authenticated_user()
        if not user:
            return jsonify(error="Sessão inválida."), 401
        payload = request.get_json(silent=True) or {}
        current = payload.get("current_password")
        new = payload.get("new_password")
        current = current if isinstance(current, str) else ""
        new = new if isinstance(new, str) else ""
        if user.password_hash == RESTORED_PASSWORD_PLACEHOLDER:
            return jsonify(
                error="Sua senha foi travada pela restauração de "
                      "backup. Peça a um administrador para redefinir "
                      "sua senha.",
                code="PASSWORD_LOCKED"), 403
        change_key = f"change-password:{user.id}"
        retry_after = login_limiter.retry_after(change_key)
        if retry_after:
            return _rate_limited_response(retry_after)
        if not current or not check_password_hash(
                user.password_hash, current):
            login_limiter.record_failure(change_key)
            return jsonify(error="Senha atual inválida."), 401
        error = validate_password(new)
        if error:
            return jsonify(error=error), 400
        if new == current:
            return jsonify(
                error="A nova senha deve ser diferente da atual."), 400
        login_limiter.record_success(change_key)
        user.password_hash = generate_password_hash(new)
        user.must_change_password = False
        db.session.commit()
        return jsonify(
            ok=True,
            user=serialize_user(user, _store_name(user.store_id)))

    def current_store_id():
        user = authenticated_user()
        return user.store_id if user else None

    # -----------------------------------------------------------------------
    # Offline-first relational snapshot sync
    # -----------------------------------------------------------------------
    @app.put("/api/sync/snapshot")
    @jwt_required()
    def sync_relational_snapshot():
        """Importa o snapshot local nas tabelas relacionais sem apagar o backup JSON.

        O snapshot é aplicado em uma única transação. O id do frontend é
        o ``external_id``, único por loja (Etapa 3): reenvios são
        idempotentes e o mesmo id local em outra loja não colide.
        O corpo pode trazer ``deletions`` (campo opcional, clientes
        antigos não enviam): lista de ``{entity, id, deleted_at}`` com
        as exclusões feitas offline. Cada deleção vira tombstone +
        soft-delete na mesma transação; registro com tombstone é
        ignorado na extração, mesmo vindo de snapshot antigo.
        """
        from datetime import date
        from .models import (
            CashierSession, Category, Client, FidelityConfig,
            FidelityTransaction, Inventory, PriceHistory, Product,
            PurchaseOrder, PurchaseOrderItem, Sale, SaleItem, Supplier,
        )
        from .tombstones import (
            ADMIN_ONLY_DELETE_ENTITIES, apply_tombstone, find_by_external,
            new_internal_id, normalize_entity,
            strip_tombstoned_from_payload, tombstone_keys,
        )

        # Contexto do registro em processamento: permite que todo erro de
        # validação identifique seção/registro/campo na resposta, em vez do
        # 500 genérico de antes (análise 2026-12-16, §5 item 5 / §7 item 4).
        ctx = {"section": None, "record_id": None}

        class SyncError(Exception):
            """Erro identificável do snapshot (400/403/409).

            Mantém o padrão existente ``{error, code}`` e acrescenta
            ``section``/``record_id``/``field`` quando aplicável. Qualquer
            SyncError aborta a transação inteira (rollback total).
            """
            def __init__(self, message, status=400,
                         code="SYNC_VALIDATION_ERROR", section=None,
                         record_id=None, field=None):
                self.message = message
                self.status = status
                self.code = code
                self.section = section if section is not None else ctx.get("section")
                self.record_id = (record_id if record_id is not None
                                  else ctx.get("record_id"))
                self.field = field

        def _field_name(field):
            return field.split(".", 1)[1] if field and "." in field else field

        def _invalid(field, message):
            raise SyncError(message, field=_field_name(field))

        def as_decimal(value, field, scale="0.01", default=None,
                       min_value=None):
            if value is None or value == "":
                return default
            if isinstance(value, bool):
                _invalid(field, f"Valor inválido no campo {field}.")
            try:
                result = Decimal(str(value)).quantize(
                    Decimal(scale), rounding=ROUND_HALF_UP)
            except (InvalidOperation, TypeError, ValueError):
                _invalid(field, f"Valor inválido no campo {field}.")
            if not result.is_finite():
                _invalid(field, f"Valor não finito no campo {field}.")
            # Overflow vs. coluna Numeric: 0.01/0.001 -> Numeric(14,x);
            # 0.0001 (taxa de fidelidade) -> Numeric(12,4). No SQLite dos
            # testes isso passaria; no Postgres viraria 500 sem detalhe.
            decimals = -Decimal(scale).as_tuple().exponent
            precision = 12 if decimals == 4 else 14
            if abs(result) >= Decimal(10) ** (precision - decimals):
                _invalid(field,
                         f"Valor fora do limite suportado no campo {field} "
                         f"(máximo Numeric({precision},{decimals})).")
            if min_value is not None and result < Decimal(str(min_value)):
                _invalid(field,
                         f"Valor negativo não permitido no campo {field}.")
            return result

        def as_int(value, field, default=None, min_value=None):
            """int() protegido: 'abc'/bool/fração viram 400 identificável."""
            if value is None or value == "":
                return default
            if isinstance(value, bool):
                _invalid(field, f"Valor inteiro inválido no campo {field}.")
            try:
                parsed = Decimal(str(value).strip())
            except (InvalidOperation, TypeError, ValueError, AttributeError):
                _invalid(field, f"Valor inteiro inválido no campo {field}.")
            if not parsed.is_finite() or parsed != parsed.to_integral_value():
                _invalid(field, f"Valor inteiro inválido no campo {field}.")
            result = int(parsed)
            # Colunas Integer do Postgres são int32; SQLite aceitaria mais.
            if not -2 ** 31 <= result <= 2 ** 31 - 1:
                _invalid(field,
                         f"Valor fora do limite suportado no campo {field}.")
            if min_value is not None and result < min_value:
                _invalid(field,
                         f"Valor negativo não permitido no campo {field}.")
            return result

        def _bool(value, field, default=False):
            """Booleano tolerante a texto: bool('false') é True em Python.

            Aceita bool, 0/1 e 'true'/'false'/'sim'/'não' etc. Qualquer
            outra coisa é 400 identificável, não coerção silenciosa.
            """
            if value is None or value == "":
                return default
            if isinstance(value, bool):
                return value
            if isinstance(value, (int, float)) and value in (0, 1):
                return bool(value)
            if isinstance(value, str):
                normalized = value.strip().lower()
                if normalized in ("true", "1", "sim", "yes", "on"):
                    return True
                if normalized in ("false", "0", "não", "nao", "no", "off"):
                    return False
                if normalized == "":
                    return default
            _invalid(field, f"Valor booleano inválido no campo {field}.")

        def as_str(value, field, max_length):
            """String de coluna curta validada (não truncada em silêncio).

            Usado nos campos-chave (CPF/CNPJ/código/número/e-mail/telefone);
            truncamento cosmético de nomes/status foi mantido como estava.
            """
            if value is None:
                return None
            if isinstance(value, (bool, dict, list)):
                _invalid(field, f"Valor inválido no campo {field}.")
            text = str(value).strip()
            if not text:
                return None
            if len(text) > max_length:
                _invalid(field,
                         f"Valor excede {max_length} caracteres "
                         f"no campo {field}.")
            return text

        def check_id(record_id, max_length=36):
            """PK String(36) (100 nas tabelas de movimento): id maior é 400
            identificável aqui, em vez de erro de coluna só no Postgres."""
            if len(record_id) > max_length:
                raise SyncError(
                    f"Identificador excede {max_length} caracteres "
                    f"({len(record_id)} recebidos).",
                    field="id")

        def check_unique(model, column, value, field, label):
            """Pré-checagem de unicidade (store_id, valor) -> 409 com
            seção/registro/campo, em vez de IntegrityError virar 500.
            O autoflush da consulta enxerga duplicados do mesmo payload.
            """
            if not value:
                return
            duplicate = model.query.filter(
                model.store_id == store_id,
                column == value,
                model.deleted_at.is_(None),
                # Exclui o próprio registro, inclusive linha legada
                # ainda sem external_id (id local na PK).
                db.not_(db.or_(
                    model.external_id == ctx.get("record_id"),
                    db.and_(model.external_id.is_(None),
                            model.id == ctx.get("record_id")),
                )),
            ).first()
            if duplicate:
                raise SyncError(
                    f"{label} duplicado ({value}) nos registros "
                    f"{duplicate.external_id or duplicate.id} e "
                    f"{ctx.get('record_id')}. "
                    "Corrija a duplicidade antes de sincronizar.",
                    409, "DUPLICATE_UNIQUE_VALUE",
                    field=_field_name(field))

        # Sinal: validamos negativo só onde é claramente inválido (preço,
        # custo, pontos do cliente/config, contadores, quantidades de
        # pedido de compra, estoque mínimo/máximo). Não validamos onde o
        # sinal é ambíguo/legítimo: products.qtd/sold (estoque negativo
        # operacional), totais e itens de venda (devolução/estorno),
        # pontos de transação de fidelidade (resgate/expiração) e saldos
        # de caixa. Overflow e tipo são validados em todos os casos.

        def as_datetime(value, field):
            if not value:
                return datetime.now(timezone.utc)
            try:
                parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
                return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed
            except (TypeError, ValueError):
                _invalid(field, f"Data inválida no campo {field}.")

        def as_date(value, field):
            if not value:
                return None
            try:
                return date.fromisoformat(str(value)[:10])
            except (TypeError, ValueError):
                _invalid(field, f"Data inválida no campo {field}.")

        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return jsonify(error="O corpo da requisição precisa ser um objeto JSON."), 400
        payload = body.get("state")
        expected = body.get("version")
        if not isinstance(payload, dict):
            return jsonify(error="Envie state como objeto JSON."), 400
        if not isinstance(expected, int) or isinstance(expected, bool) or expected < 0:
            return jsonify(error="Envie version como inteiro não negativo."), 400

        user = authenticated_user()
        if not user:
            return jsonify(error="Sessão inválida."), 401
        store_id = user.store_id

        try:
            store = Store.query.filter_by(id=store_id).with_for_update().first()
            if not store:
                raise SyncError("Loja não encontrada.", 401, "STORE_NOT_FOUND")
            state_row = StoreState.query.filter_by(store_id=store_id).with_for_update().first()
            current_version = state_row.version if state_row else 0
            if expected != current_version:
                remote_state = state_row.payload if state_row else None
                db.session.rollback()
                return jsonify(
                    error="O estado remoto foi alterado em outra sessão.",
                    code="VERSION_CONFLICT", version=current_version,
                    state=remote_state,
                ), 409

            suppliers = payload.get("suppliers") or []
            clients = payload.get("clients") or []
            products = payload.get("products") or []
            sales = payload.get("sales") or []
            for name, rows in (("suppliers", suppliers), ("clients", clients),
                               ("products", products), ("sales", sales)):
                if not isinstance(rows, list):
                    raise SyncError(f"A seção {name} precisa ser uma lista.",
                                    section=name, field=name)
                if len(rows) > 10000:
                    raise SyncError(
                        f"A seção {name} excede o limite de 10.000 registros.",
                        section=name, field=name)

            # Deleções offline (Etapa 3). Campo opcional: cliente antigo
            # sem ``deletions`` continua funcionando; servidor antigo
            # ignoraria o campo, por isso o deploy é backend primeiro e
            # o frontend só limpa a fila com o ack ``deletions_applied``.
            deletions_raw = body.get("deletions")
            if deletions_raw is None:
                deletions_raw = []
            if not isinstance(deletions_raw, list) \
                    or len(deletions_raw) > 10000:
                raise SyncError(
                    "O campo deletions precisa ser uma lista de até "
                    "10.000 registros.",
                    section="deletions", field="deletions")
            deletions_to_apply = []
            deletions_rejected = []
            seen_deletions = set()
            for entry in deletions_raw:
                ctx.update(section="deletions", record_id=None)
                if not isinstance(entry, dict):
                    raise SyncError("Deleção inválida no snapshot.",
                                    field="deletions")
                entity = normalize_entity(entry.get("entity"))
                external_id = str(entry.get("id") or "").strip()
                ctx["record_id"] = external_id or None
                if entity is None:
                    raise SyncError(
                        f"Entidade de deleção desconhecida: "
                        f"{entry.get('entity')!r}.",
                        field="entity")
                if not external_id:
                    raise SyncError("Deleção sem identificador.",
                                    field="id")
                check_id(external_id, 100)
                client_deleted_at = None
                if entry.get("deleted_at"):
                    client_deleted_at = as_datetime(
                        entry.get("deleted_at"), "deletions.deleted_at")
                if (entity, external_id) in seen_deletions:
                    continue
                seen_deletions.add((entity, external_id))
                if user.role != "admin" \
                        and entity in ADMIN_ONLY_DELETE_ENTITIES:
                    # Cadastro protegido: a deleção é recusada e
                    # reportada, sem bloquear o restante do sync. A
                    # fila do dispositivo a mantém até um admin
                    # sincronizar do mesmo aparelho.
                    deletions_rejected.append({
                        "entity": entity, "id": external_id,
                        "code": "DELETION_FORBIDDEN",
                        "error": "Operadores não podem excluir "
                                 "cadastros protegidos pelo snapshot.",
                    })
                    continue
                deletions_to_apply.append(
                    (entity, external_id, client_deleted_at))

            # Tombstone sempre vence para o mesmo external_id: os já
            # gravados + os que este sync vai aplicar. Registro
            # tombstonado no snapshot é ignorado (não ressuscita, não
            # atualiza), venha de base antiga ou da resolução de
            # conflito "manter local" com cópia velha.
            tombstoned = tombstone_keys(store_id) | {
                (entity, external_id)
                for entity, external_id, _ in deletions_to_apply
            }
            tombstoned_skipped = 0

            def find_row(model, external_id):
                return find_by_external(model, store_id, external_id)

            def create_row(model, external_id, **kwargs):
                row = model(
                    id=new_internal_id(model, external_id),
                    external_id=external_id, store_id=store_id, **kwargs)
                db.session.add(row)
                return row

            # 1. Fornecedores: primeiro, pois produtos podem referenciá-los.
            for item in suppliers:
                ctx.update(section="suppliers", record_id=None)
                if not isinstance(item, dict):
                    raise SyncError("Fornecedor inválido no snapshot.")
                record_id = str(item.get("id") or "").strip()
                ctx["record_id"] = record_id or None
                if record_id and ("supplier", record_id) in tombstoned:
                    tombstoned_skipped += 1
                    continue
                nome = str(item.get("nome") or "").strip()
                if not record_id or not nome:
                    raise SyncError("Fornecedor precisa de id e nome.",
                                    field="id" if not record_id else "nome")
                check_id(record_id)
                cnpj = as_str(item.get("cnpj"), "suppliers.cnpj", 24)
                phone = as_str(item.get("phone") or item.get("fone"),
                               "suppliers.phone", 40)
                email = as_str(item.get("email"), "suppliers.email", 254)
                check_unique(Supplier, Supplier.cnpj, cnpj,
                             "suppliers.cnpj", "CNPJ")
                active = _bool(item.get("active", True),
                               "suppliers.active", True)
                row = find_row(Supplier, record_id)
                supplier_values = {
                    "nome": nome[:160],
                    "cnpj": cnpj,
                    "phone": phone,
                    "email": email,
                    "address": str(item.get("address") or item.get("endereco") or "").strip() or None,
                    "active": active,
                }
                if user.role != "admin":
                    if not row or any(getattr(row, field) != value for field, value in supplier_values.items()):
                        raise SyncError(
                            "Operadores não podem cadastrar ou alterar fornecedores pelo snapshot.",
                            403, "SUPPLIER_WRITE_FORBIDDEN"
                        )
                if not row:
                    row = create_row(Supplier, record_id, nome=nome)
                row.nome = nome[:160]
                row.cnpj = cnpj
                row.phone = phone
                row.email = email
                row.address = supplier_values["address"]
                row.active = active
                row.raw_data = item

            db.session.flush()

            # 2. Clientes.
            for item in clients:
                ctx.update(section="clients", record_id=None)
                if not isinstance(item, dict):
                    raise SyncError("Cliente inválido no snapshot.")
                record_id = str(item.get("id") or "").strip()
                ctx["record_id"] = record_id or None
                if record_id and ("client", record_id) in tombstoned:
                    tombstoned_skipped += 1
                    continue
                nome = str(item.get("nome") or item.get("name") or "").strip()
                if not record_id or not nome:
                    raise SyncError("Cliente precisa de id e nome.",
                                    field="id" if not record_id else "nome")
                check_id(record_id)
                cpf = as_str(item.get("cpf"), "clients.cpf", 20)
                phone = as_str(item.get("phone") or item.get("fone")
                               or item.get("telefone"), "clients.phone", 40)
                email = as_str(item.get("email"), "clients.email", 254)
                fidelity_code = as_str(
                    item.get("fid") or item.get("fidelity_code"),
                    "clients.fid", 32)
                # Unicidade antes de mutar: consultar depois de atribuir
                # dispararia autoflush e IntegrityError (500) em vez de 409.
                check_unique(Client, Client.cpf, cpf, "clients.cpf", "CPF")
                check_unique(Client, Client.fidelity_code, fidelity_code,
                             "clients.fid", "Código de fidelidade")
                points = as_int(item.get("points"), "clients.points",
                                default=0, min_value=0)
                total_purchases = as_decimal(
                    item.get("totalPurchases", item.get("total_purchases", 0)),
                    "clients.totalPurchases", default=Decimal("0.00"),
                    min_value=0)
                active = _bool(item.get("active", True),
                               "clients.active", True)
                row = find_row(Client, record_id)
                if not row:
                    row = create_row(Client, record_id, nome=nome)
                row.nome = nome[:160]
                row.cpf = cpf
                row.phone = phone
                row.email = email
                row.birth_date = as_date(item.get("birthDate") or item.get("birth_date"), "clients.birthDate")
                row.fidelity_code = fidelity_code
                row.points = points
                row.total_purchases = total_purchases
                row.active = active
                row.raw_data = item

            # Operadores podem reenviar a configuração existente, mas não criá-la
            # nem alterar parâmetros administrativos de fidelidade.
            fidelity = payload.get("fidelity")
            ctx.update(section="fidelity", record_id=None)
            if fidelity is not None and not isinstance(fidelity, dict):
                raise SyncError("A seção fidelity precisa ser um objeto.",
                                field="fidelity")
            if isinstance(fidelity, dict) and user.role != "admin":
                config = FidelityConfig.query.filter_by(store_id=store_id).first()
                fidelity_fields = {
                    "enabled": (("enabled",), lambda value: _bool(value, "fidelity.enabled", True)),
                    "points_rate": (("rate", "points_rate"), lambda value: as_decimal(value, "fidelity.rate", "0.0001", min_value=0)),
                    "signup_bonus": (("bonus", "signup_bonus"), lambda value: as_int(value, "fidelity.bonus", min_value=0)),
                    "discount_points": (("discountPoints", "discount_points"), lambda value: as_int(value, "fidelity.discountPoints", min_value=0)),
                    "discount_value": (("discountValue", "discount_value"), lambda value: as_decimal(value, "fidelity.discountValue", min_value=0)),
                    "expiry_days": (("expiryDays", "expiry_days"), lambda value: as_int(value, "fidelity.expiryDays", min_value=0)),
                    "birthday_bonus": (("birthdayBonus", "birthday_bonus"), lambda value: _bool(value, "fidelity.birthdayBonus")),
                    "first_purchase_bonus": (("firstPurchaseBonus", "first_purchase_bonus"), lambda value: _bool(value, "fidelity.firstPurchaseBonus")),
                }
                for field, (aliases, converter) in fidelity_fields.items():
                    supplied = next((key for key in aliases if key in fidelity), None)
                    if supplied is None:
                        continue
                    if config is None or converter(fidelity[supplied]) != getattr(config, field):
                        raise SyncError(
                            "Operadores não podem criar ou alterar a configuração de fidelidade.",
                            403, "FIDELITY_CONFIG_WRITE_FORBIDDEN"
                        )

            # Escrita da configuração de fidelidade reservada a administradores.
            if isinstance(fidelity, dict) and user.role == "admin":
                config = FidelityConfig.query.filter_by(store_id=store_id).first()
                if not config:
                    config = FidelityConfig(store_id=store_id)
                    db.session.add(config)
                config.enabled = _bool(fidelity.get("enabled", True),
                                       "fidelity.enabled", True)
                config.points_rate = as_decimal(fidelity.get("rate", fidelity.get("points_rate", 1)),
                                                "fidelity.rate", "0.0001", Decimal("1.0000"),
                                                min_value=0)
                # as_int com default só quando ausente/None: 0 explícito
                # não vira mais 100/365 (bug do ``or`` apontado na análise).
                config.signup_bonus = as_int(
                    fidelity.get("bonus", fidelity.get("signup_bonus", 0)),
                    "fidelity.bonus", default=0, min_value=0)
                config.discount_points = as_int(
                    fidelity.get("discountPoints", fidelity.get("discount_points", 100)),
                    "fidelity.discountPoints", default=100, min_value=0)
                config.discount_value = as_decimal(
                    fidelity.get("discountValue", fidelity.get("discount_value", 5)),
                    "fidelity.discountValue", default=Decimal("5.00"),
                    min_value=0)
                config.expiry_days = as_int(
                    fidelity.get("expiryDays", fidelity.get("expiry_days", 365)),
                    "fidelity.expiryDays", default=365, min_value=0)
                config.birthday_bonus = _bool(
                    fidelity.get("birthdayBonus", fidelity.get("birthday_bonus", False)),
                    "fidelity.birthdayBonus")
                config.first_purchase_bonus = _bool(
                    fidelity.get("firstPurchaseBonus", fidelity.get("first_purchase_bonus", False)),
                    "fidelity.firstPurchaseBonus")

            db.session.flush()

            # 3. Produtos e estoque. products.qtd e inventory.quantity são
            # mantidos sincronizados durante a transição de fonte de verdade.
            for item in products:
                ctx.update(section="products", record_id=None)
                if not isinstance(item, dict):
                    raise SyncError("Produto inválido no snapshot.")
                record_id = str(item.get("id") or "").strip()
                ctx["record_id"] = record_id or None
                if record_id and ("product", record_id) in tombstoned:
                    tombstoned_skipped += 1
                    continue
                nome = str(item.get("nome") or item.get("name") or "").strip()
                if not record_id or not nome:
                    raise SyncError("Produto precisa de id e nome.",
                                    field="id" if not record_id else "nome")
                check_id(record_id)
                code = as_str(item.get("code") or item.get("codigo"),
                              "products.code", 80)
                if code:
                    duplicate = Product.query.filter(
                        Product.store_id == store_id,
                        Product.code == code,
                        Product.deleted_at.is_(None),
                        db.not_(db.or_(
                            Product.external_id == record_id,
                            db.and_(Product.external_id.is_(None),
                                    Product.id == record_id),
                        )),
                    ).first()
                    if duplicate:
                        raise SyncError(
                            f"Código de barras duplicado ({code}) nos produtos "
                            f"{duplicate.external_id or duplicate.id} e {record_id}. Corrija a duplicidade antes de sincronizar.",
                            409, "DUPLICATE_PRODUCT_CODE", field="code"
                        )
                # supplierId do snapshot é external_id; a FK guarda o
                # id interno. Fornecedor tombstonado mas existente
                # mantém o vínculo (histórico); tombstonado e ausente
                # vira NULL em vez de derrubar o sync de um snapshot
                # antigo que ainda referencia o fornecedor excluído.
                supplier_external = str(item.get("supplierId") or item.get("supplier_id") or "").strip() or None
                supplier_id = None
                if supplier_external:
                    supplier_row = find_row(Supplier, supplier_external)
                    if supplier_row:
                        supplier_id = supplier_row.id
                    elif ("supplier", supplier_external) not in tombstoned:
                        raise SyncError(
                            f"Fornecedor do produto {record_id} não encontrado nesta loja.",
                            field="supplierId")
                category_id = str(item.get("category_id") or "").strip() or None
                if category_id and not Category.query.filter_by(
                        id=category_id, store_id=store_id).first():
                    category_id = None
                # Categoria em texto livre (formato atual da PWA) vira registro
                # relacional, reutilizado entre produtos da mesma loja.
                # Nome de categoria é chave única (store_id, name):
                # validar o comprimento em vez de truncar em silêncio.
                category_name = as_str(
                    item.get("categoria") or item.get("category"),
                    "products.categoria", 120)
                if not category_id and category_name:
                    category = Category.query.filter_by(
                        store_id=store_id, name=category_name).first()
                    if not category:
                        category = Category(store_id=store_id, name=category_name)
                        db.session.add(category)
                        db.session.flush()
                    category_id = category.id
                quantity = as_decimal(item.get("qtd", item.get("quantity", 0)), "products.qtd", "0.001", Decimal("0.000"))
                preco = as_decimal(item.get("preco", item.get("price", 0)),
                                   "products.preco", default=Decimal("0.00"),
                                   min_value=0)
                cost = as_decimal(item.get("cost"), "products.cost",
                                  min_value=0)
                min_stock = as_decimal(
                    item.get("min_stock", item.get("minStock", 0)),
                    "products.min_stock", "0.001", Decimal("0.000"),
                    min_value=0)
                max_stock = as_decimal(
                    item.get("max_stock", item.get("maxStock")),
                    "products.max_stock", "0.001", min_value=0)
                unit = as_str(item.get("unit"), "products.unit", 20) or "UN"
                active = _bool(item.get("active", True),
                               "products.active", True)
                row = find_row(Product, record_id)
                if user.role != "admin":
                    if not row:
                        raise SyncError(
                            "Operadores não podem cadastrar produtos pelo snapshot.",
                            403, "PRODUCT_WRITE_FORBIDDEN"
                        )
                    protected_changes = {
                        "code": code,
                        "nome": nome[:200],
                        "preco": preco,
                        "cost": cost,
                        "categoria": category_name,
                        # category_id derivado do texto não é alteração do
                        # operador; só compara quando veio explícito.
                        **({"category_id": category_id}
                           if item.get("category_id") else {}),
                        "unit": unit,
                        "supplier_id": supplier_id,
                        "active": active,
                        "min_stock": min_stock,
                        "max_stock": max_stock,
                        "expires_on": as_date(item.get("expires_on") or item.get("expiryDate"), "products.expires_on"),
                    }
                    if any(getattr(row, field) != value for field, value in protected_changes.items()):
                        raise SyncError(
                            "Operadores não podem alterar dados cadastrais, preços ou ativação de produtos.",
                            403, "PRODUCT_WRITE_FORBIDDEN"
                        )
                if not row:
                    row = create_row(Product, record_id, nome=nome)
                row.code = code
                row.nome = nome[:200]
                row.categoria = category_name
                row.category_id = category_id
                row.unit = unit
                row.preco = preco
                row.cost = cost
                row.qtd = quantity
                row.min_stock = min_stock
                row.max_stock = max_stock
                row.supplier_id = supplier_id
                row.expires_on = as_date(item.get("expires_on") or item.get("expiryDate"), "products.expires_on")
                row.sold = as_decimal(item.get("sold", 0), "products.sold", "0.001", Decimal("0.000"))
                row.active = active
                row.raw_data = item
                inventory = db.session.get(Inventory, (store_id, row.id))
                if not inventory:
                    inventory = Inventory(store_id=store_id, product_id=row.id)
                    db.session.add(inventory)
                inventory.quantity = quantity
                inventory.min_stock = row.min_stock

            db.session.flush()

            # 4. Sessão atual do caixa, quando disponível. Referências antigas
            # que não tenham sessão correspondente permanecem em raw_data.
            cashier_data = payload.get("pdvSession")
            cashier_id = None
            ctx.update(section="pdvSession", record_id=None)
            if cashier_data is not None and not isinstance(cashier_data, dict):
                raise SyncError("A seção pdvSession precisa ser um objeto.",
                                field="pdvSession")
            if isinstance(cashier_data, dict):
                cashier_id = str(cashier_data.get("id") or cashier_data.get("sessionId") or "").strip() or None
                ctx["record_id"] = cashier_id
                if cashier_id and ("cashier_session", cashier_id) in tombstoned:
                    tombstoned_skipped += 1
                    cashier_id = None
                if cashier_id:
                    check_id(cashier_id, 100)
                    cashier = find_row(CashierSession, cashier_id)
                    if not cashier:
                        cashier = create_row(CashierSession, cashier_id)
                    cashier.operator_name = str(cashier_data.get("operatorName") or cashier_data.get("operator") or "")[:160] or None
                    cashier.opening_balance = as_decimal(cashier_data.get("openingBalance", 0), "pdvSession.openingBalance", default=Decimal("0.00"))
                    cashier.total_sales = as_decimal(cashier_data.get("totalSales", 0), "pdvSession.totalSales", default=Decimal("0.00"))
                    cashier.sales_count = as_int(cashier_data.get("salesCount"),
                                                 "pdvSession.salesCount",
                                                 default=0, min_value=0)
                    cashier.status = str(cashier_data.get("status") or "aberto")[:20]
                    cashier.opened_at = as_datetime(cashier_data.get("openedAt"), "pdvSession.openedAt")
                    cashier.closing_balance = as_decimal(
                        cashier_data.get("closingBalance", cashier_data.get("closing_balance")),
                        "pdvSession.closingBalance"
                    )
                    cashier.closed_at = as_datetime(
                        cashier_data.get("closedAt") or cashier_data.get("closed_at"),
                        "pdvSession.closedAt"
                    ) if cashier_data.get("closedAt") or cashier_data.get("closed_at") else None
                    cashier.raw_data = cashier_data

            db.session.flush()

            # 5. Vendas e itens. Reenvios atualizam a venda e substituem seus
            # itens na mesma transação, evitando duplicação após retry offline.
            # SQLite não aplica autoincremento a BIGINT PRIMARY KEY; IDs
            # explícitos neste dialeto mantêm a suíte de testes equivalente.
            next_sqlite_item_id = (db.session.query(func.max(SaleItem.id)).scalar() or 0) + 1
            for item in sales:
                ctx.update(section="sales", record_id=None)
                if not isinstance(item, dict):
                    raise SyncError("Venda inválida no snapshot.")
                sale_id = str(item.get("id") or "").strip()
                ctx["record_id"] = sale_id or None
                if not sale_id:
                    raise SyncError("Venda sem identificador.", field="id")
                if ("sale", sale_id) in tombstoned:
                    tombstoned_skipped += 1
                    continue
                check_id(sale_id, 100)
                # Referências do snapshot são external_id; FKs guardam
                # o id interno. Cliente tombstonado mas existente
                # (anonimizado) mantém o vínculo histórico da venda.
                client_external = str(item.get("clientId") or item.get("client_id") or "").strip() or None
                client_row = find_row(Client, client_external) \
                    if client_external else None
                client_id = client_row.id if client_row else None
                requested_cashier = str(item.get("cashierSession") or item.get("cashier_session_id") or "").strip() or None
                cashier_row = find_row(CashierSession, requested_cashier) \
                    if requested_cashier else None
                if requested_cashier and not cashier_row:
                    # Não reatribui uma venda histórica à sessão atualmente aberta.
                    # Mantém a referência original em raw_data para reconciliação posterior.
                    requested_cashier = None
                else:
                    requested_cashier = cashier_row.id if cashier_row else None
                sale = find_row(Sale, sale_id)
                if not sale:
                    sale = create_row(Sale, sale_id)
                sale.client_id = client_id
                sale.cashier_session_id = requested_cashier
                sale.operator_name = str(item.get("operatorName") or item.get("operator") or "")[:160] or None
                sale.sold_at = as_datetime(item.get("date") or item.get("sold_at"), "sales.date")
                sale.subtotal = as_decimal(item.get("subtotal", item.get("total", 0)), "sales.subtotal", default=Decimal("0.00"))
                sale.discount = as_decimal(item.get("discount", 0), "sales.discount", default=Decimal("0.00"))
                sale.total = as_decimal(item.get("total", 0), "sales.total", default=Decimal("0.00"))
                sale.payment_method = str(item.get("payment") or item.get("payment_method") or "")[:40] or None
                sale.amount_paid = as_decimal(item.get("amountPaid", item.get("amount_paid")), "sales.amountPaid")
                sale.change_amount = as_decimal(item.get("change", item.get("change_amount")), "sales.change")
                sale.status = str(item.get("status") or "concluida")[:20]
                sale.notes = str(item.get("notes") or "") or None
                sale.raw_data = item
                db.session.flush()

                if "items" not in item or not isinstance(item.get("items"), list):
                    raise SyncError(
                        f"Itens da venda {sale_id} precisam ser uma lista explícita.",
                        field="items")
                sale_items = item["items"]
                # Só substitui os itens depois de validar o formato da seção.
                SaleItem.query.filter_by(store_id=store_id, sale_id=sale.id).delete(synchronize_session=False)
                for line in sale_items:
                    if not isinstance(line, dict):
                        raise SyncError(f"Item inválido na venda {sale_id}.",
                                        field="items")
                    product_external = str(line.get("productId") or line.get("product_id") or line.get("id") or "").strip() or None
                    product_row = find_row(Product, product_external) \
                        if product_external else None
                    product_id = product_row.id if product_row else None
                    qty = as_decimal(line.get("qty", line.get("quantity")), "sale_items.quantity", "0.001")
                    unit_price = as_decimal(line.get("preco", line.get("unit_price", line.get("price"))), "sale_items.unit_price", min_value=0)
                    if qty is None:
                        raise SyncError(f"Campo obrigatório ausente: sale_items.quantity na venda {sale_id}.", field="quantity")
                    if unit_price is None:
                        raise SyncError(f"Campo obrigatório ausente: sale_items.unit_price na venda {sale_id}.", field="unit_price")
                    discount_percent = as_decimal(line.get("discount", 0), "sale_items.discount", "0.01", Decimal("0.00"))
                    if discount_percent < 0 or discount_percent > 100:
                        raise SyncError(
                            f"Desconto percentual inválido no item da venda {sale_id}.",
                            field="discount")
                    gross_total = (qty * unit_price).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                    discount_amount = (gross_total * discount_percent / Decimal("100")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                    fallback_total = gross_total - discount_amount
                    line_total = as_decimal(line.get("subtotal", line.get("line_total", fallback_total)), "sale_items.line_total")
                    product = product_row
                    sale_item = SaleItem(
                        store_id=store_id, sale_id=sale.id, product_id=product_id,
                        product_name=str(line.get("nome") or line.get("name") or (product.nome if product else "Produto não identificado"))[:200],
                        product_code=str(line.get("code") or line.get("codigo") or (product.code if product else ""))[:80] or None,
                        quantity=qty, unit_price=unit_price,
                        discount=discount_amount,
                        line_total=line_total, raw_data=line,
                    )
                    if db.engine.dialect.name == "sqlite":
                        sale_item.id = next_sqlite_item_id
                        next_sqlite_item_id += 1
                    db.session.add(sale_item)

            # 6. Pedidos de compra (pedidos/purchaseOrders) e itens.
            purchase_orders = payload.get("pedidos") or payload.get("purchaseOrders") or []
            if not isinstance(purchase_orders, list) or len(purchase_orders) > 10000:
                raise SyncError(
                    "A seção pedidos precisa ser uma lista de até 10.000 registros.",
                    section="pedidos", field="pedidos")
            next_sqlite_po_item_id = (
                db.session.query(func.max(PurchaseOrderItem.id)).scalar() or 0) + 1
            for item in purchase_orders:
                ctx.update(section="pedidos", record_id=None)
                if not isinstance(item, dict):
                    raise SyncError("Pedido de compra inválido no snapshot.")
                order_id = str(item.get("id") or "").strip()
                ctx["record_id"] = order_id or None
                if order_id and ("purchase_order", order_id) in tombstoned:
                    tombstoned_skipped += 1
                    continue
                number = as_str(item.get("numero") or item.get("number"),
                                "pedidos.numero", 40)
                if not order_id or not number:
                    raise SyncError("Pedido de compra precisa de id e numero.",
                                    field="id" if not order_id else "numero")
                check_id(order_id, 100)
                check_unique(PurchaseOrder, PurchaseOrder.number, number,
                             "pedidos.numero", "Número de pedido")
                supplier_external = str(
                    item.get("fornecedorId") or item.get("supplierId")
                    or item.get("supplier_id") or "").strip() or None
                supplier_row = find_row(Supplier, supplier_external) \
                    if supplier_external else None
                supplier_id = supplier_row.id if supplier_row else None
                order = find_row(PurchaseOrder, order_id)
                if not order:
                    order = create_row(PurchaseOrder, order_id,
                                       number=number, status="rascunho")
                order.supplier_id = supplier_id
                order.number = number
                order.status = str(item.get("status") or "rascunho")[:24]
                order.created_at = as_datetime(
                    item.get("dataCriacao") or item.get("created_at"),
                    "pedidos.dataCriacao")
                order.sent_at = as_datetime(
                    item.get("dataEnvio") or item.get("sent_at"),
                    "pedidos.dataEnvio") if (
                        item.get("dataEnvio") or item.get("sent_at")) else None
                order.expected_at = as_datetime(
                    item.get("prazoEntrega") or item.get("expected_at"),
                    "pedidos.prazoEntrega") if (
                        item.get("prazoEntrega") or item.get("expected_at")) else None
                order.received_at = as_datetime(
                    item.get("dataRecebimento") or item.get("received_at"),
                    "pedidos.dataRecebimento") if (
                        item.get("dataRecebimento")
                        or item.get("received_at")) else None
                order.estimated_total = as_decimal(
                    item.get("totalEstimado", item.get("estimated_total", 0)),
                    "pedidos.totalEstimado", default=Decimal("0.00"),
                    min_value=0)
                order.received_total = as_decimal(
                    item.get("totalRecebido", item.get("received_total", 0)),
                    "pedidos.totalRecebido", default=Decimal("0.00"),
                    min_value=0)
                order.notes = str(
                    item.get("observacoes") or item.get("notes") or "") or None
                order.raw_data = item
                db.session.flush()

                order_items = item.get("itens", item.get("items"))
                if not isinstance(order_items, list):
                    raise SyncError(
                        f"Itens do pedido {order_id} precisam ser uma lista explícita.",
                        field="itens")
                PurchaseOrderItem.query.filter_by(
                    store_id=store_id, purchase_order_id=order.id
                ).delete(synchronize_session=False)
                for line in order_items:
                    if not isinstance(line, dict):
                        raise SyncError(f"Item inválido no pedido {order_id}.",
                                        field="itens")
                    product_external = str(
                        line.get("produtoId") or line.get("productId")
                        or line.get("product_id") or "").strip() or None
                    product = find_row(Product, product_external) \
                        if product_external else None
                    product_id = product.id if product else None
                    qty_ordered = as_decimal(
                        line.get("qtdSolicitada",
                                 line.get("quantity_ordered",
                                          line.get("qty"))),
                        "pedidos.itens.qtdSolicitada", "0.001", min_value=0)
                    unit_cost = as_decimal(
                        line.get("precoUnitario",
                                 line.get("unit_cost", line.get("price"))),
                        "pedidos.itens.precoUnitario", min_value=0)
                    if qty_ordered is None or unit_cost is None:
                        raise SyncError(
                            f"Campo obrigatório ausente em item do pedido {order_id}.",
                            field=("qtdSolicitada" if qty_ordered is None
                                   else "precoUnitario"))
                    po_item = PurchaseOrderItem(
                        store_id=store_id, purchase_order_id=order.id,
                        product_id=product_id,
                        product_name=str(
                            line.get("produtoNome") or line.get("nome")
                            or line.get("name")
                            or (product.nome if product
                                else "Produto não identificado"))[:200],
                        unit=str(line.get("unidade") or line.get("unit")
                                 or "UN")[:20],
                        quantity_ordered=qty_ordered,
                        quantity_received=as_decimal(
                            line.get("qtdRecebida",
                                     line.get("quantity_received", 0)),
                            "pedidos.itens.qtdRecebida", "0.001",
                            Decimal("0.000"), min_value=0),
                        unit_cost=unit_cost,
                        suggested_price=as_decimal(
                            line.get("precoSugerido",
                                     line.get("suggested_price")),
                            "pedidos.itens.precoSugerido", min_value=0),
                        raw_data=line,
                    )
                    if db.engine.dialect.name == "sqlite":
                        po_item.id = next_sqlite_po_item_id
                        next_sqlite_po_item_id += 1
                    db.session.add(po_item)

            # 7. Transações de fidelidade. Cliente inexistente nesta loja não
            # bloqueia o sync: o registro fica no backup JSONB e é contado
            # como ignorado para reconciliação.
            fidelity_transactions = payload.get("fidelityTransactions") or []
            if not isinstance(fidelity_transactions, list) \
                    or len(fidelity_transactions) > 10000:
                raise SyncError(
                    "A seção fidelityTransactions precisa ser uma lista "
                    "de até 10.000 registros.",
                    section="fidelityTransactions",
                    field="fidelityTransactions")
            fidelity_applied = 0
            fidelity_skipped = 0
            for item in fidelity_transactions:
                ctx.update(section="fidelityTransactions", record_id=None)
                if not isinstance(item, dict):
                    raise SyncError("Transação de fidelidade inválida no snapshot.")
                tx_id = str(item.get("id") or "").strip()
                ctx["record_id"] = tx_id or None
                client_id = str(
                    item.get("clientId") or item.get("clienteId")
                    or item.get("client_id") or "").strip() or None
                if not tx_id:
                    raise SyncError(
                        "Transação de fidelidade sem identificador.",
                        field="id")
                if ("fidelity_transaction", tx_id) in tombstoned:
                    tombstoned_skipped += 1
                    continue
                if client_id and ("client", client_id) in tombstoned:
                    # Cliente excluído/anonimizado não recebe transação
                    # nova de snapshot antigo.
                    tombstoned_skipped += 1
                    continue
                client_row = find_row(Client, client_id) if client_id else None
                if not client_row:
                    # Órfã continua pulada (Etapa 1), sem validar o resto:
                    # ela entra num reenvio futuro, quando o cliente existir.
                    fidelity_skipped += 1
                    continue
                client_id = client_row.id
                check_id(tx_id, 100)
                sale_external = str(item.get("saleId") or item.get("sale_id")
                                    or "").strip() or None
                sale_row = find_row(Sale, sale_external) \
                    if sale_external else None
                sale_id = sale_row.id if sale_row else None
                tx = find_row(FidelityTransaction, tx_id)
                if not tx:
                    tx = create_row(
                        FidelityTransaction, tx_id, client_id=client_id,
                        transaction_type="earn", points=0)
                tx.client_id = client_id
                tx.sale_id = sale_id
                tx.transaction_type = as_str(
                    item.get("type") or item.get("tipo")
                    or item.get("transaction_type"),
                    "fidelityTransactions.type", 24) or "earn"
                # Pontos negativos são legítimos aqui (resgate/expiração).
                tx.points = as_int(
                    item.get("points", item.get("pontos", 0)),
                    "fidelityTransactions.points", default=0)
                tx.description = str(
                    item.get("description") or item.get("descricao")
                    or "")[:240] or None
                tx.expires_at = as_datetime(
                    item.get("expiresAt") or item.get("expires_at"),
                    "fidelityTransactions.expiresAt") if (
                        item.get("expiresAt")
                        or item.get("expires_at")) else None
                tx.created_at = as_datetime(
                    item.get("date") or item.get("createdAt")
                    or item.get("created_at"),
                    "fidelityTransactions.date")
                tx.raw_data = item
                fidelity_applied += 1

            # 8. Histórico de preços vindo no snapshot. Mesma regra dos
            # endpoints /api/prices/history: somente admin normaliza;
            # operador mantém a seção no backup JSONB como pendente.
            price_history = payload.get("priceHistory") or []
            if not isinstance(price_history, list) or len(price_history) > 10000:
                raise SyncError(
                    "A seção priceHistory precisa ser uma lista "
                    "de até 10.000 registros.",
                    section="priceHistory", field="priceHistory")
            price_applied = 0
            if user.role == "admin":
                import hashlib
                for item in price_history:
                    ctx.update(section="priceHistory", record_id=None)
                    if not isinstance(item, dict):
                        raise SyncError("Cotação inválida no snapshot.")
                    name = str(item.get("productName") or item.get("title")
                               or item.get("nome") or "").strip()
                    price = as_decimal(item.get("price"),
                                       "priceHistory.price")
                    if not name or price is None or price <= 0:
                        raise SyncError(
                            "Cotação precisa de productName e price maior "
                            "que zero.",
                            field="productName" if not name else "price")
                    record_id = str(item.get("id") or "").strip()
                    ctx["record_id"] = record_id or None
                    if record_id:
                        check_id(record_id, 100)
                    if not record_id:
                        # ID determinístico: reenvio do mesmo snapshot não
                        # duplica cotações legadas sem id.
                        seed = "|".join([
                            store_id, name.lower(), str(price),
                            str(item.get("date") or ""),
                            str(item.get("store")
                                or item.get("source") or ""),
                        ])
                        record_id = "snap-" + hashlib.sha1(
                            seed.encode("utf-8")).hexdigest()[:32]
                    if ("price_history", record_id) in tombstoned:
                        tombstoned_skipped += 1
                        continue
                    if find_row(PriceHistory, record_id):
                        continue
                    product_external = str(
                        item.get("productId") or item.get("product_id")
                        or "").strip() or None
                    product_row = find_row(Product, product_external) \
                        if product_external else None
                    product_id = product_row.id if product_row else None
                    source_type = str(
                        item.get("sourceType") or item.get("source_type")
                        or "").strip() or None
                    if source_type not in (
                            "own_store", "competitor", "supplier",
                            "market_survey"):
                        source_type = None
                    create_row(PriceHistory, record_id,
                        product_id=product_id,
                        product_name=name[:200], price=price,
                        source=str(item.get("store")
                                   or item.get("source") or "—")[:160],
                        observed_at=as_datetime(
                            item.get("date") or item.get("observed_at"),
                            "priceHistory.date"),
                        observed_city=str(
                            item.get("observedCity")
                            or item.get("observed_city") or "")[:80] or None,
                        source_type=source_type,
                        raw_data=item,
                    )
                    price_applied += 1

            # Deleções aplicadas depois da extração, na mesma transação:
            # registro presente no snapshot E na lista de deleções já foi
            # ignorado acima e agora é soft-deletado; referências de
            # outros registros ao excluído foram resolvidas para a linha
            # (histórico preservado) antes da anonimização/liberação.
            new_version = current_version + 1
            deletions_applied = []
            for entity, external_id, client_deleted_at in deletions_to_apply:
                apply_tombstone(
                    store_id, entity, external_id,
                    applied_version=new_version, origin="snapshot",
                    user_id=user.id,
                    client_deleted_at=client_deleted_at)
                deletions_applied.append(
                    {"entity": entity, "id": external_id})

            # O payload gravado não pode trazer o excluído de volta
            # para a PWA (GET /api/state): expurga tombstonados da
            # cópia armazenada. A resposta não muda.
            strip_tombstoned_from_payload(payload, tombstoned)

            # O JSON é mantido como backup remoto na mesma transação das tabelas.
            if state_row:
                state_row.payload = payload
                state_row.version += 1
            else:
                state_row = StoreState(store_id=store_id, payload=payload, version=1)
                db.session.add(state_row)

            # Etapa 2: cada versão aceita vira backup restaurável com
            # checksum, na mesma transação do sync.
            from .backup import record_state_history
            record_state_history(
                store_id, state_row.version, payload, source="snapshot",
                user_id=user.id,
                device_id=str(payload.get("device_id") or "")[:100] or None,
            )

            db.session.commit()
            # Seções normalizadas acima não são mais pendentes. Preços só
            # ficam pendentes quando quem sincroniza não é admin.
            pending_sections = (
                ["priceHistory"] if price_history and user.role != "admin"
                else []
            )
            return jsonify(
                version=state_row.version,
                updated_at=state_row.updated_at.isoformat(),
                relational={"suppliers": len(suppliers), "clients": len(clients),
                            "products": len(products), "sales": len(sales),
                            "purchase_orders": len(purchase_orders),
                            "fidelity_transactions": fidelity_applied,
                            "fidelity_transactions_skipped": fidelity_skipped,
                            "price_history": price_applied},
                pending_sections=pending_sections,
                backup="store_state",
                # Ack da Etapa 3: o frontend só limpa da fila local as
                # deleções listadas aqui. Recusadas (perfil) permanecem
                # na fila e são reenviadas no próximo sync.
                deletions_applied=deletions_applied,
                deletions_rejected=deletions_rejected,
                tombstoned_skipped=tombstoned_skipped,
            ), 200
        except SyncError as error:
            db.session.rollback()
            error_body = {"error": error.message, "code": error.code}
            if error.section is not None:
                error_body["section"] = error.section
            if error.record_id is not None:
                error_body["record_id"] = error.record_id
            if error.field is not None:
                error_body["field"] = error.field
            return jsonify(**error_body), error.status
        except Exception:
            db.session.rollback()
            app.logger.exception("Relational snapshot sync failed")
            return jsonify(error="Falha ao sincronizar snapshot relacional. O backup local foi preservado.",
                           code="RELATIONAL_SYNC_FAILED"), 500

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
        # Pesquisa pública do catálogo: não usar token OAuth de vendedor.
        # OAuth só é necessário para recursos privados/em nome de uma conta.
        # Evita acoplar pesquisa de preços a credenciais pessoais ou globais.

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
        # Etapa 3: a API expõe o external_id (id local do frontend);
        # a PK interna só aparece em linhas legadas sem external_id.
        from .models import Product as _Product
        raw = item.raw_data if isinstance(item.raw_data, dict) else {}
        product_external = None
        if item.product_id:
            linked = db.session.get(_Product, item.product_id)
            product_external = (linked.external_id or linked.id) \
                if linked else None
        return {
            "id": item.external_id or item.id,
            "productName": item.product_name,
            "price": float(item.price),
            "store": item.source or "—",
            "date": item.observed_at.isoformat(),
            # Sem vínculo relacional, preserva o identificador legado
            # guardado em raw_data (produto só existe no snapshot).
            "productId": product_external or raw.get("productId") or raw.get("product_id"),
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
            query = PriceHistory.query.filter_by(store_id=user.store_id) \
                .filter(PriceHistory.deleted_at.is_(None))
            items = query.order_by(PriceHistory.observed_at.desc()).limit(limit).all()
            serialized = [serialize_price_history(item) for item in items]
            product_id = request.args.get("product_id")
            if product_id:
                serialized = [item for item in serialized if item.get("productId") == product_id]
            return jsonify(items=serialized), 200

        if request.method == "DELETE":
            try:
                from .tombstones import (apply_tombstone,
                                         current_state_version)
                rows = PriceHistory.query.filter_by(
                    store_id=user.store_id).filter(
                    PriceHistory.deleted_at.is_(None)).all()
                version = current_state_version(user.store_id)
                for row in rows:
                    apply_tombstone(
                        user.store_id, "price_history",
                        row.external_id or row.id,
                        applied_version=version, origin="crud",
                        user_id=user.id)
                db.session.commit()
                return jsonify(deleted=True, count=len(rows)), 200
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
                from .tombstones import (find_by_external,
                                         new_internal_id, tombstone_keys)
                if ("price_history", record_id) in \
                        tombstone_keys(user.store_id):
                    continue
                if find_by_external(PriceHistory, user.store_id,
                                    record_id):
                    continue

                raw = dict(entry)
                requested_product_id = str(entry.get("productId") or "").strip() or None
                linked_product = None
                if requested_product_id:
                    linked_product = find_by_external(
                        Product, user.store_id, requested_product_id)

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
                    id=new_internal_id(PriceHistory, record_id),
                    external_id=record_id,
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

    @app.route("/api/prices/history/<string:history_id>", methods=["GET", "PUT"])
    @jwt_required()
    def price_history_detail(history_id):
        user = authenticated_user()
        if not user:
            return jsonify(error="Sessão inválida."), 401
        if user.role != "admin":
            return jsonify(error="Acesso restrito a administradores."), 403
        from .tombstones import find_by_external
        item = find_by_external(PriceHistory, user.store_id, history_id,
                                include_deleted=False)
        if not item:
            return jsonify(error="Cotação não encontrada."), 404
        if request.method == "PUT":
            body = request.get_json(silent=True)
            if not isinstance(body, dict):
                return jsonify(error="Envie um objeto JSON com productId."), 400
            product_id = str(body.get("productId") or "").strip()
            if not product_id:
                return jsonify(error="Selecione um produto válido."), 400
            product = find_by_external(Product, user.store_id, product_id,
                                       include_deleted=False)
            if not product:
                return jsonify(error="Produto não encontrado nesta loja."), 404
            raw = dict(item.raw_data or {})
            raw["productId"] = product.external_id or product.id
            raw["linkedProductName"] = product.nome
            item.product_id = product.id
            item.raw_data = raw
            try:
                db.session.commit()
            except Exception:
                db.session.rollback()
                app.logger.exception("Price history product link failed")
                return jsonify(error="Não foi possível vincular a cotação ao produto."), 500
            return jsonify(item=serialize_price_history(item)), 200
        return jsonify(item=serialize_price_history(item)), 200

    @app.delete("/api/prices/history/<string:history_id>")
    @jwt_required()
    def delete_price_history_item(history_id):
        user = authenticated_user()
        if not user:
            return jsonify(error="Sessão inválida."), 401
        if user.role != "admin":
            return jsonify(error="Acesso restrito a administradores."), 403
        from .tombstones import (apply_tombstone,
                                 current_state_version,
                                 find_by_external)
        item = find_by_external(PriceHistory, user.store_id, history_id)
        if not item:
            return jsonify(error="Cotação não encontrada."), 404
        already = item.deleted_at is not None
        apply_tombstone(user.store_id, "price_history",
                        item.external_id or item.id,
                        applied_version=current_state_version(user.store_id),
                        origin="crud", user_id=user.id)
        db.session.commit()
        return jsonify(deleted=True, already_deleted=already), 200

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
                PriceHistory.deleted_at.is_(None),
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
                PriceHistory.deleted_at.is_(None),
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
    # Backup JSONB versionado (Etapa 2) — somente admin
    # -----------------------------------------------------------------------
    def _admin_user_or_403():
        user = authenticated_user()
        if not user:
            return None, (jsonify(error="Sessão inválida."), 401)
        if user.role != "admin":
            return None, (jsonify(
                error="Acesso restrito a administradores."), 403)
        return user, None

    # -----------------------------------------------------------------------
    # Loja atual — ver (qualquer perfil) e renomear (admin da loja)
    # -----------------------------------------------------------------------
    def _serialize_store(store):
        return {
            "id": store.id,
            "name": store.name,
            "city": store.city,
            "created_at": store.created_at.isoformat()
            if store.created_at else None,
        }

    @app.get("/api/store")
    @jwt_required()
    def get_current_store():
        """Loja do usuário logado (escopo vem do JWT, nunca do cliente)."""
        user = authenticated_user()
        if not user:
            return jsonify(error="Sessão inválida."), 401
        store = db.session.get(Store, user.store_id)
        if not store:
            return jsonify(error="Loja não encontrada."), 404
        return jsonify(store=_serialize_store(store)), 200

    @app.patch("/api/store")
    @jwt_required()
    def update_current_store():
        """Admin renomeia/edita a própria loja.

        O nome é a chave que desambigua o login multi-loja, então
        renomear para um nome que colida com outra loja na
        comparação normalizada (caixa/acentos/espaços) é 409 —
        duas lojas "Mercado São José"/"mercado sao jose" tornariam
        o campo Loja ambíguo. Sem migration: a unicidade é validada
        aqui, no mesmo critério do login.
        """
        admin, error = _admin_user_or_403()
        if error:
            return error
        store = db.session.get(Store, admin.store_id)
        if not store:
            return jsonify(error="Loja não encontrada."), 404
        body = request.get_json(silent=True) or {}
        if "name" in body:
            name = clean_store_name(body.get("name"))
            if not name:
                return jsonify(
                    error="Informe o nome da loja."), 400
            if len(name) > 160:
                return jsonify(
                    error="O nome da loja deve ter no máximo "
                          "160 caracteres."), 400
            name_key = normalize_store_name(name)
            conflict = any(
                normalize_store_name(other.name) == name_key
                for other in Store.query.filter(
                    Store.id != store.id).all())
            if conflict:
                return jsonify(
                    error="Já existe outra loja com esse nome. "
                          "Escolha um nome diferente para não "
                          "confundir o login.",
                    code="STORE_NAME_TAKEN"), 409
            store.name = name
        if "city" in body:
            city = clean_store_name(body.get("city")) or None
            if city and len(city) > 80:
                return jsonify(
                    error="A cidade deve ter no máximo "
                          "80 caracteres."), 400
            store.city = city
        db.session.commit()
        return jsonify(store=_serialize_store(store)), 200

    # -----------------------------------------------------------------------
    # Gestão de usuários (MVP) — somente admin, restrita à própria loja
    # -----------------------------------------------------------------------
    def _target_user_or_404(admin, user_id):
        """Usuário da loja do admin; de outra loja é 404 (invisível)."""
        target = User.query.filter_by(
            id=user_id, store_id=admin.store_id).first()
        if not target:
            return None, (jsonify(
                error="Usuário não encontrado."), 404)
        return target, None

    def _active_admin_count(store_id):
        return User.query.filter_by(
            store_id=store_id, role="admin", active=True).count()

    @app.get("/api/admin/users")
    @jwt_required()
    def list_users():
        admin, error = _admin_user_or_403()
        if error:
            return error
        rows = (User.query.filter_by(store_id=admin.store_id)
                .order_by(User.username).all())
        store_name = _store_name(admin.store_id)
        return jsonify(
            store={"id": admin.store_id, "name": store_name},
            users=[serialize_user(u, store_name) for u in rows]), 200

    @app.post("/api/admin/users")
    @jwt_required()
    def create_user_admin():
        """Cria usuário na loja do admin com senha temporária.

        A temporária volta uma única vez nesta resposta (mostrar e
        entregar ao funcionário); o primeiro login exige a troca.
        """
        from .users import (generate_temporary_password,
                            normalize_username, validate_username)
        admin, error = _admin_user_or_403()
        if error:
            return error
        body = request.get_json(silent=True) or {}
        username = normalize_username(body.get("username"))
        name = str(body.get("name") or body.get("nome") or "").strip()
        email = str(body.get("email") or "").strip() or None
        role = str(body.get("role") or "operador").strip().lower()
        username_error = validate_username(username)
        if username_error:
            return jsonify(error=username_error), 400
        if not name or len(name) > 160:
            return jsonify(error="Informe o nome do usuário."), 400
        if email and (len(email) > 254 or "@" not in email):
            return jsonify(error="E-mail inválido."), 400
        if role not in ("admin", "operador"):
            return jsonify(
                error="Perfil inválido: use admin ou operador."), 400
        if User.query.filter_by(store_id=admin.store_id,
                                username=username).first():
            return jsonify(
                error="Já existe usuário com esse login nesta loja.",
                code="USERNAME_TAKEN"), 409
        temporary = generate_temporary_password()
        user = User(store_id=admin.store_id, username=username,
                    name=name, email=email, role=role, active=True,
                    must_change_password=True,
                    password_hash=generate_password_hash(temporary))
        db.session.add(user)
        db.session.commit()
        return jsonify(
            user=serialize_user(user, _store_name(admin.store_id)),
            temporary_password=temporary), 201

    @app.patch("/api/admin/users/<string:user_id>")
    @jwt_required()
    def update_user_admin(user_id):
        """Edita nome/e-mail/papel e ativa/desativa.

        Proteções: admin não desativa nem rebaixa a si mesmo, e o
        último admin ativo da loja não pode ser desativado/rebaixado
        (a loja nunca fica sem quem administre). Desativar corta o
        acesso na hora, mesmo com JWT válido (estado vem do banco).
        """
        admin, error = _admin_user_or_403()
        if error:
            return error
        target, error = _target_user_or_404(admin, user_id)
        if error:
            return error
        body = request.get_json(silent=True) or {}
        if "name" in body or "nome" in body:
            name = str(body.get("name") or body.get("nome")
                       or "").strip()
            if not name or len(name) > 160:
                return jsonify(error="Informe o nome do usuário."), 400
            target.name = name
        if "email" in body:
            email = str(body.get("email") or "").strip() or None
            if email and (len(email) > 254 or "@" not in email):
                return jsonify(error="E-mail inválido."), 400
            target.email = email
        new_role = target.role
        if "role" in body:
            new_role = str(body.get("role") or "").strip().lower()
            if new_role not in ("admin", "operador"):
                return jsonify(
                    error="Perfil inválido: use admin ou operador."), 400
        new_active = target.active
        if "active" in body:
            if not isinstance(body["active"], bool):
                return jsonify(
                    error="active deve ser verdadeiro ou falso."), 400
            new_active = body["active"]
        demoting = target.role == "admin" and new_role != "admin"
        deactivating = target.active and not new_active
        if target.id == admin.id and deactivating:
            return jsonify(
                error="Você não pode desativar o próprio usuário.",
                code="SELF_DEACTIVATION"), 403
        if target.id == admin.id and demoting:
            return jsonify(
                error="Você não pode rebaixar o próprio perfil.",
                code="SELF_DEMOTION"), 403
        if (demoting or deactivating) and target.role == "admin" \
                and target.active \
                and _active_admin_count(admin.store_id) <= 1:
            return jsonify(
                error="A loja precisa de ao menos um administrador "
                      "ativo.",
                code="LAST_ACTIVE_ADMIN"), 403
        target.role = new_role
        target.active = new_active
        db.session.commit()
        return jsonify(user=serialize_user(
            target, _store_name(admin.store_id))), 200

    @app.post("/api/admin/users/<string:user_id>/reset-password")
    @jwt_required()
    def reset_user_password(user_id):
        """Redefine a senha: temporária nova + troca obrigatória.

        Também destrava usuário restaurado de backup (senha
        placeholder). Sessões existentes do usuário ficam limitadas
        à troca de senha até ele entrar com a temporária e trocá-la.
        A temporária volta uma única vez nesta resposta.
        """
        from .users import generate_temporary_password
        admin, error = _admin_user_or_403()
        if error:
            return error
        target, error = _target_user_or_404(admin, user_id)
        if error:
            return error
        if target.id == admin.id:
            return jsonify(
                error="Para a sua própria senha, use a troca de "
                      "senha informando a senha atual.",
                code="SELF_RESET"), 403
        temporary = generate_temporary_password()
        target.password_hash = generate_password_hash(temporary)
        target.must_change_password = True
        db.session.commit()
        return jsonify(
            user=serialize_user(target, _store_name(admin.store_id)),
            temporary_password=temporary), 200

    def _backup_metadata(backup):
        return {
            "id": backup.id, "store_id": backup.store_id,
            "schema_version": backup.schema_version,
            "source": backup.source,
            "checksum_sha256": backup.checksum_sha256,
            "table_counts": backup.table_counts,
            "created_by": backup.created_by,
            "created_at": backup.created_at.isoformat()
            if backup.created_at else None,
        }

    @app.post("/api/admin/backup")
    @jwt_required()
    def create_backup():
        """Exporta todas as tabelas da loja para um backup JSONB versionado."""
        user, error = _admin_user_or_403()
        if error:
            return error
        from .backup import create_store_backup
        backup = create_store_backup(user.store_id, source="manual",
                                     created_by=user.id)
        db.session.commit()
        return jsonify(backup=_backup_metadata(backup)), 201

    @app.get("/api/admin/backups")
    @jwt_required()
    def list_backups():
        user, error = _admin_user_or_403()
        if error:
            return error
        from .models import StoreBackup
        rows = (StoreBackup.query.filter_by(store_id=user.store_id)
                .order_by(StoreBackup.created_at.desc()).limit(100).all())
        return jsonify(backups=[_backup_metadata(b) for b in rows]), 200

    @app.get("/api/admin/backups/<string:backup_id>")
    @jwt_required()
    def download_backup(backup_id):
        """Documento completo do backup (para guardar fora do servidor)."""
        user, error = _admin_user_or_403()
        if error:
            return error
        from .models import StoreBackup
        backup = StoreBackup.query.filter_by(
            id=backup_id, store_id=user.store_id).first()
        if not backup:
            return jsonify(error="Backup não encontrado."), 404
        return jsonify(backup=_backup_metadata(backup),
                       document=backup.document), 200

    @app.post("/api/admin/backups/<string:backup_id>/restore")
    @jwt_required()
    def restore_backup(backup_id):
        """Restaura um backup. Dry-run é o padrão.

        Aplicar de verdade exige ``{"dry_run": false,
        "confirm": "RESTAURAR"}`` e gera antes um backup do estado atual
        (source="pre-restore"), na mesma transação.
        """
        user, error = _admin_user_or_403()
        if error:
            return error
        from .backup import (BackupError, create_store_backup,
                             record_state_history,
                             restore_backup_document)
        from .models import StoreBackup, StoreState
        backup = StoreBackup.query.filter_by(
            id=backup_id, store_id=user.store_id).first()
        if not backup:
            return jsonify(error="Backup não encontrado."), 404
        body = request.get_json(silent=True) or {}
        dry_run = body.get("dry_run", True)
        if not isinstance(dry_run, bool):
            return jsonify(error="dry_run deve ser booleano."), 400
        if not dry_run and body.get("confirm") != "RESTAURAR":
            return jsonify(
                error='Restauração real exige confirm="RESTAURAR". '
                      "Rode o dry-run primeiro.",
                code="RESTORE_CONFIRMATION_REQUIRED"), 400
        try:
            pre_restore_id = None
            if not dry_run:
                pre = create_store_backup(user.store_id,
                                          source="pre-restore",
                                          created_by=user.id)
                pre_restore_id = pre.id
            report = restore_backup_document(
                backup.document, user.store_id, dry_run=dry_run)
            if not dry_run:
                state = StoreState.query.filter_by(
                    store_id=user.store_id).first()
                if state:
                    record_state_history(
                        user.store_id, state.version, state.payload,
                        source="restore", user_id=user.id)
                db.session.commit()
            report["backup_id"] = backup.id
            report["pre_restore_backup_id"] = pre_restore_id
            return jsonify(report=report), 200
        except BackupError as exc:
            db.session.rollback()
            return jsonify(error=exc.message, code=exc.code), 422
        except Exception:
            db.session.rollback()
            app.logger.exception("Backup restore failed")
            return jsonify(error="Falha ao restaurar backup; "
                                 "nenhuma alteração foi aplicada.",
                           code="BACKUP_RESTORE_FAILED"), 500

    @app.get("/api/admin/state-history")
    @jwt_required()
    def list_state_history():
        """Versões do snapshot guardadas (metadados, sem payload)."""
        user, error = _admin_user_or_403()
        if error:
            return error
        from .models import StoreStateHistory
        rows = (StoreStateHistory.query.filter_by(store_id=user.store_id)
                .order_by(StoreStateHistory.version.desc())
                .limit(100).all())
        return jsonify(history=[{
            "id": r.id, "version": r.version, "source": r.source,
            "checksum_sha256": r.checksum_sha256,
            "device_id": r.device_id, "user_id": r.user_id,
            "created_at": r.created_at.isoformat() if r.created_at else None,
        } for r in rows]), 200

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
        """Rota legada descontinuada (410 Gone).

        Gravava só o payload JSON, sem normalizar para as tabelas
        relacionais e sem restrição por perfil: uma porta lateral que
        dessincronizava snapshot x relacional (análise 2026-12-16,
        §5/§7 item 5). Nenhum chamador no frontend (grep em js/ e
        index.html: só GET /api/state é usado, e ele permanece intacto).
        Escrita é exclusivamente via PUT /api/sync/snapshot, que mantém
        lock, barreira de versão (409) e histórico da Etapa 2.
        Autenticação continua exigida: sem sessão válida é 401, como antes.
        """
        if not current_store_id():
            return jsonify(error="Sessão inválida."), 401
        return jsonify(
            error="PUT /api/state foi descontinuado e não grava mais o "
                  "estado. Envie o snapshot para PUT /api/sync/snapshot.",
            code="STATE_PUT_DEPRECATED",
            replacement="/api/sync/snapshot",
        ), 410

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
    import click

    def _resolve_store_cli(store_hint):
        """Loja por id ou nome (caixa/acentos/espaços ignorados).

        Sem dica: só resolve se houver exatamente uma loja — com
        mais de uma, lista as opções e exige --store (nunca cria na
        loja errada em silêncio, como o create-user antigo fazia).
        """
        stores = Store.query.order_by(Store.created_at).all()
        if not stores:
            raise SystemExit(
                "Crie primeiro o administrador com flask create-admin.")
        if store_hint:
            hint = store_hint.strip()
            matches = [s for s in stores
                       if s.id == hint
                       or normalize_store_name(s.name)
                       == normalize_store_name(hint)]
            if not matches:
                raise SystemExit(
                    f"Loja não encontrada: {hint!r}. Lojas: "
                    + "; ".join(f"{s.name} ({s.id})" for s in stores))
            if len(matches) > 1:
                raise SystemExit(
                    "Mais de uma loja com esse nome; use --store com "
                    "o id: " + "; ".join(
                        f"{s.name} ({s.id})" for s in matches))
            return matches[0]
        if len(stores) == 1:
            return stores[0]
        raise SystemExit(
            "Há mais de uma loja; informe --store com o nome ou id: "
            + "; ".join(f"{s.name} ({s.id})" for s in stores))

    @app.cli.command("create-admin")
    def create_admin():
        """Cria a primeira loja e o administrador (interativo)."""
        import getpass
        from sqlalchemy import select
        if db.session.scalar(select(User.id).limit(1)):
            raise SystemExit(
                "Já existe usuário cadastrado. Use create-user para "
                "usuários e create-store para uma nova loja.")
        store_name = input("Nome do mercado: ").strip()
        city = input("Cidade da loja (ex: Franca): ").strip() or None
        username = input("Usuário administrador: ").strip().lower()
        name = input("Nome do administrador: ").strip()
        email = input("E-mail (opcional): ").strip() or None
        password = getpass.getpass("Senha (mínimo 12 caracteres): ")
        if not store_name or not username or not name \
                or len(password) < 12:
            raise SystemExit(
                "Mercado, usuário e nome são obrigatórios; senha "
                "deve ter ao menos 12 caracteres.")
        store = Store(name=store_name, city=city)
        db.session.add(store)
        db.session.flush()
        db.session.add(User(
            store_id=store.id, username=username, name=name,
            email=email,
            password_hash=generate_password_hash(password),
            role="admin"))
        db.session.commit()
        print("Administrador criado para o mercado:", store.name,
              "—", store.city or "(sem cidade)", f"({store.id})")

    @app.cli.command("create-store")
    @click.option("--name", "store_name", default=None,
                  help="Nome da nova loja.")
    @click.option("--city", default=None, help="Cidade da loja.")
    @click.option("--username", default=None,
                  help="Login do administrador (pode repetir o de "
                       "outra loja, ex.: admin).")
    @click.option("--admin-name", default=None,
                  help="Nome do administrador.")
    @click.option("--email", default=None, help="E-mail (opcional).")
    def create_store(store_name, city, username, admin_name, email):
        """Cria uma loja adicional com seu administrador.

        O username pode ser o mesmo de outra loja (ex.: admin nas
        duas): o login desambigua pela senha e, se ela também for a
        mesma, pelo campo Loja. Senha é pedida sem eco (getpass).
        """
        import getpass
        store_name = (store_name
                      or input("Nome do mercado: ")).strip()
        city = (city if city is not None
                else input("Cidade da loja (ex: Franca): ")).strip() \
            or None
        username = (username
                    or input("Usuário administrador: ")).strip().lower()
        admin_name = (admin_name
                      or input("Nome do administrador: ")).strip()
        email = (email if email is not None
                 else input("E-mail (opcional): ")).strip() or None
        password = getpass.getpass("Senha (mínimo 12 caracteres): ")
        if not store_name or not username or not admin_name \
                or len(password) < 12:
            raise SystemExit(
                "Mercado, usuário e nome são obrigatórios; senha "
                "deve ter ao menos 12 caracteres.")
        store = Store(name=store_name, city=city)
        db.session.add(store)
        db.session.flush()
        db.session.add(User(
            store_id=store.id, username=username, name=admin_name,
            email=email,
            password_hash=generate_password_hash(password),
            role="admin"))
        db.session.commit()
        print("Loja criada:", store.name, f"({store.id})",
              "— administrador:", username)

    @app.cli.command("create-user")
    @click.option("--store", "store_hint", default=None,
                  help="Nome exato ou id da loja. Obrigatório se "
                       "houver mais de uma loja.")
    @click.option("--username", default=None, help="Login novo.")
    @click.option("--name", default=None, help="Nome do usuário.")
    @click.option("--email", default=None, help="E-mail (opcional).")
    @click.option("--role", default=None,
                  type=click.Choice(["operador", "admin"]),
                  help="Perfil (padrão: operador).")
    @click.option("--temporary-password", is_flag=True,
                  help="Gera senha temporária (mostrada uma vez) "
                       "com troca obrigatória no primeiro login, "
                       "em vez de pedir a senha.")
    def create_user(store_hint, username, name, email, role,
                    temporary_password):
        """Cria usuário numa loja (ver --store)."""
        import getpass
        from .users import (generate_temporary_password,
                            normalize_username, validate_username)
        store = _resolve_store_cli(store_hint)
        username = normalize_username(
            username or input("Usuário novo: "))
        name = (name or input("Nome: ")).strip()
        email = (email if email is not None
                 else input("E-mail (opcional): ")).strip() or None
        role = (role or input(
            "Perfil [operador/admin] (operador): ")
            .strip().lower() or "operador")
        username_error = validate_username(username)
        if username_error or not name \
                or role not in ("admin", "operador"):
            raise SystemExit(username_error or "Nome obrigatório e "
                             "perfil deve ser admin ou operador.")
        if User.query.filter_by(store_id=store.id,
                                username=username).first():
            raise SystemExit(
                f"Já existe usuário {username!r} na loja "
                f"{store.name!r}.")
        temporary = None
        if temporary_password:
            temporary = generate_temporary_password()
            password = temporary
        else:
            password = getpass.getpass(
                "Senha (mínimo 12 caracteres): ")
            if len(password) < 12:
                raise SystemExit(
                    "Senha menor que 12 caracteres.")
        db.session.add(User(
            store_id=store.id, username=username, name=name,
            email=email, role=role,
            must_change_password=bool(temporary),
            password_hash=generate_password_hash(password)))
        db.session.commit()
        print("Usuário criado:", username, "na loja", store.name)
        if temporary:
            print("Senha temporária (mostrada uma única vez, troca "
                  "obrigatória no primeiro login):", temporary)

    @app.cli.command("reset-password")
    @click.option("--store", "store_hint", default=None,
                  help="Nome exato ou id da loja. Obrigatório se "
                       "houver mais de uma loja.")
    @click.option("--username", required=True,
                  help="Login cuja senha será redefinida.")
    def reset_password_cli(store_hint, username):
        """Redefine a senha gerando temporária (troca obrigatória).

        Saída de emergência do servidor: destrava inclusive o admin
        único cuja senha foi travada por restauração de backup e
        que, por isso, não consegue usar a tela de usuários.
        """
        from .users import generate_temporary_password, \
            normalize_username
        store = _resolve_store_cli(store_hint)
        user = User.query.filter_by(
            store_id=store.id,
            username=normalize_username(username)).first()
        if not user:
            raise SystemExit(
                f"Usuário {username!r} não encontrado na loja "
                f"{store.name!r}.")
        temporary = generate_temporary_password()
        user.password_hash = generate_password_hash(temporary)
        user.must_change_password = True
        db.session.commit()
        print("Senha redefinida para", user.username, "na loja",
              store.name)
        print("Senha temporária (mostrada uma única vez, troca "
              "obrigatória no primeiro login):", temporary)

    return app
