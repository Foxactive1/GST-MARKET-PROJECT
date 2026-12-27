"""Testes da Etapa 2: backup JSONB versionado e restauração validada.

Tudo roda em SQLite em memória (ambiente isolado). Nenhum dado real,
nenhuma credencial: usuários e produtos são sintéticos.
"""
import copy
import unittest
from datetime import date, datetime, timezone
from decimal import Decimal

from werkzeug.security import generate_password_hash

from backend import create_app, db
from backend.backup import (
    RESTORED_PASSWORD_PLACEHOLDER, BackupError, build_backup_document,
    record_state_history, restore_backup_document, validate_backup_document,
)
from backend.models import (
    Category, Client, FidelityConfig, Inventory, Product, Sale, SaleItem,
    Store, StoreBackup, StoreState, StoreStateHistory, Supplier, User,
)


def make_app():
    return create_app({
        "TESTING": True,
        "SECRET_KEY": "test-secret-for-gst-market-tests-32-bytes",
        "JWT_SECRET_KEY": "test-jwt-secret-for-gst-market-tests-32-bytes",
        "SQLALCHEMY_DATABASE_URI": "sqlite://",
    })


def seed_store(store_id=None):
    """Loja sintética com dados em várias tabelas relacionais."""
    store = Store(id=store_id, name="Mercado Sintético", city="Franca")
    db.session.add(store)
    db.session.flush()
    admin = User(store_id=store.id, username="admin", name="Admin",
                 password_hash=generate_password_hash("senha-de-teste"),
                 role="admin")
    category = Category(store_id=store.id, name="Mercearia")
    supplier = Supplier(store_id=store.id, nome="Fornecedor Sintético",
                        cnpj="00.000.000/0001-00")
    client = Client(store_id=store.id, nome="Cliente Sintético",
                    cpf="111.444.777-35", birth_date=date(1990, 5, 17),
                    points=120, total_purchases=Decimal("349.90"))
    db.session.add_all([admin, category, supplier, client])
    db.session.flush()
    product = Product(store_id=store.id, code="7890001", nome="Arroz 5kg",
                      category_id=category.id, categoria="Mercearia",
                      preco=Decimal("24.99"), cost=Decimal("18.50"),
                      qtd=Decimal("40.500"), supplier_id=supplier.id,
                      expires_on=date(2027, 1, 31),
                      raw_data={"origem": "teste"})
    db.session.add(product)
    db.session.flush()
    db.session.add(Inventory(store_id=store.id, product_id=product.id,
                             quantity=Decimal("40.500")))
    db.session.add(FidelityConfig(store_id=store.id, enabled=True,
                                  points_rate=Decimal("1.5000")))
    sale = Sale(id="venda-1", store_id=store.id, client_id=client.id,
                sold_at=datetime(2026, 12, 16, 14, 30,
                                 tzinfo=timezone.utc),
                subtotal=Decimal("49.98"), total=Decimal("49.98"),
                payment_method="pix", status="concluida")
    db.session.add(sale)
    db.session.flush()
    db.session.add(SaleItem(id=1, store_id=store.id, sale_id=sale.id,
                            product_id=product.id,
                            product_name="Arroz 5kg", product_code="7890001",
                            quantity=Decimal("2.000"),
                            unit_price=Decimal("24.99"),
                            line_total=Decimal("49.98")))
    db.session.add(StoreState(store_id=store.id,
                              payload={"produtos": [{"nome": "Arroz 5kg"}]},
                              version=3))
    db.session.commit()
    return store, admin, product


class BackupTestCase(unittest.TestCase):
    def setUp(self):
        self.app = make_app()
        self.client = self.app.test_client()
        with self.app.app_context():
            db.create_all()
            self.store, self.admin, self.product = seed_store()
            self.store_id = self.store.id

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()

    def _token(self, username="admin"):
        response = self.client.post("/api/auth/login", json={
            "username": username, "password": "senha-de-teste"})
        self.assertEqual(response.status_code, 200)
        return response.get_json()["access_token"]

    def _auth(self, username="admin"):
        return {"Authorization": f"Bearer {self._token(username)}"}

    # -- exportação ------------------------------------------------------
    def test_export_covers_all_tables_with_counts_and_checksums(self):
        with self.app.app_context():
            document = build_backup_document(self.store_id)
            report = validate_backup_document(document, self.store_id)
            # Etapa 3: documento v2 inclui sync_tombstones.
            self.assertEqual(document["schema_version"], 2)
            self.assertEqual(report["table_counts"]["stores"], 1)
            self.assertEqual(report["table_counts"]["products"], 1)
            self.assertEqual(report["table_counts"]["sale_items"], 1)
            self.assertEqual(report["table_counts"]["store_state"], 1)
            # Todas as tabelas relacionais presentes, inclusive vazias.
            for table in ("users", "categories", "suppliers", "clients",
                          "inventory", "cashier_sessions", "sales",
                          "stock_movements", "fidelity_config",
                          "fidelity_transactions", "purchase_orders",
                          "purchase_order_items", "price_history"):
                self.assertIn(table, document["tables"])
            # Reprodutível: exportar de novo gera o mesmo checksum.
            again = build_backup_document(self.store_id)
            self.assertEqual(again["checksum_sha256"],
                             document["checksum_sha256"])

    def test_export_never_includes_password_hash_and_keeps_types(self):
        with self.app.app_context():
            document = build_backup_document(self.store_id)
            user_row = document["tables"]["users"]["rows"][0]
            self.assertNotIn("password_hash", user_row)
            product_row = document["tables"]["products"]["rows"][0]
            self.assertEqual(product_row["preco"],
                             {"__type__": "decimal", "value": "24.99"})
            self.assertEqual(product_row["expires_on"],
                             {"__type__": "date", "value": "2027-01-31"})

    # -- restauração -----------------------------------------------------
    def test_restore_into_isolated_empty_database(self):
        with self.app.app_context():
            document = build_backup_document(self.store_id)
        # Banco isolado novo: só a loja (mesmo id) e um admin provisório.
        other = make_app()
        with other.app_context():
            db.create_all()
            db.session.add(Store(id=self.store_id, name="Loja Vazia"))
            db.session.flush()
            db.session.add(User(
                store_id=self.store_id, username="provisorio",
                name="Provisório",
                password_hash=generate_password_hash("senha-de-teste"),
                role="admin"))
            db.session.commit()
            report = restore_backup_document(document, self.store_id,
                                             dry_run=False)
            db.session.commit()
            self.assertTrue(report["applied"])
            self.assertEqual(report["final_counts"],
                             report["table_counts"])
            product = Product.query.filter_by(code="7890001").one()
            self.assertEqual(product.preco, Decimal("24.99"))
            self.assertEqual(product.expires_on, date(2027, 1, 31))
            client = Client.query.one()
            self.assertEqual(client.total_purchases, Decimal("349.90"))
            self.assertEqual(client.birth_date, date(1990, 5, 17))
            restored_user = User.query.filter_by(username="admin").one()
            self.assertEqual(restored_user.password_hash,
                             RESTORED_PASSWORD_PLACEHOLDER)
            self.assertEqual(Store.query.one().name, "Mercado Sintético")
            db.session.remove()
            db.drop_all()

    def test_dry_run_reports_diff_without_changing_anything(self):
        with self.app.app_context():
            document = build_backup_document(self.store_id)
            Product.query.delete()
            db.session.commit()
            report = restore_backup_document(document, self.store_id,
                                             dry_run=True)
            self.assertFalse(report["applied"])
            self.assertEqual(report["diff"]["products"],
                             {"current": 0, "backup": 1, "delta": 1})
            self.assertEqual(Product.query.count(), 0)

    def test_tampered_backup_is_rejected(self):
        with self.app.app_context():
            document = build_backup_document(self.store_id)
            tampered = copy.deepcopy(document)
            tampered["tables"]["products"]["rows"][0]["nome"] = "Adulterado"
            with self.assertRaises(BackupError):
                validate_backup_document(tampered, self.store_id)
            with self.assertRaises(BackupError):
                restore_backup_document(tampered, self.store_id,
                                        dry_run=False)
            self.assertEqual(Product.query.one().nome, "Arroz 5kg")

    def test_backup_from_another_store_is_rejected(self):
        with self.app.app_context():
            document = build_backup_document(self.store_id)
            with self.assertRaises(BackupError):
                validate_backup_document(document,
                                         expected_store_id="outra-loja")

    # -- endpoints admin -------------------------------------------------
    def test_backup_endpoints_require_admin(self):
        with self.app.app_context():
            db.session.add(User(
                store_id=self.store_id, username="operador", name="Op",
                password_hash=generate_password_hash("senha-de-teste"),
                role="operador"))
            db.session.commit()
        self.assertEqual(self.client.post("/api/admin/backup").status_code,
                         401)
        denied = self.client.post("/api/admin/backup",
                                  headers=self._auth("operador"))
        self.assertEqual(denied.status_code, 403)

    def test_create_list_download_and_restore_flow(self):
        created = self.client.post("/api/admin/backup",
                                   headers=self._auth())
        self.assertEqual(created.status_code, 201)
        backup_id = created.get_json()["backup"]["id"]
        self.assertEqual(
            created.get_json()["backup"]["table_counts"]["products"], 1)

        listed = self.client.get("/api/admin/backups", headers=self._auth())
        self.assertEqual(len(listed.get_json()["backups"]), 1)

        downloaded = self.client.get(f"/api/admin/backups/{backup_id}",
                                     headers=self._auth())
        self.assertEqual(downloaded.status_code, 200)
        self.assertIn("tables", downloaded.get_json()["document"])

        # Apaga o produto e confere dry-run (padrão) sem aplicar.
        with self.app.app_context():
            Inventory.query.delete()
            Product.query.delete()
            db.session.commit()
        dry = self.client.post(f"/api/admin/backups/{backup_id}/restore",
                               json={}, headers=self._auth())
        self.assertEqual(dry.status_code, 200)
        self.assertTrue(dry.get_json()["report"]["dry_run"])
        with self.app.app_context():
            self.assertEqual(Product.query.count(), 0)

        # Aplicar sem confirmação explícita é recusado.
        refused = self.client.post(
            f"/api/admin/backups/{backup_id}/restore",
            json={"dry_run": False}, headers=self._auth())
        self.assertEqual(refused.status_code, 400)

        applied = self.client.post(
            f"/api/admin/backups/{backup_id}/restore",
            json={"dry_run": False, "confirm": "RESTAURAR"},
            headers=self._auth())
        self.assertEqual(applied.status_code, 200)
        self.assertTrue(applied.get_json()["report"]["applied"])
        self.assertIsNotNone(
            applied.get_json()["report"]["pre_restore_backup_id"])
        with self.app.app_context():
            self.assertEqual(Product.query.count(), 1)
            # Backup pré-restauração guardado para desfazer, se preciso.
            pre = StoreBackup.query.filter_by(source="pre-restore").one()
            self.assertEqual(pre.table_counts["products"], 0)

    # -- histórico de snapshot -------------------------------------------
    def test_state_history_recorded_on_sync_not_on_legacy_put(self):
        headers = self._auth()
        # PUT /api/state descontinuado (410): não grava estado nem
        # histórico; a versão semeada (3) permanece.
        put = self.client.put("/api/state", headers=headers, json={
            "state": {"produtos": []}, "version": 3})
        self.assertEqual(put.status_code, 410)
        history = self.client.get("/api/admin/state-history",
                                  headers=headers)
        self.assertEqual(history.get_json()["history"], [])

        # Sync de snapshot deixa versão no histórico (Etapa 2 preservada).
        sync = self.client.put("/api/sync/snapshot", headers=headers, json={
            "state": {"produtos": [], "device_id": "disp-teste"},
            "version": 3})
        self.assertEqual(sync.status_code, 200, sync.get_json())
        rows = self.client.get("/api/admin/state-history",
                               headers=headers).get_json()["history"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["source"], "snapshot")
        self.assertEqual(rows[0]["version"], 4)
        self.assertEqual(rows[0]["device_id"], "disp-teste")
        self.assertEqual(len(rows[0]["checksum_sha256"]), 64)

    def test_state_history_retention_keeps_last_30(self):
        with self.app.app_context():
            for version in range(1, 36):
                record_state_history(self.store_id, version,
                                     {"v": version}, source="snapshot")
            db.session.commit()
            self.assertEqual(
                StoreStateHistory.query.filter_by(
                    store_id=self.store_id).count(), 30)
            versions = [r.version for r in StoreStateHistory.query.all()]
            self.assertEqual(min(versions), 6)


if __name__ == "__main__":
    unittest.main()
