import json
import os
import unittest
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

from werkzeug.security import generate_password_hash

from backend import create_app, db
from backend.models import Store, User


class ApiTestCase(unittest.TestCase):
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
            db.session.add(User(
                store_id=store.id,
                username="admin",
                name="Admin",
                password_hash=generate_password_hash("senha-de-teste"),
                role="admin",
            ))
            db.session.commit()

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()

    def _token(self):
        response = self.client.post("/api/auth/login", json={
            "username": "admin", "password": "senha-de-teste"
        })
        self.assertEqual(response.status_code, 200)
        return response.get_json()["access_token"]

    def test_production_requires_database_configuration(self):
        with patch.dict(os.environ, {"APP_ENV": "production"}, clear=True):
            with self.assertRaisesRegex(RuntimeError, "DATABASE_URL"):
                create_app()

    def test_health_checks_database(self):
        response = self.client.get("/api/health")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["database"], "connected")

    def test_login_rejects_wrong_password(self):
        response = self.client.post("/api/auth/login", json={
            "username": "admin", "password": "errada"
        })
        self.assertEqual(response.status_code, 401)

    def test_price_search_requires_authentication(self):
        response = self.client.get("/api/price-search?q=arroz")
        self.assertEqual(response.status_code, 401)

    def test_price_search_is_restricted_to_admin_role(self):
        with self.app.app_context():
            store = Store.query.first()
            db.session.add(User(
                store_id=store.id,
                username="operador",
                name="Operador",
                password_hash=generate_password_hash("senha-de-teste"),
                role="operador",
            ))
            db.session.commit()

        response = self.client.post("/api/auth/login", json={
            "username": "operador", "password": "senha-de-teste"
        })
        token = response.get_json()["access_token"]
        denied = self.client.get(
            "/api/price-search?q=arroz",
            headers={"Authorization": f"Bearer {token}"},
        )
        self.assertEqual(denied.status_code, 403)

    def test_price_search_normalizes_marketplace_results(self):
        token = self._token()
        upstream = MagicMock()
        upstream.__enter__.return_value.read.return_value = json.dumps({
            "results": [
                {
                    "id": "MLB123",
                    "title": "Arroz 5kg",
                    "price": 24.9,
                    "seller": {"id": 42},
                    "permalink": "https://produto.mercadolivre.com.br/MLB123",
                    "thumbnail": "https://img.example/arroz.jpg",
                    "currency_id": "BRL",
                },
                {"title": "Produto sem preço", "price": None},
            ]
        }).encode("utf-8")

        with patch("backend.urlopen", return_value=upstream) as mocked:
            response = self.client.get(
                "/api/price-search?q=arroz%205kg",
                headers={"Authorization": f"Bearer {token}"},
            )

        self.assertEqual(response.status_code, 200)
        result = response.get_json()
        self.assertEqual(result["provider"], "Mercado Livre")
        self.assertEqual(len(result["results"]), 1)
        self.assertEqual(result["results"][0]["title"], "Arroz 5kg")
        self.assertEqual(result["results"][0]["seller"]["nickname"], "Vendedor 42")
        self.assertIn("sites/MLB/search", mocked.call_args.args[0].full_url)
        self.assertNotIn("Authorization", mocked.call_args.args[0].headers)

    def test_public_price_search_does_not_depend_on_oauth_token(self):
        token = self._token()
        upstream = MagicMock()
        upstream.__enter__.return_value.read.return_value = json.dumps({"results": []}).encode("utf-8")
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MERCADOLIBRE_ACCESS_TOKEN", None)
            with patch("backend.urlopen", return_value=upstream) as mocked:
                response = self.client.get(
                    "/api/price-search?q=cafe",
                    headers={"Authorization": f"Bearer {token}"},
                )
        self.assertEqual(response.status_code, 200)
        request_headers = {k.lower(): v for k, v in mocked.call_args.args[0].headers.items()}
        self.assertNotIn("authorization", request_headers)

    def test_price_search_preserves_upstream_403_diagnostics_without_exposing_token(self):
        from io import BytesIO
        from urllib.error import HTTPError

        token = self._token()
        upstream_body = json.dumps({
            "message": "At least one policy returned UNAUTHORIZED.",
            "blocked_by": "PolicyAgent",
            "status": 403,
            "code": "PA_UNAUTHORIZED_RESULT_FROM_POLICIES",
        }).encode("utf-8")
        upstream_error = HTTPError(
            "https://api.mercadolibre.com/sites/MLB/search", 403, "Forbidden",
            {"x-request-id": "request-123"}, BytesIO(upstream_body),
        )
        with patch.dict(os.environ, {"MERCADOLIBRE_ACCESS_TOKEN": "secret-token"}):
            with patch("backend.urlopen", side_effect=upstream_error):
                response = self.client.get(
                    "/api/price-search?q=arroz",
                    headers={"Authorization": f"Bearer {token}"},
                )

        # O endpoint degrada falhas upstream para HTTP 200 + warning acionável.
        self.assertEqual(response.status_code, 200)
        result = response.get_json()
        self.assertEqual(result["provider_status"], 403)
        self.assertEqual(result["code"], "PA_UNAUTHORIZED_RESULT_FROM_POLICIES")
        self.assertEqual(result["blocked_by"], "PolicyAgent")
        self.assertEqual(result["request_id"], "request-123")
        self.assertNotIn("secret-token", response.get_data(as_text=True))
        self.assertIn("política de autorização", result["warning"])

    def test_mercadolivre_diagnostics_are_admin_only_and_sanitize_user_profile(self):
        from io import BytesIO
        from urllib.error import HTTPError

        token = self._token()
        headers = {"Authorization": f"Bearer {token}"}
        denied = self.client.get(
            "/api/admin/integrations/mercadolivre/diagnostics"
        )
        self.assertEqual(denied.status_code, 401)

        auth_response = MagicMock()
        auth_response.__enter__.return_value.status = 200
        auth_response.__enter__.return_value.headers = {"x-request-id": "auth-456"}
        auth_response.__enter__.return_value.read.return_value = json.dumps({
            "id": 123, "nickname": "private-user-profile"
        }).encode("utf-8")
        search_error = HTTPError(
            "https://api.mercadolibre.com/sites/MLB/search", 403, "Forbidden",
            {"x-request-id": "search-789"},
            BytesIO(json.dumps({
                "message": "At least one policy returned UNAUTHORIZED.",
                "blocked_by": "PolicyAgent",
                "status": 403,
                "code": "PA_UNAUTHORIZED_RESULT_FROM_POLICIES",
            }).encode("utf-8")),
        )
        with patch.dict(os.environ, {"MERCADOLIBRE_ACCESS_TOKEN": "secret-token"}):
            with patch("backend.urlopen", side_effect=[auth_response, search_error]):
                response = self.client.get(
                    "/api/admin/integrations/mercadolivre/diagnostics",
                    headers=headers,
                )

        self.assertEqual(response.status_code, 200)
        result = response.get_json()
        self.assertTrue(result["token_configured"])
        self.assertTrue(result["checks"]["authentication"]["ok"])
        self.assertEqual(result["checks"]["authentication"]["status"], 200)
        self.assertEqual(result["checks"]["search"]["status"], 403)
        self.assertEqual(
            result["checks"]["search"]["code"],
            "PA_UNAUTHORIZED_RESULT_FROM_POLICIES",
        )
        self.assertNotIn("private-user-profile", response.get_data(as_text=True))
        self.assertNotIn("secret-token", response.get_data(as_text=True))

    def test_price_history_is_persisted_and_idempotent(self):
        self.assertEqual(self.client.get("/api/prices/history").status_code, 401)
        token = self._token()
        headers = {"Authorization": f"Bearer {token}"}
        payload = {
            "items": [{
                "id": "quote-001",
                "productName": "Arroz 5kg",
                "price": 24.90,
                "store": "Mercado Livre",
                "date": "2026-12-10T10:00:00Z",
                "productId": "legacy-product-id",
            }]
        }
        saved = self.client.post("/api/prices/history", headers=headers, json=payload)
        self.assertEqual(saved.status_code, 201)
        self.assertEqual(saved.get_json()["created"], 1)

        duplicate = self.client.post("/api/prices/history", headers=headers, json=payload)
        self.assertEqual(duplicate.status_code, 201)
        self.assertEqual(duplicate.get_json()["created"], 0)

        history = self.client.get("/api/prices/history", headers=headers)
        self.assertEqual(history.status_code, 200)
        items = history.get_json()["items"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["id"], "quote-001")
        self.assertEqual(items[0]["productId"], "legacy-product-id")
        self.assertEqual(items[0]["price"], 24.9)

    def test_existing_price_history_can_be_linked_to_store_product(self):
        from backend.models import PriceHistory, Product

        headers = {"Authorization": f"Bearer {self._token()}"}
        with self.app.app_context():
            store = Store.query.first()
            db.session.add(Product(
                id="product-link-001", store_id=store.id, nome="Arroz 5kg",
                unit="UN", preco=25.90, qtd=10, min_stock=0, sold=0,
                active=True, raw_data={},
            ))
            db.session.add(PriceHistory(
                id="quote-unlinked-001", store_id=store.id, product_id=None,
                product_name="Arroz tipo 1 5kg", price=24.90,
                source="Mercado Livre", observed_at=datetime.now(timezone.utc),
                raw_data={"productId": "legacy-invalid-id"},
            ))
            db.session.commit()

        linked = self.client.put(
            "/api/prices/history/quote-unlinked-001",
            headers=headers, json={"productId": "product-link-001"},
        )
        self.assertEqual(linked.status_code, 200, linked.get_json())
        self.assertEqual(linked.get_json()["item"]["productId"], "product-link-001")
        with self.app.app_context():
            quote = PriceHistory.query.get("quote-unlinked-001")
            self.assertEqual(quote.product_id, "product-link-001")

    def test_price_history_link_rejects_product_from_another_store(self):
        from backend.models import PriceHistory, Product

        headers = {"Authorization": f"Bearer {self._token()}"}
        with self.app.app_context():
            store = Store.query.first()
            other = Store(name="Outra Loja")
            db.session.add(other)
            db.session.flush()
            db.session.add(Product(
                id="foreign-product-001", store_id=other.id, nome="Produto externo",
                unit="UN", preco=10, qtd=1, min_stock=0, sold=0,
                active=True, raw_data={},
            ))
            db.session.add(PriceHistory(
                id="quote-store-safe-001", store_id=store.id, product_id=None,
                product_name="Produto", price=9, source="Concorrente",
                observed_at=datetime.now(timezone.utc), raw_data={},
            ))
            db.session.commit()

        rejected = self.client.put(
            "/api/prices/history/quote-store-safe-001",
            headers=headers, json={"productId": "foreign-product-001"},
        )
        self.assertEqual(rejected.status_code, 404)

    def test_price_history_is_store_scoped(self):
        token = self._token()
        headers = {"Authorization": f"Bearer {token}"}
        saved = self.client.post("/api/prices/history", headers=headers, json={
            "id": "store-quote-1", "productName": "Leite", "price": 5.99
        })
        self.assertEqual(saved.status_code, 201)

        with self.app.app_context():
            other_store = Store(name="Outro Mercado")
            db.session.add(other_store)
            db.session.flush()
            db.session.add(User(
                store_id=other_store.id,
                username="admin-outro",
                name="Outro Admin",
                password_hash=generate_password_hash("senha-de-teste"),
                role="admin",
            ))
            db.session.commit()

        other_login = self.client.post("/api/auth/login", json={
            "username": "admin-outro", "password": "senha-de-teste"
        })
        other_headers = {"Authorization": f"Bearer {other_login.get_json()['access_token']}"}
        self.assertEqual(
            self.client.get("/api/prices/history/store-quote-1", headers=other_headers).status_code,
            404,
        )
        self.assertEqual(
            self.client.delete("/api/prices/history/store-quote-1", headers=other_headers).status_code,
            404,
        )

        detail = self.client.get("/api/prices/history/store-quote-1", headers=headers)
        self.assertEqual(detail.status_code, 200)
        deleted = self.client.delete("/api/prices/history/store-quote-1", headers=headers)
        self.assertEqual(deleted.status_code, 200)

    def test_price_suggestion_uses_gross_margin_formula(self):
        token = self._token()
        response = self.client.post(
            "/api/prices/suggestion",
            headers={"Authorization": f"Bearer {token}"},
            json={"cost": 100, "target_margin": 0.20, "competitor_prices": []},
        )
        self.assertEqual(response.status_code, 200)
        result = response.get_json()
        self.assertEqual(result["minimum_price"], 125.0)
        self.assertEqual(result["suggested_price"], 125.0)
        self.assertEqual(result["effective_margin"], 0.2)

    def test_price_suggestion_undercuts_competitor_without_breaking_margin_floor(self):
        token = self._token()
        response = self.client.post(
            "/api/prices/suggestion",
            headers={"Authorization": f"Bearer {token}"},
            json={"cost": 100, "target_margin": 0.20, "competitor_prices": [130, 132]},
        )
        self.assertEqual(response.status_code, 200)
        result = response.get_json()
        self.assertEqual(result["minimum_price"], 125.0)
        self.assertEqual(result["market_lowest"], 130.0)
        self.assertEqual(result["suggested_price"], 129.95)
        self.assertEqual(result["effective_margin"], 0.23)
        self.assertEqual(result["comparable_count"], 2)

    def test_price_suggestion_rejects_invalid_margin(self):
        token = self._token()
        response = self.client.post(
            "/api/prices/suggestion",
            headers={"Authorization": f"Bearer {token}"},
            json={"cost": 100, "target_margin": 1.0, "competitor_prices": []},
        )
        self.assertEqual(response.status_code, 400)

    def test_price_search_rejects_empty_query(self):
        token = self._token()
        response = self.client.get(
            "/api/price-search?q= ",
            headers={"Authorization": f"Bearer {token}"},
        )
        self.assertEqual(response.status_code, 400)

    def test_deactivated_user_cannot_reuse_existing_jwt(self):
        token = self._token()
        with self.app.app_context():
            user = User.query.filter_by(username="admin").first()
            user.active = False
            db.session.commit()

        headers = {"Authorization": f"Bearer {token}"}
        self.assertEqual(self.client.get("/api/auth/me", headers=headers).status_code, 401)
        self.assertEqual(self.client.get("/api/state", headers=headers).status_code, 401)
        self.assertEqual(self.client.put(
            "/api/state", headers=headers, json={"state": {}, "version": 0}
        ).status_code, 401)
        self.assertEqual(self.client.get(
            "/api/price-search?q=arroz", headers=headers
        ).status_code, 401)

    def test_state_put_is_deprecated_gone(self):
        # PUT /api/state foi descontinuado (410): não grava payload sem
        # normalizar. Escrita é via PUT /api/sync/snapshot. O corpo nem
        # é validado (version booleana incluída); GET segue intacto.
        token = self._token()
        response = self.client.put(
            "/api/state",
            headers={"Authorization": f"Bearer {token}"},
            json={"state": {}, "version": True},
        )
        self.assertEqual(response.status_code, 410)
        self.assertEqual(response.get_json()["code"], "STATE_PUT_DEPRECATED")
        self.assertEqual(response.get_json()["replacement"],
                         "/api/sync/snapshot")

    def test_state_requires_auth_and_uses_optimistic_version(self):
        self.assertEqual(self.client.get("/api/state").status_code, 401)
        token = self._token()
        headers = {"Authorization": f"Bearer {token}"}
        initial = self.client.get("/api/state", headers=headers).get_json()
        self.assertEqual(initial["version"], 0)
        self.assertIsNone(initial["state"])

        # PUT legado descontinuado: 410 e nada é gravado (versão segue 0).
        # O 409 de versão agora é exercitado no /api/sync/snapshot
        # (test_sync_fixes.py).
        saved = self.client.put("/api/state", headers=headers, json={
            "state": {"clients": [{"id": "c1", "nome": "Ana"}]},
            "version": 0,
        })
        self.assertEqual(saved.status_code, 410)
        after = self.client.get("/api/state", headers=headers).get_json()
        self.assertEqual(after["version"], 0)
        self.assertIsNone(after["state"])


    def test_relational_snapshot_sync_persists_entities_and_is_idempotent(self):
        token = self._token()
        headers = {"Authorization": f"Bearer {token}"}
        snapshot = {
            "suppliers": [{"id": "supplier-001", "nome": "Fornecedor Central",
                           "cnpj": "12345678000199", "fone": "16999990000"}],
            "clients": [{"id": "client-001", "nome": "Ana Teste",
                         "cpf": "12345678901", "fone": "16988887777",
                         "fid": "FID-ANA01", "points": 12, "totalPurchases": 75.50}],
            "products": [{"id": "product-001", "nome": "Arroz 5kg",
                          "code": "789000000001", "preco": 25.90, "cost": 18.00,
                          "qtd": 10, "min_stock": 2, "supplierId": "supplier-001"}],
            "sales": [{"id": "sale-001", "clientId": "client-001",
                       "date": "2026-12-11T12:00:00Z", "subtotal": 25.90,
                       "total": 25.90, "payment": "dinheiro",
                       "items": [{"productId": "product-001", "nome": "Arroz 5kg",
                                  "qty": 1, "preco": 25.90, "subtotal": 25.90}]}],
        }

        first = self.client.put("/api/sync/snapshot", headers=headers,
                                json={"state": snapshot, "version": 0})
        self.assertEqual(first.status_code, 200, first.get_json())
        self.assertEqual(first.get_json()["version"], 1)
        self.assertEqual(first.get_json()["relational"]["products"], 1)

        second = self.client.put("/api/sync/snapshot", headers=headers,
                                 json={"state": snapshot, "version": 1})
        self.assertEqual(second.status_code, 200, second.get_json())
        self.assertEqual(second.get_json()["version"], 2)

        from backend.models import Client, Inventory, Product, Sale, SaleItem, Supplier, StoreState
        with self.app.app_context():
            self.assertEqual(Supplier.query.count(), 1)
            self.assertEqual(Client.query.count(), 1)
            self.assertEqual(Product.query.count(), 1)
            self.assertEqual(Inventory.query.count(), 1)
            self.assertEqual(Sale.query.count(), 1)
            self.assertEqual(SaleItem.query.count(), 1)
            self.assertEqual(StoreState.query.count(), 1)
            self.assertEqual(float(Inventory.query.first().quantity), 10.0)
            self.assertEqual(StoreState.query.first().payload["sales"][0]["id"], "sale-001")

    def test_relational_snapshot_sync_rejects_duplicate_product_code_without_partial_commit(self):
        token = self._token()
        headers = {"Authorization": f"Bearer {token}"}
        snapshot = {"products": [
            {"id": "product-a", "nome": "Produto A", "code": "DUPLICADO", "preco": 1, "qtd": 1},
            {"id": "product-b", "nome": "Produto B", "code": "DUPLICADO", "preco": 1, "qtd": 1},
        ]}
        response = self.client.put("/api/sync/snapshot", headers=headers,
                                   json={"state": snapshot, "version": 0})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.get_json()["code"], "DUPLICATE_PRODUCT_CODE")

        from backend.models import Product, StoreState
        with self.app.app_context():
            self.assertEqual(Product.query.count(), 0)
            self.assertEqual(StoreState.query.count(), 0)



    def test_relational_snapshot_rejects_non_object_json_body(self):
        token = self._token()
        response = self.client.put(
            "/api/sync/snapshot",
            headers={"Authorization": f"Bearer {token}"},
            json=["not", "an", "object"],
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("objeto JSON", response.get_json()["error"])

    def test_relational_snapshot_validates_sale_line_before_replacing_existing_items(self):
        token = self._token()
        headers = {"Authorization": f"Bearer {token}"}
        initial = {
            "sales": [{
                "id": "sale-keep",
                "total": 10,
                "items": [{"nome": "Item existente", "qty": 1, "preco": 10, "subtotal": 10}],
            }]
        }
        first = self.client.put(
            "/api/sync/snapshot", headers=headers,
            json={"state": initial, "version": 0},
        )
        self.assertEqual(first.status_code, 200)

        invalid = {
            "sales": [{
                "id": "sale-keep",
                "total": 10,
                "subtotal": 10,
                "items": [{"nome": "Item inválido", "qty": None, "preco": 10, "subtotal": 10}],
            }]
        }
        rejected = self.client.put(
            "/api/sync/snapshot", headers=headers,
            json={"state": invalid, "version": 1},
        )
        self.assertEqual(rejected.status_code, 400)
        self.assertIn("quantity", rejected.get_json()["error"])

        from backend.models import SaleItem
        with self.app.app_context():
            saved = SaleItem.query.filter_by(sale_id="sale-keep").all()
            self.assertEqual(len(saved), 1)
            self.assertEqual(saved[0].product_name, "Item existente")

    def test_relational_snapshot_applies_percentage_discount_to_sale_line(self):
        token = self._token()
        response = self.client.put(
            "/api/sync/snapshot",
            headers={"Authorization": f"Bearer {token}"},
            json={"state": {
                "sales": [{
                    "id": "sale-discount",
                    "subtotal": 50,
                    "total": 45,
                    "items": [{
                        "nome": "Produto com desconto",
                        "qty": 1,
                        "preco": 50,
                        "discount": 10,
                    }],
                }]
            }, "version": 0},
        )
        self.assertEqual(response.status_code, 200, response.get_json())

        from backend.models import SaleItem
        with self.app.app_context():
            line = SaleItem.query.filter_by(sale_id="sale-discount").one()
            self.assertEqual(float(line.line_total), 45.0)
            self.assertEqual(float(line.discount), 5.0)

    def test_operator_cannot_create_or_change_product_master_data_via_snapshot(self):
        with self.app.app_context():
            store = Store.query.first()
            from backend.models import Product
            db.session.add(Product(
                id="operator-protected-product", store_id=store.id,
                nome="Produto original", code="SKU-ORIGINAL",
                unit="UN", preco=10, qtd=5, min_stock=0, sold=0,
                active=True, raw_data={},
            ))
            db.session.add(User(
                store_id=store.id,
                username="operador-sync",
                name="Operador",
                password_hash=generate_password_hash("senha-de-teste"),
                role="operador",
            ))
            db.session.commit()

        login = self.client.post("/api/auth/login", json={
            "username": "operador-sync", "password": "senha-de-teste"
        })
        token = login.get_json()["access_token"]
        response = self.client.put(
            "/api/sync/snapshot",
            headers={"Authorization": f"Bearer {token}"},
            json={"state": {"products": [{
                "id": "operator-protected-product",
                "nome": "Produto alterado",
                "code": "SKU-ORIGINAL",
                "unit": "UN",
                "preco": 99,
                "qtd": 5,
                "min_stock": 0,
                "sold": 0,
                "active": True,
            }]}, "version": 0},
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.get_json()["code"], "PRODUCT_WRITE_FORBIDDEN")

        from backend.models import Product
        with self.app.app_context():
            product = db.session.get(Product, "operator-protected-product")
            self.assertEqual(product.nome, "Produto original")
            self.assertEqual(float(product.preco), 10.0)


    def test_operator_cannot_create_fidelity_config_via_snapshot(self):
        with self.app.app_context():
            store = Store.query.first()
            db.session.add(User(
                store_id=store.id,
                username="operador-fidelidade",
                name="Operador",
                password_hash=generate_password_hash("senha-de-teste"),
                role="operador",
            ))
            db.session.commit()

        login = self.client.post("/api/auth/login", json={
            "username": "operador-fidelidade", "password": "senha-de-teste"
        })
        token = login.get_json()["access_token"]
        response = self.client.put(
            "/api/sync/snapshot",
            headers={"Authorization": f"Bearer {token}"},
            json={"state": {"fidelity": {"enabled": False}}, "version": 0},
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.get_json()["code"], "FIDELITY_CONFIG_WRITE_FORBIDDEN")

        from backend.models import FidelityConfig
        with self.app.app_context():
            self.assertEqual(FidelityConfig.query.count(), 0)

    def test_missing_historical_cashier_session_is_not_reassigned(self):
        token = self._token()
        response = self.client.put(
            "/api/sync/snapshot",
            headers={"Authorization": f"Bearer {token}"},
            json={"state": {
                "pdvSession": {"id": "current-session", "operatorName": "Operador"},
                "sales": [{
                    "id": "sale-old-session",
                    "cashierSession": "historical-session-not-imported",
                    "total": 1,
                    "items": [],
                }],
            }, "version": 0},
        )
        self.assertEqual(response.status_code, 200, response.get_json())

        from backend.models import Sale
        with self.app.app_context():
            sale = Sale.query.filter_by(id="sale-old-session").one()
            self.assertIsNone(sale.cashier_session_id)
            self.assertEqual(sale.raw_data["cashierSession"], "historical-session-not-imported")


    def test_snapshot_normalizes_orders_fidelity_prices_and_categories(self):
        token = self._token()
        headers = {"Authorization": f"Bearer {token}"}
        snapshot = {
            "suppliers": [{"id": "sup-1", "nome": "Fornecedor Um"}],
            "clients": [{"id": "cli-1", "nome": "Cliente Um", "points": 30}],
            "products": [{"id": "prod-1", "nome": "Arroz 5kg",
                          "code": "789111", "categoria": "Mercearia",
                          "preco": 25.90, "qtd": 10,
                          "supplierId": "sup-1"}],
            "pedidos": [{
                "id": "ped-1", "numero": "PC-2026-0001",
                "fornecedorId": "sup-1", "status": "recebido",
                "dataCriacao": "2026-12-10T10:00:00Z",
                "dataRecebimento": "2026-12-11T10:00:00Z",
                "totalEstimado": 180.00, "totalRecebido": 180.00,
                "itens": [{"produtoId": "prod-1",
                           "produtoNome": "Arroz 5kg", "unidade": "UN",
                           "qtdSolicitada": 10, "qtdRecebida": 10,
                           "precoUnitario": 18.00,
                           "precoSugerido": 17.50}],
            }],
            "fidelityTransactions": [
                {"id": "fid-1", "clientId": "cli-1", "type": "earn",
                 "points": 25, "description": "Compra",
                 "date": "2026-12-11T12:00:00Z"},
                {"id": "fid-orfa", "clientId": "cli-inexistente",
                 "type": "earn", "points": 5},
            ],
            "priceHistory": [{"productName": "Arroz 5kg", "price": 24.90,
                              "store": "Mercado Livre",
                              "date": "2026-12-10T10:00:00Z",
                              "productId": "prod-1"}],
        }
        first = self.client.put("/api/sync/snapshot", headers=headers,
                                json={"state": snapshot, "version": 0})
        self.assertEqual(first.status_code, 200, first.get_json())
        self.assertEqual(first.get_json()["pending_sections"], [])
        self.assertEqual(
            first.get_json()["relational"]["purchase_orders"], 1)
        self.assertEqual(
            first.get_json()["relational"]["fidelity_transactions"], 1)
        self.assertEqual(
            first.get_json()["relational"]
            ["fidelity_transactions_skipped"], 1)
        self.assertEqual(
            first.get_json()["relational"]["price_history"], 1)

        second = self.client.put("/api/sync/snapshot", headers=headers,
                                 json={"state": snapshot, "version": 1})
        self.assertEqual(second.status_code, 200, second.get_json())
        self.assertEqual(
            second.get_json()["relational"]["price_history"], 0)

        from backend.models import (Category, FidelityTransaction,
                                    PriceHistory, Product, PurchaseOrder,
                                    PurchaseOrderItem)
        with self.app.app_context():
            category = Category.query.one()
            self.assertEqual(category.name, "Mercearia")
            self.assertEqual(Product.query.one().category_id, category.id)
            order = PurchaseOrder.query.one()
            self.assertEqual(order.number, "PC-2026-0001")
            self.assertEqual(order.status, "recebido")
            item = PurchaseOrderItem.query.one()
            self.assertEqual(float(item.quantity_received), 10.0)
            self.assertEqual(float(item.unit_cost), 18.0)
            self.assertEqual(FidelityTransaction.query.count(), 1)
            self.assertEqual(PriceHistory.query.count(), 1)
            self.assertEqual(PriceHistory.query.one().product_id, "prod-1")

    def test_operator_snapshot_keeps_price_history_pending(self):
        with self.app.app_context():
            store = Store.query.first()
            db.session.add(User(
                store_id=store.id, username="operador-precos",
                name="Operador",
                password_hash=generate_password_hash("senha-de-teste"),
                role="operador"))
            db.session.commit()
        login = self.client.post("/api/auth/login", json={
            "username": "operador-precos", "password": "senha-de-teste"})
        headers = {"Authorization":
                   f"Bearer {login.get_json()['access_token']}"}
        response = self.client.put("/api/sync/snapshot", headers=headers,
                                   json={"state": {"priceHistory": [{
                                       "productName": "Arroz",
                                       "price": 10.0}]}, "version": 0})
        self.assertEqual(response.status_code, 200, response.get_json())
        self.assertEqual(response.get_json()["pending_sections"],
                         ["priceHistory"])
        from backend.models import PriceHistory, StoreState
        with self.app.app_context():
            self.assertEqual(PriceHistory.query.count(), 0)
            self.assertEqual(
                StoreState.query.one().payload["priceHistory"][0]
                ["productName"], "Arroz")


if __name__ == "__main__":
    unittest.main()
