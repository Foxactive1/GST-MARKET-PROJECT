"""Testes das correções de sincronização (análise 2026-12-16, §7 itens 4, 5, 7).

Cobrem: 409 de versão do PUT /api/sync/snapshot (a rota é PUT; não há POST),
reenvio idempotente e com alteração, validação 400/409 identificando
seção/registro/campo em vez de 500 genérico, PUT /api/state descontinuado
(410) e a identidade por loja da Etapa 3 (o mesmo id local em duas
lojas sincroniza nas duas; antes colidia na PK global com 500).

SQLite em memória, dados sintéticos, nenhum banco real.
"""
import unittest

from werkzeug.security import generate_password_hash

from backend import create_app, db
from backend.models import (
    Client, FidelityConfig, Product, Sale, SaleItem, Store, StoreState,
    StoreStateHistory, Supplier, User,
)


class SyncFixesTestCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app({
            "TESTING": True,
            "SECRET_KEY": "test-secret-for-gst-market-tests-32-bytes",
            "JWT_SECRET_KEY": "test-jwt-secret-for-gst-market-tests-32-bytes",
            "SQLALCHEMY_DATABASE_URI": "sqlite://",
        })
        self.client = self.app.test_client()
        with self.app.app_context():
            db.create_all()
            store = Store(name="Mercado de Teste")
            db.session.add(store)
            db.session.flush()
            self.store_id = store.id
            db.session.add(User(
                store_id=store.id, username="admin", name="Admin",
                password_hash=generate_password_hash("senha-de-teste"),
                role="admin"))
            db.session.commit()
        self.headers = {"Authorization": f"Bearer {self._token('admin')}"}

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()

    def _token(self, username):
        response = self.client.post("/api/auth/login", json={
            "username": username, "password": "senha-de-teste"})
        self.assertEqual(response.status_code, 200, response.get_json())
        return response.get_json()["access_token"]

    def _sync(self, state, version, headers=None):
        return self.client.put(
            "/api/sync/snapshot", headers=headers or self.headers,
            json={"state": state, "version": version})

    def _version(self):
        with self.app.app_context():
            row = StoreState.query.filter_by(store_id=self.store_id).first()
            return row.version if row else 0

    # -- (a) conflito de versão do snapshot -------------------------------
    def test_snapshot_stale_version_returns_409_with_remote_state(self):
        snapshot = {"clients": [{"id": "cli-1", "nome": "Ana",
                                 "points": 10}]}
        first = self._sync(snapshot, 0)
        self.assertEqual(first.status_code, 200, first.get_json())
        self.assertEqual(first.get_json()["version"], 1)

        stale = self._sync({"clients": []}, 0)
        self.assertEqual(stale.status_code, 409)
        body = stale.get_json()
        self.assertEqual(body["code"], "VERSION_CONFLICT")
        self.assertEqual(body["version"], 1)
        # Estado remoto inteiro vai na resposta para resolução do conflito.
        self.assertEqual(body["state"]["clients"][0]["nome"], "Ana")
        # Nada foi aplicado nem histórico gravado pelo sync recusado.
        self.assertEqual(self._version(), 1)
        with self.app.app_context():
            self.assertEqual(Client.query.count(), 1)
            self.assertEqual(StoreStateHistory.query.count(), 1)

    # -- (b) idempotência e reenvio com alteração -------------------------
    def test_snapshot_resend_is_idempotent_and_applies_field_changes(self):
        snapshot = {
            "suppliers": [{"id": "sup-1", "nome": "Fornecedor",
                           "cnpj": "12345678000199"}],
            "clients": [{"id": "cli-1", "nome": "Ana", "cpf": "12345678901",
                         "fid": "FID-1", "points": 10}],
            "products": [{"id": "prod-1", "nome": "Arroz", "code": "7891",
                          "preco": 10.0, "qtd": 5, "supplierId": "sup-1"}],
            "sales": [{"id": "sale-1", "total": 10.0, "items": [
                {"productId": "prod-1", "nome": "Arroz", "qty": 1,
                 "preco": 10.0, "subtotal": 10.0}]}],
        }
        self.assertEqual(self._sync(snapshot, 0).status_code, 200)
        second = self._sync(snapshot, 1)
        self.assertEqual(second.status_code, 200, second.get_json())
        with self.app.app_context():
            counts = (Supplier.query.count(), Client.query.count(),
                      Product.query.count(), Sale.query.count(),
                      SaleItem.query.count())
        self.assertEqual(counts, (1, 1, 1, 1, 1))

        changed = {
            **snapshot,
            "clients": [{**snapshot["clients"][0], "points": 42}],
            "products": [{**snapshot["products"][0], "qtd": 3,
                          "preco": 11.5}],
        }
        third = self._sync(changed, 2)
        self.assertEqual(third.status_code, 200, third.get_json())
        with self.app.app_context():
            self.assertEqual(Client.query.count(), 1)
            self.assertEqual(Client.query.one().points, 42)
            product = Product.query.one()
            self.assertEqual(float(product.qtd), 3.0)
            self.assertEqual(float(product.preco), 11.5)

    # -- (c) validação identificável --------------------------------------
    def test_invalid_points_returns_400_identifying_record_and_field(self):
        response = self._sync(
            {"clients": [{"id": "cli-1", "nome": "Ana",
                          "points": "abc"}]}, 0)
        self.assertEqual(response.status_code, 400)
        body = response.get_json()
        self.assertEqual(body["section"], "clients")
        self.assertEqual(body["record_id"], "cli-1")
        self.assertEqual(body["field"], "points")
        # Rollback total: nada persistiu, versão não avançou.
        self.assertEqual(self._version(), 0)
        with self.app.app_context():
            self.assertEqual(Client.query.count(), 0)
            self.assertEqual(StoreStateHistory.query.count(), 0)

    def test_string_false_is_interpreted_as_false_not_true(self):
        response = self._sync({
            "suppliers": [{"id": "sup-1", "nome": "Fornecedor",
                           "active": "false"}],
            "clients": [{"id": "cli-1", "nome": "Ana", "active": "false"}],
            "products": [{"id": "prod-1", "nome": "Arroz", "preco": 1,
                          "qtd": 1, "active": "false"}],
            "fidelity": {"enabled": "false", "birthdayBonus": "true"},
        }, 0)
        self.assertEqual(response.status_code, 200, response.get_json())
        with self.app.app_context():
            self.assertFalse(Supplier.query.one().active)
            self.assertFalse(Client.query.one().active)
            self.assertFalse(Product.query.one().active)
            config = FidelityConfig.query.one()
            self.assertFalse(config.enabled)
            self.assertTrue(config.birthday_bonus)

    def test_invalid_boolean_returns_400_identifying_field(self):
        response = self._sync(
            {"clients": [{"id": "cli-1", "nome": "Ana",
                          "active": "talvez"}]}, 0)
        self.assertEqual(response.status_code, 400)
        body = response.get_json()
        self.assertEqual((body["section"], body["record_id"],
                          body["field"]),
                         ("clients", "cli-1", "active"))

    def test_id_longer_than_pk_returns_400_identifying_section(self):
        long_id = "x" * 37  # PK String(36) de suppliers/clients/products
        for section, record in (
                ("suppliers", {"id": long_id, "nome": "Fornecedor"}),
                ("clients", {"id": long_id, "nome": "Ana"}),
                ("products", {"id": long_id, "nome": "Arroz", "preco": 1})):
            with self.subTest(section=section):
                response = self._sync({section: [record]}, 0)
                self.assertEqual(response.status_code, 400)
                body = response.get_json()
                self.assertEqual(body["section"], section)
                self.assertEqual(body["record_id"], long_id)
                self.assertEqual(body["field"], "id")
        self.assertEqual(self._version(), 0)

    def test_duplicate_unique_values_return_409_identifying_field(self):
        cases = [
            ("clients", "cpf", {"clients": [
                {"id": "cli-1", "nome": "Ana", "cpf": "12345678901"},
                {"id": "cli-2", "nome": "Bia", "cpf": "12345678901"}]}),
            ("clients", "fid", {"clients": [
                {"id": "cli-1", "nome": "Ana", "fid": "FID-1"},
                {"id": "cli-2", "nome": "Bia", "fid": "FID-1"}]}),
            ("suppliers", "cnpj", {"suppliers": [
                {"id": "sup-1", "nome": "Um", "cnpj": "12345678000199"},
                {"id": "sup-2", "nome": "Dois", "cnpj": "12345678000199"}]}),
            ("pedidos", "numero", {"pedidos": [
                {"id": "ped-1", "numero": "PC-2026-0001", "itens": []},
                {"id": "ped-2", "numero": "PC-2026-0001", "itens": []}]}),
        ]
        for section, field, state in cases:
            with self.subTest(section=section, field=field):
                response = self._sync(state, 0)
                self.assertEqual(response.status_code, 409,
                                 response.get_json())
                body = response.get_json()
                self.assertEqual(body["code"], "DUPLICATE_UNIQUE_VALUE")
                self.assertEqual(body["section"], section)
                self.assertEqual(body["field"], field)
                self.assertIn("record_id", body)
        # Rollback total em todos os casos.
        self.assertEqual(self._version(), 0)
        with self.app.app_context():
            self.assertEqual(Client.query.count(), 0)
            self.assertEqual(Supplier.query.count(), 0)

    def test_duplicate_against_existing_row_returns_409(self):
        self.assertEqual(self._sync({"clients": [
            {"id": "cli-1", "nome": "Ana", "cpf": "12345678901"}]},
            0).status_code, 200)
        response = self._sync({"clients": [
            {"id": "cli-2", "nome": "Bia", "cpf": "12345678901"}]}, 1)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.get_json()["record_id"], "cli-2")
        self.assertEqual(self._version(), 1)

    def test_decimal_overflow_and_negative_price_return_400(self):
        overflow = self._sync({"products": [
            {"id": "prod-1", "nome": "Arroz", "preco": 10 ** 12}]}, 0)
        self.assertEqual(overflow.status_code, 400)
        body = overflow.get_json()
        self.assertEqual((body["section"], body["record_id"],
                          body["field"]),
                         ("products", "prod-1", "preco"))

        negative = self._sync({"products": [
            {"id": "prod-1", "nome": "Arroz", "preco": -1}]}, 0)
        self.assertEqual(negative.status_code, 400)
        self.assertEqual(negative.get_json()["field"], "preco")

        negative_points = self._sync({"clients": [
            {"id": "cli-1", "nome": "Ana", "points": -5}]}, 0)
        self.assertEqual(negative_points.status_code, 400)
        self.assertEqual(negative_points.get_json()["field"], "points")
        self.assertEqual(self._version(), 0)

    def test_unguarded_int_fields_return_400_not_500(self):
        fidelity = self._sync(
            {"fidelity": {"discountPoints": "abc"}}, 0)
        self.assertEqual(fidelity.status_code, 400)
        body = fidelity.get_json()
        self.assertEqual((body["section"], body["field"]),
                         ("fidelity", "discountPoints"))

        cashier = self._sync(
            {"pdvSession": {"id": "sess-1", "salesCount": "abc"}}, 0)
        self.assertEqual(cashier.status_code, 400)
        body = cashier.get_json()
        self.assertEqual((body["section"], body["record_id"],
                          body["field"]),
                         ("pdvSession", "sess-1", "salesCount"))

    def test_long_key_string_returns_400_instead_of_truncating(self):
        response = self._sync({"clients": [
            {"id": "cli-1", "nome": "Ana", "cpf": "1" * 21}]}, 0)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json()["field"], "cpf")

    def test_late_failure_rolls_back_everything_including_history(self):
        # Seções válidas antes, erro na última (priceHistory): rollback de
        # relacional, payload, versão e histórico.
        response = self._sync({
            "clients": [{"id": "cli-1", "nome": "Ana"}],
            "products": [{"id": "prod-1", "nome": "Arroz", "preco": 1}],
            "priceHistory": [{"productName": "Arroz", "price": -1}],
        }, 0)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json()["section"], "priceHistory")
        self.assertEqual(self._version(), 0)
        with self.app.app_context():
            self.assertEqual(Client.query.count(), 0)
            self.assertEqual(Product.query.count(), 0)
            self.assertEqual(StoreStateHistory.query.count(), 0)

    # -- (d) PUT /api/state descontinuado ---------------------------------
    def test_put_state_is_gone_and_get_state_stays_intact(self):
        self.assertEqual(self._sync(
            {"clients": [{"id": "cli-1", "nome": "Ana"}]}, 0).status_code,
            200)

        put = self.client.put("/api/state", headers=self.headers, json={
            "state": {"clients": []}, "version": 1})
        self.assertEqual(put.status_code, 410)
        body = put.get_json()
        self.assertEqual(body["code"], "STATE_PUT_DEPRECATED")
        self.assertEqual(body["replacement"], "/api/sync/snapshot")
        self.assertIn("/api/sync/snapshot", body["error"])

        # Sem autenticação continua 401, como antes da deprecação.
        self.assertEqual(self.client.put(
            "/api/state", json={"state": {}, "version": 1}).status_code, 401)

        # GET intacto e estado/versão inalterados pelo PUT recusado.
        got = self.client.get("/api/state", headers=self.headers)
        self.assertEqual(got.status_code, 200)
        self.assertEqual(got.get_json()["version"], 1)
        self.assertEqual(got.get_json()["state"]["clients"][0]["nome"],
                         "Ana")

    # -- (e) multi-loja: colisão de PK documentada ------------------------
    def _second_store_headers(self):
        with self.app.app_context():
            other = Store(name="Outra Loja")
            db.session.add(other)
            db.session.flush()
            other_id = other.id
            db.session.add(User(
                store_id=other.id, username="admin-outro", name="Outro",
                password_hash=generate_password_hash("senha-de-teste"),
                role="admin"))
            db.session.commit()
        return other_id, {"Authorization":
                          f"Bearer {self._token('admin-outro')}"}

    def test_same_local_id_in_two_stores_syncs_in_both(self):
        """Etapa 3: identidade por loja (external_id único por loja).

        Antes, o id local ia direto na PK global e a segunda loja
        recebia 500 com rollback. Agora as duas sincronizam: a
        primeira mantém id interno = id local; a segunda ganha UUID
        interno e o id local vive em external_id.
        """
        product = {"products": [{"id": "prod-1", "nome": "Arroz",
                                 "code": "7891", "preco": 10, "qtd": 1}]}
        self.assertEqual(self._sync(product, 0).status_code, 200)

        other_id, other_headers = self._second_store_headers()
        response = self._sync(product, 0, headers=other_headers)
        self.assertEqual(response.status_code, 200, response.get_json())
        with self.app.app_context():
            rows = Product.query.order_by(Product.store_id).all()
            self.assertEqual(len(rows), 2)
            self.assertEqual({r.external_id for r in rows}, {"prod-1"})
            self.assertEqual({r.store_id for r in rows},
                             {self.store_id, other_id})
            # PKs internas distintas; nenhuma loja vazou para a outra.
            self.assertEqual(len({r.id for r in rows}), 2)

    def test_same_code_and_cpf_in_different_stores_are_allowed(self):
        # Unicidades são (store_id, valor): com ids locais distintos, o
        # mesmo código de barras/CPF em outra loja sincroniza normalmente.
        self.assertEqual(self._sync({
            "clients": [{"id": "cli-loja1", "nome": "Ana",
                         "cpf": "12345678901"}],
            "products": [{"id": "prod-loja1", "nome": "Arroz",
                          "code": "7891", "preco": 10, "qtd": 1}],
        }, 0).status_code, 200)

        _, other_headers = self._second_store_headers()
        response = self._sync({
            "clients": [{"id": "cli-loja2", "nome": "Ana",
                         "cpf": "12345678901"}],
            "products": [{"id": "prod-loja2", "nome": "Arroz",
                          "code": "7891", "preco": 10, "qtd": 1}],
        }, 0, headers=other_headers)
        self.assertEqual(response.status_code, 200, response.get_json())


if __name__ == "__main__":
    unittest.main()
