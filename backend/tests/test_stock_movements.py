"""Tests for the append-only, tenant-scoped stock movement ledger."""
import unittest
from werkzeug.security import generate_password_hash

from backend import create_app, db
from backend.models import Product, StockMovement, Store, User


class StockMovementsTestCase(unittest.TestCase):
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
            store = Store(name="Loja A")
            other = Store(name="Loja B")
            db.session.add_all([store, other])
            db.session.flush()
            self.store_id, self.other_store_id = store.id, other.id
            self.admin_id = "admin-a"
            db.session.add_all([
                User(id=self.admin_id, store_id=store.id, username="admin-a",
                     name="Admin A", password_hash=generate_password_hash("senha-de-teste"),
                     role="admin"),
                User(id="admin-b", store_id=other.id, username="admin-b",
                     name="Admin B", password_hash=generate_password_hash("senha-de-teste"),
                     role="admin"),
                Product(id="product-a", external_id="produto-1", store_id=store.id,
                        nome="Arroz", qtd=10),
                Product(id="product-b", external_id="produto-1", store_id=other.id,
                        nome="Arroz de outra loja", qtd=50),
            ])
            db.session.commit()
        self.headers = {"Authorization": f"Bearer {self._token('admin-a')}"}
        self.other_headers = {"Authorization": f"Bearer {self._token('admin-b')}"}

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()

    def _token(self, username):
        response = self.client.post("/api/auth/login", json={
            "username": username, "password": "senha-de-teste"})
        self.assertEqual(response.status_code, 200, response.get_json())
        return response.get_json()["access_token"]

    def _payload(self, **overrides):
        body = {
            "id": "movement-001", "productId": "produto-1",
            "productName": "Arroz", "type": "entrada", "quantity": 2.5,
            "reason": "Reposição", "oldStock": 10, "newStock": 12.5,
            "date": "2026-12-27T10:00:00Z",
        }
        body.update(overrides)
        return body

    def test_create_is_append_only_and_does_not_change_product_balance(self):
        response = self.client.post("/api/stock-movements",
                                    headers=self.headers, json=self._payload())
        self.assertEqual(response.status_code, 201, response.get_json())
        with self.app.app_context():
            self.assertEqual(StockMovement.query.count(), 1)
            product = Product.query.filter_by(store_id=self.store_id).one()
            self.assertEqual(float(product.qtd), 10.0)

    def test_repeated_id_is_idempotent(self):
        first = self.client.post("/api/stock-movements",
                                 headers=self.headers, json=self._payload())
        second = self.client.post("/api/stock-movements",
                                  headers=self.headers, json=self._payload())
        self.assertEqual(first.status_code, 201)
        self.assertEqual(second.status_code, 200)
        with self.app.app_context():
            self.assertEqual(StockMovement.query.count(), 1)

    def test_same_id_with_different_payload_is_conflict(self):
        first = self.client.post(
            "/api/stock-movements", headers=self.headers, json=self._payload())
        changed = self.client.post(
            "/api/stock-movements", headers=self.headers,
            json=self._payload(quantity=9))
        self.assertEqual(first.status_code, 201)
        self.assertEqual(changed.status_code, 409)
        self.assertEqual(changed.get_json()["code"], "IDEMPOTENCY_CONFLICT")
        with self.app.app_context():
            self.assertEqual(StockMovement.query.count(), 1)

    def test_new_product_snapshot_is_committed_before_ledger_acceptance(self):
        snapshot = {
            "products": [{
                "id": "product-created-offline",
                "nome": "Produto criado offline",
                "preco": 12.5,
                "cost": 7.0,
                "qtd": 4,
                "code": "OFFLINE-001",
            }],
        }
        synced = self.client.put(
            "/api/sync/snapshot", headers=self.headers,
            json={"state": snapshot, "version": 0})
        self.assertEqual(synced.status_code, 200, synced.get_json())
        self.assertEqual(synced.get_json()["relational"]["products"], 1)

        movement = self.client.post(
            "/api/stock-movements", headers=self.headers,
            json={
                "id": "movement-after-snapshot",
                "productId": "product-created-offline",
                "type": "entrada",
                "quantity": 2,
                "oldStock": 4,
                "newStock": 6,
            })
        self.assertEqual(movement.status_code, 201, movement.get_json())
        with self.app.app_context():
            product = Product.query.filter_by(
                store_id=self.store_id,
                external_id="product-created-offline").one()
            self.assertEqual(float(product.qtd), 4.0)
            self.assertEqual(StockMovement.query.count(), 1)

    def test_other_tenant_cannot_read_or_reuse_movement_id(self):
        created = self.client.post("/api/stock-movements",
                                   headers=self.headers, json=self._payload())
        self.assertEqual(created.status_code, 201)
        listed = self.client.get("/api/stock-movements",
                                 headers=self.other_headers)
        self.assertEqual(listed.status_code, 200)
        self.assertEqual(listed.get_json()["total"], 0)
        conflict = self.client.post("/api/stock-movements",
                                    headers=self.other_headers,
                                    json=self._payload())
        self.assertEqual(conflict.status_code, 409)

    def test_product_must_belong_to_authenticated_store(self):
        response = self.client.post(
            "/api/stock-movements", headers=self.headers,
            json=self._payload(productId="produto-inexistente"))
        self.assertEqual(response.status_code, 404)

    def test_validation_and_authentication(self):
        self.assertEqual(self.client.post(
            "/api/stock-movements", json=self._payload()).status_code, 401)
        bad_qty = self.client.post(
            "/api/stock-movements", headers=self.headers,
            json=self._payload(quantity=-1))
        self.assertEqual(bad_qty.status_code, 400)
        bad_type = self.client.post(
            "/api/stock-movements", headers=self.headers,
            json=self._payload(type="hack"))
        self.assertEqual(bad_type.status_code, 400)

    def test_list_is_paginated_and_returns_newest_first(self):
        for idx, date in enumerate(("2026-12-26T10:00:00Z",
                                    "2026-12-27T10:00:00Z")):
            response = self.client.post(
                "/api/stock-movements", headers=self.headers,
                json=self._payload(id=f"movement-{idx}", date=date))
            self.assertEqual(response.status_code, 201, response.get_json())
        response = self.client.get(
            "/api/stock-movements?limit=1&offset=0",
            headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["total"], 2)
        self.assertEqual(response.get_json()["items"][0]["id"], "movement-1")


