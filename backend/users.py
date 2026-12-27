"""Usuários do GST Market — MVP (escopo (a) da análise 2026-12-17).

Peças puras/testáveis da parte de usuários, sem rota HTTP:

- :class:`LoginRateLimiter` — freio de força bruta no login, próprio,
  sem dependência externa. Estado em memória por processo (mesmo
  pressuposto do cache de preços em ``backend/__init__.py``: Gunicorn
  sync). Se escalar para vários workers, cada worker tem seu contador
  — o bloqueio continua existindo, só fica ``workers`` vezes mais
  permissivo; trocar por Redis é o passo seguinte documentado.
  O relógio é injetável (``clock``) para os testes avançarem o tempo
  sem ``sleep``.
- :func:`generate_temporary_password` — senha temporária legível para
  o admin ditar/entregar uma única vez (criação e redefinição).
- :func:`serialize_user` — representação pública do usuário (nunca
  inclui hash; inclui ``must_change_password``/``last_login``).
- Validações de username/senha compartilhadas por API e CLI.

Decisão de login multi-loja (menos invasiva): ``username`` continua
único **por loja** (ninguém é renomeado). O login aceita um campo
opcional ``store`` (nome exato da loja, sem diferenciar maiúsculas,
ou o ``store_id``). Sem o campo, a senha desambigua: se ela confere
com exatamente um usuário ativo daquele username, entra; se confere
com mais de um (mesmo username **e** mesma senha em lojas
diferentes), a API responde 409 ``STORE_REQUIRED`` pedindo a loja —
só depois da senha correta, sem vazar existência para quem erra.
"""
import re
import secrets
import unicodedata
import threading
import time

# Política existente (CLI create-admin/create-user): mínimo 12.
MIN_PASSWORD_LENGTH = 12
ROLES = ("admin", "operador")

# Username novo (API/CLI): minúsculas, dígitos, ponto, hífen e
# underscore. Usuários legados fora do padrão continuam entrando —
# a validação só vale para criação.
_USERNAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{2,79}$")

# Alfabeto sem caracteres ambíguos (0/O, 1/l/I) para ditar por telefone.
_TEMP_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZabcdefghjkmnpqrstuvwxyz23456789"


def normalize_username(value):
    return str(value or "").strip().lower()


def clean_store_name(value):
    """Nome da loja para exibição: trim + espaços internos colapsados."""
    return " ".join(str(value or "").split())


def normalize_store_name(value):
    """Chave de comparação do nome da loja no login/renomeação.

    Ignora caixa, acentos e espaços extras ("  MERCADO   São José "
    casa com "Mercado Sao Jose"), para o campo Loja do login não
    recusar quem digitou o nome certo de outro jeito. Não é usada
    para exibição — o nome gravado preserva acentos e caixa.
    """
    decomposed = unicodedata.normalize(
        "NFKD", clean_store_name(value).casefold())
    return "".join(ch for ch in decomposed
                   if not unicodedata.combining(ch))


def validate_username(username):
    """Retorna mensagem de erro pt-BR ou None se válido."""
    if not _USERNAME_RE.match(username or ""):
        return ("Usuário inválido: use de 3 a 80 caracteres, só letras "
                "minúsculas, números, ponto, hífen ou underscore, "
                "começando por letra ou número.")
    return None


def validate_password(password):
    if not isinstance(password, str) or len(password) < MIN_PASSWORD_LENGTH:
        return (f"A senha deve ter ao menos {MIN_PASSWORD_LENGTH} "
                "caracteres.")
    return None


def generate_temporary_password():
    """Senha temporária no formato XXXX-XXXX-XXXX-XXXX (19 chars).

    Gerada com ``secrets`` (CSPRNG). É mostrada uma única vez na
    resposta da API/CLI e nunca é gravada em claro nem logada; o
    usuário é obrigado a trocá-la no primeiro login
    (``must_change_password``).
    """
    groups = ["".join(secrets.choice(_TEMP_ALPHABET) for _ in range(4))
              for _ in range(4)]
    return "-".join(groups)


def serialize_user(user, store_name=None):
    """Usuário público. ``nome`` mantém o contrato histórico do
    frontend; ``password_locked`` indica a senha-placeholder de
    restauração de backup (admin precisa redefinir)."""
    from .backup import RESTORED_PASSWORD_PLACEHOLDER
    return {
        "id": user.id,
        "username": user.username,
        "nome": user.name,
        "email": user.email,
        "role": user.role,
        "active": bool(user.active),
        "store_id": user.store_id,
        "store_name": store_name,
        "must_change_password": bool(user.must_change_password),
        "password_locked": user.password_hash
        == RESTORED_PASSWORD_PLACEHOLDER,
        "last_login": user.last_login.isoformat()
        if getattr(user, "last_login", None) else None,
        "created_at": user.created_at.isoformat()
        if user.created_at else None,
    }


class LoginRateLimiter:
    """Bloqueio temporário após N falhas numa janela.

    Dois contadores independentes por tentativa (quem chama decide as
    chaves; o login usa ``user:<loja>:<username>`` e ``ip:<ip>`` com
    limites diferentes). Ao atingir o limite, a chave fica bloqueada
    por ``block_seconds`` e o contador zera — expirado o bloqueio, o
    usuário volta a tentar do zero. Sucesso limpa só a chave do
    usuário (o IP continua decaindo pela janela, para um acerto não
    apagar o rastro de um ataque distribuído no mesmo IP).

    Thread-safe (lock) e com relógio injetável para testes.
    """

    def __init__(self, max_attempts=5, window_seconds=900,
                 block_seconds=900, clock=None):
        self.max_attempts = max_attempts
        self.window_seconds = window_seconds
        self.block_seconds = block_seconds
        self._clock = clock or time.monotonic
        self._lock = threading.Lock()
        # chave -> {"failures": [timestamps], "blocked_until": float|None,
        #           "max_attempts": int}
        self._entries = {}

    def _entry(self, key, max_attempts):
        entry = self._entries.get(key)
        if entry is None:
            entry = {"failures": [], "blocked_until": None,
                     "max_attempts": max_attempts or self.max_attempts}
            self._entries[key] = entry
        return entry

    def retry_after(self, key, max_attempts=None):
        """Segundos restantes de bloqueio da chave, ou 0 se livre."""
        now = self._clock()
        with self._lock:
            entry = self._entries.get(key)
            if not entry or not entry["blocked_until"]:
                return 0
            remaining = entry["blocked_until"] - now
            if remaining <= 0:
                entry["blocked_until"] = None
                entry["failures"] = []
                return 0
            return int(remaining) + 1

    def record_failure(self, key, max_attempts=None):
        """Registra uma falha; retorna retry_after (>0 se bloqueou)."""
        now = self._clock()
        with self._lock:
            entry = self._entry(key, max_attempts)
            if entry["blocked_until"]:
                remaining = entry["blocked_until"] - now
                if remaining > 0:
                    return int(remaining) + 1
                entry["blocked_until"] = None
                entry["failures"] = []
            cutoff = now - self.window_seconds
            entry["failures"] = [t for t in entry["failures"]
                                 if t > cutoff]
            entry["failures"].append(now)
            if len(entry["failures"]) >= entry["max_attempts"]:
                entry["blocked_until"] = now + self.block_seconds
                entry["failures"] = []
                return int(self.block_seconds)
            return 0

    def record_success(self, key):
        with self._lock:
            self._entries.pop(key, None)

    def reset(self):
        with self._lock:
            self._entries.clear()
