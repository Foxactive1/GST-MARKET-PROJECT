"""Testes do MVP de usuários (escopo (a), análise 2026-12-17).

Cobre: login multi-loja com mesmo username, rate limit (bloqueio e
expiração com relógio injetável), gestão admin-only com isolamento
por loja, proteções (auto-desativação/auto-rebaixamento/último
admin), troca obrigatória (bloqueio + liberação), redefinição
destravando usuário pós-restore, desativado perdendo acesso na
hora, troca da própria senha, CLI com loja e migração 0006 a partir
de schema pré-migração. Banco SQLite em memória; nenhum dado real.
"""
import re
import unittest
from unittest.mock import patch

from werkzeug.security import generate_password_hash

from backend import create_app, db
from backend.models import Store, User
from backend.users import (LoginRateLimiter,
                           generate_temporary_password,
                           validate_username)

SENHA = "senha-de-teste-123"


def fast_hash(password):
    # Hash barato só para fixture; check_password_hash valida igual.
    return generate_password_hash(password, method="pbkdf2:sha256:1000")


def make_app(clock=None, **overrides):
    config = {
        "TESTING": True,
        "SECRET_KEY": "test-secret-for-gst-market-tests-32-bytes",
        "JWT_SECRET_KEY": "test-jwt-secret-for-gst-market-tests-32-bytes",
        "SQLALCHEMY_DATABASE_URI": "sqlite://",
    }
    if clock is not None:
        config["LOGIN_RATE_LIMIT_CLOCK"] = clock
    config.update(overrides)
    return create_app(config)


class UsersTestCase(unittest.TestCase):
    def setUp(self):
        self.now = [1000.0]
        self.app = make_app(clock=lambda: self.now[0])
        self.client = self.app.test_client()
        with self.app.app_context():
            db.create_all()
            self.store_a = Store(name="Mercado Alfa", city="Franca")
            self.store_b = Store(name="Mercado Beta", city="Franca")
            db.session.add_all([self.store_a, self.store_b])
            db.session.flush()
            self.admin_a = User(
                store_id=self.store_a.id, username="admin",
                name="Admin Alfa", password_hash=fast_hash(SENHA),
                role="admin")
            self.admin_b = User(
                store_id=self.store_b.id, username="admin",
                name="Admin Beta",
                password_hash=fast_hash("outra-senha-456"),
                role="admin")
            self.operator_a = User(
                store_id=self.store_a.id, username="caixa1",
                name="Caixa Um", password_hash=fast_hash(SENHA),
                role="operador")
            db.session.add_all(
                [self.admin_a, self.admin_b, self.operator_a])
            db.session.commit()
            self.store_a_id = self.store_a.id
            self.store_b_id = self.store_b.id
            self.admin_a_id = self.admin_a.id
            self.admin_b_id = self.admin_b.id
            self.operator_a_id = self.operator_a.id

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()

    def login(self, username="admin", password=SENHA, store=None):
        body = {"username": username, "password": password}
        if store is not None:
            body["store"] = store
        return self.client.post("/api/auth/login", json=body)

    def token(self, username="admin", password=SENHA, store=None):
        response = self.login(username, password, store)
        self.assertEqual(response.status_code, 200, response.get_json())
        return response.get_json()["access_token"]

    def auth(self, username="admin", password=SENHA, store=None):
        return {"Authorization":
                f"Bearer {self.token(username, password, store)}"}

    # -- login multi-loja ------------------------------------------------
    def test_same_username_different_passwords_resolves_store(self):
        alfa = self.login("admin", SENHA)
        self.assertEqual(alfa.status_code, 200)
        self.assertEqual(alfa.get_json()["user"]["store_id"],
                         self.store_a_id)
        self.assertEqual(alfa.get_json()["user"]["store_name"],
                         "Mercado Alfa")
        beta = self.login("admin", "outra-senha-456")
        self.assertEqual(beta.status_code, 200)
        self.assertEqual(beta.get_json()["user"]["store_id"],
                         self.store_b_id)

    def test_same_username_same_password_requires_store(self):
        with self.app.app_context():
            admin_b = db.session.get(User, self.admin_b_id)
            admin_b.password_hash = fast_hash(SENHA)
            db.session.commit()
        ambiguous = self.login("admin", SENHA)
        self.assertEqual(ambiguous.status_code, 409)
        self.assertEqual(ambiguous.get_json()["code"], "STORE_REQUIRED")
        # Nome da loja (sem diferenciar maiúsculas) desambigua.
        beta = self.login("admin", SENHA, store="mercado beta")
        self.assertEqual(beta.status_code, 200)
        self.assertEqual(beta.get_json()["user"]["store_id"],
                         self.store_b_id)
        # store_id também.
        alfa = self.login("admin", SENHA, store=self.store_a_id)
        self.assertEqual(alfa.get_json()["user"]["store_id"],
                         self.store_a_id)

    def test_login_errors_do_not_leak_user_or_store_existence(self):
        wrong_password = self.login("admin", "errada-errada")
        unknown_user = self.login("ninguem", "errada-errada")
        unknown_store = self.login("admin", SENHA, store="Loja X")
        wrong_store = self.login("admin", SENHA, store="Mercado Beta")
        for response in (wrong_password, unknown_user, unknown_store,
                         wrong_store):
            self.assertEqual(response.status_code, 401)
            self.assertEqual(response.get_json()["error"],
                             "Usuário ou senha inválidos.")

    def test_login_store_hint_ignores_accents_case_and_spaces(self):
        with self.app.app_context():
            store_a = db.session.get(Store, self.store_a_id)
            store_a.name = "Mercado São José"
            admin_b = db.session.get(User, self.admin_b_id)
            admin_b.password_hash = fast_hash(SENHA)
            db.session.commit()
        # Sem acento, caixa alta e espaços extras: mesmo nome.
        response = self.login(
            "admin", SENHA, store="  MERCADO   sao   jose ")
        self.assertEqual(response.status_code, 200, response.get_json())
        self.assertEqual(response.get_json()["user"]["store_id"],
                         self.store_a_id)
        self.assertEqual(response.get_json()["user"]["store_name"],
                         "Mercado São José")

    # -- loja atual: ver e renomear -------------------------------------
    def test_get_current_store_scoped_to_logged_user(self):
        alfa = self.client.get("/api/store", headers=self.auth())
        self.assertEqual(alfa.status_code, 200)
        self.assertEqual(alfa.get_json()["store"]["id"],
                         self.store_a_id)
        self.assertEqual(alfa.get_json()["store"]["name"],
                         "Mercado Alfa")
        self.assertEqual(alfa.get_json()["store"]["city"], "Franca")
        # Operador também vê a própria loja (somente leitura na UI).
        operador = self.client.get(
            "/api/store",
            headers=self.auth("caixa1", SENHA))
        self.assertEqual(operador.status_code, 200)
        self.assertEqual(operador.get_json()["store"]["id"],
                         self.store_a_id)
        # Admin da outra loja só enxerga a dele, mesmo pedindo outra.
        beta = self.client.get(
            f"/api/store?id={self.store_a_id}",
            headers=self.auth("admin", "outra-senha-456"))
        self.assertEqual(beta.get_json()["store"]["id"],
                         self.store_b_id)
        self.assertEqual(
            self.client.get("/api/store").status_code, 401)

    def test_admin_renames_own_store_and_login_follows(self):
        response = self.client.patch(
            "/api/store", headers=self.auth(),
            json={"name": "  Mercado   São José ", "city": " Franca "})
        self.assertEqual(response.status_code, 200, response.get_json())
        self.assertEqual(response.get_json()["store"]["name"],
                         "Mercado São José")
        # Login com o nome novo sem acento; nome antigo não entra.
        self.assertEqual(
            self.login("admin", SENHA,
                       store="mercado sao jose").status_code, 200)
        self.assertEqual(
            self.login("admin", SENHA,
                       store="Mercado Alfa").status_code, 401)
        # A outra loja não foi tocada.
        beta = self.client.get(
            "/api/store",
            headers=self.auth("admin", "outra-senha-456"))
        self.assertEqual(beta.get_json()["store"]["name"],
                         "Mercado Beta")

    def test_operator_cannot_rename_store(self):
        response = self.client.patch(
            "/api/store", headers=self.auth("caixa1", SENHA),
            json={"name": "Mercado do Caixa"})
        self.assertEqual(response.status_code, 403)
        atual = self.client.get("/api/store", headers=self.auth())
        self.assertEqual(atual.get_json()["store"]["name"],
                         "Mercado Alfa")

    def test_rename_store_validation_and_duplicate_name(self):
        headers = self.auth()
        vazio = self.client.patch(
            "/api/store", headers=headers, json={"name": "   "})
        self.assertEqual(vazio.status_code, 400)
        longo = self.client.patch(
            "/api/store", headers=headers, json={"name": "x" * 161})
        self.assertEqual(longo.status_code, 400)
        # Colisão normalizada com a outra loja (caixa/acentos/espaços).
        duplicado = self.client.patch(
            "/api/store", headers=headers,
            json={"name": "  MERCADO   beta "})
        self.assertEqual(duplicado.status_code, 409)
        self.assertEqual(duplicado.get_json()["code"],
                         "STORE_NAME_TAKEN")
        # Renomear para o próprio nome (outra caixa) é permitido.
        mesmo = self.client.patch(
            "/api/store", headers=headers,
            json={"name": "mercado alfa"})
        self.assertEqual(mesmo.status_code, 200)

    def test_last_login_recorded_and_me_exposes_flags(self):
        with self.app.app_context():
            self.assertIsNone(
                db.session.get(User, self.admin_a_id).last_login)
        response = self.login()
        self.assertIsNotNone(response.get_json()["user"]["last_login"])
        self.assertFalse(
            response.get_json()["user"]["must_change_password"])
        me = self.client.get("/api/auth/me", headers=self.auth())
        self.assertEqual(me.status_code, 200)
        self.assertEqual(me.get_json()["user"]["store_name"],
                         "Mercado Alfa")
        self.assertIsNotNone(me.get_json()["user"]["last_login"])

    # -- rate limit --------------------------------------------------------
    def test_rate_limit_blocks_and_expires(self):
        for _ in range(5):
            self.assertEqual(
                self.login("admin", "errada-errada").status_code, 401)
        blocked = self.login("admin", SENHA)  # nem a certa entra
        self.assertEqual(blocked.status_code, 429)
        self.assertEqual(blocked.get_json()["code"],
                         "LOGIN_RATE_LIMITED")
        self.assertIn("Muitas tentativas", blocked.get_json()["error"])
        self.assertGreater(
            blocked.get_json()["retry_after_seconds"], 0)
        self.assertEqual(blocked.headers.get("Retry-After"),
                         str(blocked.get_json()["retry_after_seconds"]))
        # Outra loja com mesmo username não é punida pela dica de loja.
        self.assertEqual(
            self.login("admin", "outra-senha-456",
                       store="Mercado Beta").status_code, 200)
        self.now[0] += 901  # bloqueio de 900s expira
        self.assertEqual(self.login("admin", SENHA).status_code, 200)

    def test_rate_limit_same_message_for_unknown_user(self):
        for _ in range(5):
            self.login("fantasma", "errada-errada")
        blocked = self.login("fantasma", "errada-errada")
        self.assertEqual(blocked.status_code, 429)
        self.assertIn("Muitas tentativas", blocked.get_json()["error"])

    def test_rate_limit_by_ip_across_usernames(self):
        app = make_app(clock=lambda: self.now[0],
                       LOGIN_RATE_LIMIT_IP_MAX_ATTEMPTS=3)
        client = app.test_client()
        with app.app_context():
            db.create_all()
            store = Store(name="Loja IP")
            db.session.add(store)
            db.session.flush()
            db.session.add(User(
                store_id=store.id, username="admin", name="Admin",
                password_hash=fast_hash(SENHA), role="admin"))
            db.session.commit()
        for username in ("a1", "a2", "a3"):
            client.post("/api/auth/login", json={
                "username": username, "password": "errada"})
        blocked = client.post("/api/auth/login", json={
            "username": "admin", "password": SENHA})
        self.assertEqual(blocked.status_code, 429)
        with app.app_context():
            db.session.remove()
            db.drop_all()

    def test_rate_limiter_window_and_success_reset(self):
        now = [0.0]
        limiter = LoginRateLimiter(max_attempts=3, window_seconds=100,
                                   block_seconds=50,
                                   clock=lambda: now[0])
        limiter.record_failure("k")
        limiter.record_failure("k")
        now[0] += 101  # falhas saem da janela
        self.assertEqual(limiter.record_failure("k"), 0)
        limiter.record_success("k")
        limiter.record_failure("k")
        limiter.record_failure("k")
        self.assertGreater(limiter.record_failure("k"), 0)
        self.assertGreater(limiter.retry_after("k"), 0)
        now[0] += 51
        self.assertEqual(limiter.retry_after("k"), 0)

    # -- gestão admin ------------------------------------------------------
    def test_admin_creates_user_with_temporary_password(self):
        created = self.client.post("/api/admin/users", headers=self.auth(),
                                   json={"username": "caixa2",
                                         "name": "Caixa Dois",
                                         "role": "operador"})
        self.assertEqual(created.status_code, 201)
        temporary = created.get_json()["temporary_password"]
        self.assertRegex(temporary,
                         r"^[A-Za-z2-9]{4}(-[A-Za-z2-9]{4}){3}$")
        self.assertTrue(
            created.get_json()["user"]["must_change_password"])
        listed = self.client.get("/api/admin/users",
                                 headers=self.auth())
        usernames = [u["username"] for u in listed.get_json()["users"]]
        self.assertEqual(usernames, ["admin", "caixa1", "caixa2"])
        self.assertEqual(listed.get_json()["store"]["name"],
                         "Mercado Alfa")
        # Temporária entra, mas limitada até trocar.
        login = self.login("caixa2", temporary)
        self.assertEqual(login.status_code, 200)
        self.assertTrue(login.get_json()["user"]["must_change_password"])

    def test_create_user_validation_and_duplicate(self):
        headers = self.auth()
        for body, status in (
                ({"username": "ab", "name": "X"}, 400),
                ({"username": "com espaco", "name": "X"}, 400),
                ({"username": "valido1", "name": ""}, 400),
                ({"username": "valido1", "name": "X",
                  "role": "gerente"}, 400),
                ({"username": "valido1", "name": "X",
                  "email": "sem-arroba"}, 400),
                ({"username": "caixa1", "name": "Duplicado"}, 409)):
            response = self.client.post("/api/admin/users",
                                        headers=headers, json=body)
            self.assertEqual(response.status_code, status, body)
        # Mesmo username da outra loja pode ser criado nesta.
        created = self.client.post(
            "/api/admin/users", headers=headers,
            json={"username": "admin2", "name": "Segundo Admin",
                  "role": "admin"})
        self.assertEqual(created.status_code, 201)

    def test_user_management_is_admin_only(self):
        operator = self.auth("caixa1")
        self.assertEqual(self.client.get(
            "/api/admin/users", headers=operator).status_code, 403)
        self.assertEqual(self.client.post(
            "/api/admin/users", headers=operator,
            json={"username": "novo1", "name": "Novo"}).status_code, 403)
        self.assertEqual(self.client.patch(
            f"/api/admin/users/{self.operator_a_id}", headers=operator,
            json={"role": "admin"}).status_code, 403)
        self.assertEqual(self.client.post(
            f"/api/admin/users/{self.operator_a_id}/reset-password",
            headers=operator).status_code, 403)
        self.assertEqual(self.client.get(
            "/api/admin/users").status_code, 401)

    def test_user_management_isolated_by_store(self):
        headers_a = self.auth()  # admin Alfa
        # Usuário da Beta é invisível para o admin Alfa: 404 em tudo.
        self.assertEqual(self.client.patch(
            f"/api/admin/users/{self.admin_b_id}", headers=headers_a,
            json={"active": False}).status_code, 404)
        self.assertEqual(self.client.post(
            f"/api/admin/users/{self.admin_b_id}/reset-password",
            headers=headers_a).status_code, 404)
        listed = self.client.get("/api/admin/users",
                                 headers=headers_a).get_json()
        self.assertNotIn(self.admin_b_id,
                         [u["id"] for u in listed["users"]])
        # E o admin Beta segue entrando normalmente.
        self.assertEqual(
            self.login("admin", "outra-senha-456").status_code, 200)

    def test_self_deactivation_and_demotion_blocked(self):
        headers = self.auth()
        deactivated = self.client.patch(
            f"/api/admin/users/{self.admin_a_id}", headers=headers,
            json={"active": False})
        self.assertEqual(deactivated.status_code, 403)
        self.assertEqual(deactivated.get_json()["code"],
                         "SELF_DEACTIVATION")
        demoted = self.client.patch(
            f"/api/admin/users/{self.admin_a_id}", headers=headers,
            json={"role": "operador"})
        self.assertEqual(demoted.status_code, 403)
        self.assertEqual(demoted.get_json()["code"], "SELF_DEMOTION")
        # Editar o próprio nome continua permitido.
        renamed = self.client.patch(
            f"/api/admin/users/{self.admin_a_id}", headers=headers,
            json={"name": "Admin Alfa Novo"})
        self.assertEqual(renamed.status_code, 200)

    def test_last_active_admin_protection(self):
        headers = self.auth()
        # Promove caixa1 a admin: agora há dois admins ativos.
        promoted = self.client.patch(
            f"/api/admin/users/{self.operator_a_id}", headers=headers,
            json={"role": "admin"})
        self.assertEqual(promoted.status_code, 200)
        # Rebaixar o outro admin é permitido (não é o último).
        demoted = self.client.patch(
            f"/api/admin/users/{self.operator_a_id}", headers=headers,
            json={"role": "operador"})
        self.assertEqual(demoted.status_code, 200)
        # Restou um admin ativo (o próprio): não pode se rebaixar
        # nem se desativar — a loja nunca fica sem admin ativo.
        self.assertEqual(self.client.patch(
            f"/api/admin/users/{self.admin_a_id}", headers=headers,
            json={"role": "operador"}).status_code, 403)
        self.assertEqual(self.client.patch(
            f"/api/admin/users/{self.admin_a_id}", headers=headers,
            json={"active": False}).status_code, 403)

    def test_deactivated_user_loses_access_immediately(self):
        operator = self.auth("caixa1")
        self.assertEqual(self.client.get(
            "/api/state", headers=operator).status_code, 200)
        deactivated = self.client.patch(
            f"/api/admin/users/{self.operator_a_id}",
            headers=self.auth(), json={"active": False})
        self.assertEqual(deactivated.status_code, 200)
        # JWT ainda válido, mas o estado vem do banco: acesso cortado.
        self.assertEqual(self.client.get(
            "/api/state", headers=operator).status_code, 401)
        self.assertEqual(self.login("caixa1", SENHA).status_code, 401)
        # Reativar devolve o login.
        self.client.patch(f"/api/admin/users/{self.operator_a_id}",
                          headers=self.auth(), json={"active": True})
        self.assertEqual(self.login("caixa1", SENHA).status_code, 200)

    def test_role_change_takes_effect_immediately(self):
        operator = self.auth("caixa1")
        self.assertEqual(self.client.get(
            "/api/admin/users", headers=operator).status_code, 403)
        self.client.patch(f"/api/admin/users/{self.operator_a_id}",
                          headers=self.auth(), json={"role": "admin"})
        self.assertEqual(self.client.get(
            "/api/admin/users", headers=operator).status_code, 200)

    # -- troca obrigatória / redefinição -----------------------------------
    def test_must_change_blocks_routes_until_password_changed(self):
        created = self.client.post(
            "/api/admin/users", headers=self.auth(),
            json={"username": "caixa9", "name": "Caixa Nove"})
        temporary = created.get_json()["temporary_password"]
        headers = self.auth("caixa9", temporary)
        # Bloqueado: estado, sync, CRUD e gestão.
        for method, path in (("get", "/api/state"),
                             ("get", "/api/products"),
                             ("get", "/api/admin/users")):
            response = getattr(self.client, method)(path,
                                                    headers=headers)
            self.assertEqual(response.status_code, 403, path)
            self.assertEqual(response.get_json()["code"],
                             "MUST_CHANGE_PASSWORD")
        sync = self.client.put("/api/sync/snapshot", headers=headers,
                               json={"state": {}, "version": 0})
        self.assertEqual(sync.status_code, 403)
        # Liberado: me + troca de senha (com validações).
        self.assertEqual(self.client.get(
            "/api/auth/me", headers=headers).status_code, 200)
        wrong = self.client.post(
            "/api/auth/change-password", headers=headers, json={
                "current_password": "errada-errada",
                "new_password": "nova-senha-12345"})
        self.assertEqual(wrong.status_code, 401)
        short = self.client.post(
            "/api/auth/change-password", headers=headers, json={
                "current_password": temporary,
                "new_password": "curta"})
        self.assertEqual(short.status_code, 400)
        same = self.client.post(
            "/api/auth/change-password", headers=headers, json={
                "current_password": temporary,
                "new_password": temporary})
        self.assertEqual(same.status_code, 400)
        changed = self.client.post(
            "/api/auth/change-password", headers=headers, json={
                "current_password": temporary,
                "new_password": "nova-senha-12345"})
        self.assertEqual(changed.status_code, 200)
        self.assertFalse(
            changed.get_json()["user"]["must_change_password"])
        # Liberado de verdade, inclusive sync de quem trocou.
        self.assertEqual(self.client.get(
            "/api/state", headers=headers).status_code, 200)
        # Temporária não entra mais; a nova entra sem pendência.
        self.assertEqual(self.login("caixa9", temporary).status_code,
                         401)
        relogin = self.login("caixa9", "nova-senha-12345")
        self.assertEqual(relogin.status_code, 200)
        self.assertFalse(
            relogin.get_json()["user"]["must_change_password"])

    def test_reset_password_forces_change_and_suspends_session(self):
        operator = self.auth("caixa1")
        reset = self.client.post(
            f"/api/admin/users/{self.operator_a_id}/reset-password",
            headers=self.auth())
        self.assertEqual(reset.status_code, 200)
        temporary = reset.get_json()["temporary_password"]
        # Sessão antiga fica limitada à troca; senha antiga não entra.
        blocked = self.client.get("/api/state", headers=operator)
        self.assertEqual(blocked.status_code, 403)
        self.assertEqual(self.login("caixa1", SENHA).status_code, 401)
        headers = self.auth("caixa1", temporary)
        changed = self.client.post(
            "/api/auth/change-password", headers=headers, json={
                "current_password": temporary,
                "new_password": "senha-do-caixa-99"})
        self.assertEqual(changed.status_code, 200)
        self.assertEqual(self.client.get(
            "/api/state", headers=headers).status_code, 200)

    def test_admin_cannot_reset_own_password_via_management(self):
        response = self.client.post(
            f"/api/admin/users/{self.admin_a_id}/reset-password",
            headers=self.auth())
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.get_json()["code"], "SELF_RESET")

    def test_change_own_password_voluntary(self):
        headers = self.auth("caixa1")
        wrong = self.client.post(
            "/api/auth/change-password", headers=headers, json={
                "current_password": "errada-errada",
                "new_password": "outra-senha-123"})
        self.assertEqual(wrong.status_code, 401)
        changed = self.client.post(
            "/api/auth/change-password", headers=headers, json={
                "current_password": SENHA,
                "new_password": "outra-senha-123"})
        self.assertEqual(changed.status_code, 200)
        self.assertEqual(self.login("caixa1", SENHA).status_code, 401)
        self.assertEqual(
            self.login("caixa1", "outra-senha-123").status_code, 200)

    def test_reset_unlocks_user_locked_by_backup_restore(self):
        """Fluxo pós-restore: placeholder -> admin redefine ->
        temporária -> troca obrigatória no login -> acesso."""
        from backend.backup import RESTORED_PASSWORD_PLACEHOLDER
        with self.app.app_context():
            operator = db.session.get(User, self.operator_a_id)
            operator.password_hash = RESTORED_PASSWORD_PLACEHOLDER
            operator.must_change_password = True
            db.session.commit()
        self.assertEqual(self.login("caixa1", SENHA).status_code, 401)
        listed = self.client.get("/api/admin/users",
                                 headers=self.auth()).get_json()
        locked = [u for u in listed["users"]
                  if u["username"] == "caixa1"][0]
        self.assertTrue(locked["password_locked"])
        reset = self.client.post(
            f"/api/admin/users/{self.operator_a_id}/reset-password",
            headers=self.auth())
        temporary = reset.get_json()["temporary_password"]
        headers = self.auth("caixa1", temporary)
        self.assertEqual(self.client.get(
            "/api/state", headers=headers).status_code, 403)
        changed = self.client.post(
            "/api/auth/change-password", headers=headers, json={
                "current_password": temporary,
                "new_password": "senha-restaurada-1"})
        self.assertEqual(changed.status_code, 200)
        self.assertEqual(self.client.get(
            "/api/state", headers=headers).status_code, 200)

    def test_full_restore_then_cli_reset_unlocks_sole_admin(self):
        """Restore real (Etapa 2) trava todos; CLI reset-password
        destrava o admin, que então redefine o operador pela tela."""
        from backend.backup import (build_backup_document,
                                    restore_backup_document)
        with self.app.app_context():
            document = build_backup_document(self.store_a_id)
            report = restore_backup_document(
                document, self.store_a_id, dry_run=False)
            db.session.commit()
            self.assertEqual(report["users_password_reset_required"], 2)
            admin = db.session.get(User, self.admin_a_id)
            self.assertTrue(admin.must_change_password)
        self.assertEqual(self.login("admin", SENHA).status_code, 401)
        runner = self.app.test_cli_runner()
        result = runner.invoke(args=[
            "reset-password", "--store", "Mercado Alfa",
            "--username", "admin"])
        self.assertEqual(result.exit_code, 0, result.output)
        match = re.search(r"obrigatória no primeiro login\): (\S+)",
                          result.output)
        self.assertIsNotNone(match, result.output)
        temporary = match.group(1)
        headers = self.auth("admin", temporary, store="Mercado Alfa")
        changed = self.client.post(
            "/api/auth/change-password", headers=headers, json={
                "current_password": temporary,
                "new_password": "senha-admin-nova-1"})
        self.assertEqual(changed.status_code, 200)
        # Admin destravado redefine o operador restaurado.
        reset = self.client.post(
            f"/api/admin/users/{self.operator_a_id}/reset-password",
            headers=headers)
        self.assertEqual(reset.status_code, 200)

    # -- CLI -----------------------------------------------------------------
    def test_cli_create_user_requires_store_when_multiple(self):
        runner = self.app.test_cli_runner()
        ambiguous = runner.invoke(args=[
            "create-user", "--username", "novo1", "--name", "Novo",
            "--temporary-password"])
        self.assertNotEqual(ambiguous.exit_code, 0)
        created = runner.invoke(args=[
            "create-user", "--store", "Mercado Beta",
            "--username", "admin", "--name", "Outro Admin Beta",
            "--temporary-password"])
        # admin já existe na Beta: duplicado na loja certa.
        self.assertNotEqual(created.exit_code, 0)
        created = runner.invoke(args=[
            "create-user", "--store", "Mercado Beta",
            "--username", "caixa1", "--name", "Caixa Beta",
            "--email", "", "--role", "operador",
            "--temporary-password"])
        self.assertEqual(created.exit_code, 0, created.output)
        match = re.search(r"obrigatória no primeiro login\): (\S+)",
                          created.output)
        temporary = match.group(1)
        # caixa1 existe nas duas lojas; temporária entra na Beta.
        login = self.login("caixa1", temporary)
        self.assertEqual(login.status_code, 200)
        self.assertEqual(login.get_json()["user"]["store_id"],
                         self.store_b_id)
        self.assertTrue(login.get_json()["user"]["must_change_password"])

    def test_cli_create_store_with_duplicate_admin_username(self):
        runner = self.app.test_cli_runner()
        with patch("getpass.getpass", return_value="senha-gama-1234"):
            result = runner.invoke(args=[
                "create-store", "--name", "Mercado Gama",
                "--city", "Franca", "--username", "admin",
                "--admin-name", "Admin Gama", "--email", ""])
        self.assertEqual(result.exit_code, 0, result.output)
        login = self.login("admin", "senha-gama-1234")
        self.assertEqual(login.status_code, 200)
        self.assertEqual(login.get_json()["user"]["store_name"],
                         "Mercado Gama")

    # -- utilidades ----------------------------------------------------------
    def test_temporary_password_format_and_username_rules(self):
        for _ in range(20):
            temporary = generate_temporary_password()
            self.assertRegex(temporary,
                             r"^[A-Za-z2-9]{4}(-[A-Za-z2-9]{4}){3}$")
            self.assertGreaterEqual(len(temporary), 12)
        self.assertIsNone(validate_username("caixa.1"))
        self.assertIsNotNone(validate_username("Caixa1"))
        self.assertIsNotNone(validate_username("-caixa"))


class Migration0006TestCase(unittest.TestCase):
    def test_upgrade_from_pre_migration_schema_is_idempotent(self):
        import importlib.util
        import pathlib

        import sqlalchemy as sa
        from alembic.migration import MigrationContext
        from alembic.operations import Operations

        path = (pathlib.Path(__file__).resolve().parents[2]
                / "migrations" / "versions" / "0006_users_mvp.py")
        spec = importlib.util.spec_from_file_location(
            "migration_0006", path)
        migration = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(migration)

        engine = sa.create_engine("sqlite://")
        with engine.begin() as conn:
            conn.execute(sa.text(
                "CREATE TABLE stores (id VARCHAR(36) PRIMARY KEY, "
                "name VARCHAR(160) NOT NULL)"))
            # Schema de users pré-0006 (Etapas 1-3).
            conn.execute(sa.text(
                "CREATE TABLE users (id VARCHAR(36) PRIMARY KEY, "
                "store_id VARCHAR(36) NOT NULL, "
                "username VARCHAR(80) NOT NULL, "
                "name VARCHAR(160) NOT NULL, email VARCHAR(254), "
                "password_hash VARCHAR(256) NOT NULL, "
                "role VARCHAR(20) NOT NULL, "
                "active BOOLEAN NOT NULL, "
                "created_at DATETIME NOT NULL)"))
            conn.execute(sa.text(
                "INSERT INTO stores VALUES ('loja1', 'Mercado')"))
            conn.execute(sa.text(
                "INSERT INTO users VALUES "
                "('u1', 'loja1', 'admin', 'Admin', NULL, "
                "'!backup-restore-reset-required', 'admin', 1, "
                "'2026-01-01 00:00:00'), "
                "('u2', 'loja1', 'caixa', 'Caixa', NULL, "
                "'hash-normal', 'operador', 1, "
                "'2026-01-01 00:00:00')"))
            context = MigrationContext.configure(conn)
            with Operations.context(context):
                migration.upgrade()
                migration.upgrade()  # idempotente: segunda vez é no-op
            columns = {c["name"] for c in
                       sa.inspect(conn).get_columns("users")}
            self.assertIn("must_change_password", columns)
            self.assertIn("last_login", columns)
            rows = conn.execute(sa.text(
                "SELECT username, must_change_password, last_login "
                "FROM users ORDER BY username")).fetchall()
            # Travado por restore nasce marcado; normal, não.
            self.assertEqual(rows[0][0], "admin")
            self.assertTrue(rows[0][1])
            self.assertIsNone(rows[0][2])
            self.assertFalse(rows[1][1])
            with Operations.context(context):
                migration.downgrade()
            columns = {c["name"] for c in
                       sa.inspect(conn).get_columns("users")}
            self.assertNotIn("must_change_password", columns)
            self.assertNotIn("last_login", columns)


if __name__ == "__main__":
    unittest.main()
