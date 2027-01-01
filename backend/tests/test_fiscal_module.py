"""Feature-flag and access-control tests for the optional fiscal module."""
import unittest

from werkzeug.security import generate_password_hash

from backend import create_app, db
from backend.models import Store, User


class FiscalModuleTestCase(unittest.TestCase):
    def _make_app(self, enabled):
        return create_app({
            "TESTING": True,
            "SECRET_KEY": "test-secret-for-gst-market-tests-32-bytes",
            "JWT_SECRET_KEY": "test-jwt-secret-for-gst-market-tests-32-bytes",
            "SQLALCHEMY_DATABASE_URI": "sqlite://",
            "FISCAL_MODULE_ENABLED": enabled,
            "FISCAL_EMISSION_ENABLED": True,
            "FISCAL_ENVIRONMENT": "homologation",
            "FISCAL_PROVIDER": "",
        })

    def setUp(self):
        self.app = self._make_app(True)
        self.client = self.app.test_client()
        with self.app.app_context():
            db.create_all()
            store = Store(name="Loja Fiscal Teste")
            db.session.add(store)
            db.session.flush()
            db.session.add_all([
                User(id="fiscal-admin", store_id=store.id,
                     username="fiscal-admin", name="Admin",
                     password_hash=generate_password_hash("senha-de-teste"),
                     role="admin"),
                User(id="fiscal-operator", store_id=store.id,
                     username="fiscal-operator", name="Operador",
                     password_hash=generate_password_hash("senha-de-teste"),
                     role="operador"),
            ])
            db.session.commit()
        self.admin_headers = {"Authorization": f"Bearer {self._token('fiscal-admin')}"}
        self.operator_headers = {"Authorization": f"Bearer {self._token('fiscal-operator')}"}

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()

    def _token(self, username):
        response = self.client.post("/api/auth/login", json={
            "username": username, "password": "senha-de-teste"
        })
        self.assertEqual(response.status_code, 200, response.get_json())
        return response.get_json()["access_token"]

    def test_disabled_module_does_not_register_fiscal_routes(self):
        app = self._make_app(False)
        response = app.test_client().get("/api/fiscal/status")
        self.assertEqual(response.status_code, 404)

    def test_enabled_module_exposes_status_only_to_admin(self):
        response = self.client.get(
            "/api/fiscal/status", headers=self.admin_headers
        )
        self.assertEqual(response.status_code, 200, response.get_json())
        payload = response.get_json()
        self.assertTrue(payload["enabled"])
        self.assertFalse(payload["emission_enabled"])
        self.assertFalse(payload["provider_configured"])
        self.assertEqual(payload["integration_state"], "not_implemented")

    def test_operator_cannot_read_fiscal_status(self):
        response = self.client.get(
            "/api/fiscal/status", headers=self.operator_headers
        )
        self.assertEqual(response.status_code, 403)

    def test_fiscal_status_requires_authentication(self):
        response = self.client.get("/api/fiscal/status")
        self.assertEqual(response.status_code, 401)

    def test_no_emission_endpoint_is_exposed(self):
        response = self.client.post(
            "/api/fiscal/nfe", headers=self.admin_headers, json={}
        )
        self.assertEqual(response.status_code, 404)


if __name__ == "__main__":
    unittest.main()
