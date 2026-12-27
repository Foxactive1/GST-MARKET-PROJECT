"""Testes da Etapa 3: identidade por loja + tombstones de deleção.

Cobrem: mesmo id local em duas lojas sincronizando nas duas (todas as
entidades e FKs), deleção propagando com ack, não-ressurreição com
snapshot antigo, deleção idempotente, histórico preservado (venda/
itens/fidelidade) com cliente anonimizado, reuso de unicidades após
exclusão, deleção de operador recusada sem bloquear o sync, CRUD e
preços gerando tombstone, backup v2 + restore (inclusive ids iguais
em lojas distintas e deleção posterior ao backup sobrevivendo à
restauração), backup v1 restaurável e a migração 0005 sobre schema
pré-Etapa 3 com dados (SQLite isolado, upgrade idempotente).

SQLite em memória/arquivo temporário, dados sintéticos, nenhum banco
real.
"""
import copy
import importlib.util
import os
import tempfile
import unittest

from werkzeug.security import generate_password_hash

from backend import create_app, db
from backend.backup import build_backup_document, checksum_of
from backend.models import (
    Client, FidelityTransaction, PriceHistory, Product, PurchaseOrder,
    Sale, SaleItem, Store, StoreState, Supplier, SyncTombstone, User,
)

# Hash rápido só para teste (login continua exercitando check real).
FAST_HASH = generate_password_hash("senha-de-teste",
                                   method="pbkdf2:sha256:1000")


def full_snapshot(nome_loja):
    """Snapshot com os MESMOS ids locais em qualquer loja."""
    return {
        "suppliers": [{"id": "sup-1", "nome": f"Fornecedor {nome_loja}",
                       "cnpj": "12345678000199"}],
        "clients": [{"id": "cli-1", "nome": f"Ana {nome_loja}",
                     "cpf": "12345678901", "fid": "FID-1", "points": 10}],
        "products": [{"id": "prod-1", "nome": f"Arroz {nome_loja}",
                      "code": "7891", "preco": 10, "qtd": 5,
                      "supplierId": "sup-1", "categoria": "Mercearia"}],
        "pdvSession": {"id": "sess-1", "operatorName": "Caixa",
                       "openingBalance": 100, "status": "aberto"},
        "sales": [{"id": "sale-1", "clientId": "cli-1",
                   "cashierSession": "sess-1", "total": 10,
                   "items": [{"productId": "prod-1", "nome": "Arroz",
                              "qty": 1, "preco": 10, "subtotal": 10}]}],
        "pedidos": [{"id": "ped-1", "numero": "PC-2026-0001",
                     "fornecedorId": "sup-1", "status": "enviado",
                     "itens": [{"produtoId": "prod-1", "qtdSolicitada": 2,
                                "precoUnitario": 8}]}],
        "fidelityTransactions": [
            {"id": "ftx-1", "clientId": "cli-1", "saleId": "sale-1",
             "type": "earn", "points": 10}],
        "priceHistory": [{"id": "price-1", "productId": "prod-1",
                          "productName": "Arroz", "price": 10.5,
                          "store": "Mercado"}],
    }


class Etapa3TestCase(unittest.TestCase):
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
            self.store_id = self._make_store("Loja Um", "admin")
            self.other_id = self._make_store("Loja Dois", "admin-outro")
            db.session.add(User(
                store_id=self.store_id, username="operador",
                name="Operador", password_hash=FAST_HASH,
                role="operador"))
            db.session.commit()
        self.headers = self._headers("admin")
        self.other_headers = self._headers("admin-outro")
        self.operator_headers = self._headers("operador")

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()

    def _make_store(self, name, username):
        store = Store(name=name)
        db.session.add(store)
        db.session.flush()
        db.session.add(User(store_id=store.id, username=username,
                            name=username, password_hash=FAST_HASH,
                            role="admin"))
        db.session.commit()
        return store.id

    def _headers(self, username):
        response = self.client.post("/api/auth/login", json={
            "username": username, "password": "senha-de-teste"})
        self.assertEqual(response.status_code, 200, response.get_json())
        token = response.get_json()["access_token"]
        return {"Authorization": f"Bearer {token}"}

    def _sync(self, state, version, headers=None, deletions=None):
        body = {"state": state, "version": version}
        if deletions is not None:
            body["deletions"] = deletions
        return self.client.put("/api/sync/snapshot",
                               headers=headers or self.headers,
                               json=body)

    def _version(self, store_id=None):
        with self.app.app_context():
            row = StoreState.query.filter_by(
                store_id=store_id or self.store_id).first()
            return row.version if row else 0

    # -- identidade por loja -------------------------------------------
    def test_same_local_ids_sync_in_two_stores_with_own_fks(self):
        first = self._sync(full_snapshot("Um"), 0)
        self.assertEqual(first.status_code, 200, first.get_json())
        second = self._sync(full_snapshot("Dois"), 0,
                            headers=self.other_headers)
        self.assertEqual(second.status_code, 200, second.get_json())

        with self.app.app_context():
            for model in (Supplier, Client, Product, Sale,
                          PurchaseOrder, FidelityTransaction,
                          PriceHistory):
                rows = model.query.all()
                self.assertEqual(len(rows), 2, model.__tablename__)
                self.assertEqual(len({r.id for r in rows}), 2,
                                 model.__tablename__)
                self.assertEqual(len({r.external_id for r in rows}), 1,
                                 model.__tablename__)
            # FKs apontam para a linha da própria loja.
            for store_id, nome in ((self.store_id, "Um"),
                                   (self.other_id, "Dois")):
                client = Client.query.filter_by(
                    store_id=store_id, external_id="cli-1").one()
                product = Product.query.filter_by(
                    store_id=store_id, external_id="prod-1").one()
                supplier = Supplier.query.filter_by(
                    store_id=store_id, external_id="sup-1").one()
                sale = Sale.query.filter_by(
                    store_id=store_id, external_id="sale-1").one()
                self.assertEqual(client.nome, f"Ana {nome}")
                self.assertEqual(product.supplier_id, supplier.id)
                self.assertEqual(sale.client_id, client.id)
                item = SaleItem.query.filter_by(
                    store_id=store_id, sale_id=sale.id).one()
                self.assertEqual(item.product_id, product.id)
                tx = FidelityTransaction.query.filter_by(
                    store_id=store_id, external_id="ftx-1").one()
                self.assertEqual(tx.client_id, client.id)
                self.assertEqual(tx.sale_id, sale.id)

        # Atualizar uma loja não toca a outra.
        changed = full_snapshot("Um")
        changed["clients"][0]["points"] = 99
        self.assertEqual(self._sync(changed, 1).status_code, 200)
        with self.app.app_context():
            points = {c.store_id: c.points for c in Client.query.all()}
            self.assertEqual(points[self.store_id], 99)
            self.assertEqual(points[self.other_id], 10)

    def test_crud_exposes_external_id_after_collision(self):
        self.assertEqual(self._sync(full_snapshot("Um"), 0).status_code,
                         200)
        self.assertEqual(self._sync(full_snapshot("Dois"), 0,
                                    headers=self.other_headers
                                    ).status_code, 200)
        # Na segunda loja a PK interna é UUID, mas a API expõe prod-1
        # e o supplier_id também é o id local.
        got = self.client.get("/api/products/prod-1",
                              headers=self.other_headers)
        self.assertEqual(got.status_code, 200, got.get_json())
        item = got.get_json()["item"]
        self.assertEqual(item["id"], "prod-1")
        self.assertEqual(item["supplier_id"], "sup-1")
        self.assertEqual(item["nome"], "Arroz Dois")

    # -- tombstones ------------------------------------------------------
    def test_deletion_propagates_with_ack_and_soft_delete(self):
        self.assertEqual(self._sync(full_snapshot("Um"), 0).status_code,
                         200)
        deletions = [
            {"entity": "product", "id": "prod-1",
             "deleted_at": "2026-12-17T10:00:00-03:00"},
            {"entity": "supplier", "id": "sup-1"},
            {"entity": "purchase_order", "id": "ped-1"},
        ]
        response = self._sync({}, 1, deletions=deletions)
        self.assertEqual(response.status_code, 200, response.get_json())
        body = response.get_json()
        self.assertEqual(
            {(d["entity"], d["id"]) for d in body["deletions_applied"]},
            {("product", "prod-1"), ("supplier", "sup-1"),
             ("purchase_order", "ped-1")})
        self.assertEqual(body["deletions_rejected"], [])

        with self.app.app_context():
            product = Product.query.one()
            self.assertIsNotNone(product.deleted_at)
            self.assertFalse(product.active)
            self.assertIsNone(product.code)  # código liberado p/ reuso
            supplier = Supplier.query.one()
            self.assertIsNotNone(supplier.deleted_at)
            self.assertIsNone(supplier.cnpj)
            order = PurchaseOrder.query.one()
            self.assertIsNotNone(order.deleted_at)
            self.assertTrue(order.number.startswith("PC-2026-0001#del-"))
            self.assertEqual(SyncTombstone.query.count(), 3)
            tombstone = SyncTombstone.query.filter_by(
                entity="product").one()
            self.assertEqual(tombstone.applied_version, 2)
            self.assertEqual(tombstone.origin, "snapshot")

        # Leituras/CRUD não enxergam o excluído.
        listed = self.client.get("/api/products", headers=self.headers)
        self.assertEqual(listed.get_json()["items"], [])
        self.assertEqual(self.client.get(
            "/api/products/prod-1", headers=self.headers).status_code,
            404)

    def test_stale_snapshot_does_not_resurrect_deleted(self):
        snapshot = full_snapshot("Um")
        self.assertEqual(self._sync(snapshot, 0).status_code, 200)
        deletions = [{"entity": "client", "id": "cli-1"},
                     {"entity": "product", "id": "prod-1"}]
        self.assertEqual(self._sync({}, 1, deletions=deletions
                                    ).status_code, 200)
        # Outro dispositivo com snapshot antigo reenvia tudo (base já
        # atualizada pela resolução de conflito, por exemplo).
        stale = self._sync(snapshot, 2)
        self.assertEqual(stale.status_code, 200, stale.get_json())
        self.assertGreaterEqual(stale.get_json()["tombstoned_skipped"], 2)
        with self.app.app_context():
            client = Client.query.one()
            self.assertIsNotNone(client.deleted_at)
            self.assertEqual(client.nome, "Cliente excluído")
            product = Product.query.one()
            self.assertIsNotNone(product.deleted_at)
            self.assertIsNone(product.code)

    def test_deletion_is_idempotent(self):
        self.assertEqual(self._sync(full_snapshot("Um"), 0).status_code,
                         200)
        deletions = [{"entity": "product", "id": "prod-1"}]
        self.assertEqual(self._sync({}, 1, deletions=deletions
                                    ).status_code, 200)
        again = self._sync({}, 2, deletions=deletions)
        self.assertEqual(again.status_code, 200, again.get_json())
        self.assertEqual(again.get_json()["deletions_applied"],
                         [{"entity": "product", "id": "prod-1"}])
        with self.app.app_context():
            self.assertEqual(SyncTombstone.query.count(), 1)
            # applied_version original preservado.
            self.assertEqual(SyncTombstone.query.one().applied_version,
                             2)

    def test_deletion_in_same_payload_as_record_wins(self):
        self.assertEqual(self._sync(full_snapshot("Um"), 0).status_code,
                         200)
        response = self._sync(
            full_snapshot("Um"), 1,
            deletions=[{"entity": "product", "id": "prod-1"}])
        self.assertEqual(response.status_code, 200, response.get_json())
        with self.app.app_context():
            self.assertIsNotNone(Product.query.one().deleted_at)

    def test_history_preserved_and_client_anonymized(self):
        self.assertEqual(self._sync(full_snapshot("Um"), 0).status_code,
                         200)
        deletions = [{"entity": "client", "id": "cli-1"},
                     {"entity": "product", "id": "prod-1"}]
        self.assertEqual(self._sync({}, 1, deletions=deletions
                                    ).status_code, 200)
        with self.app.app_context():
            client = Client.query.one()
            self.assertEqual(client.nome, "Cliente excluído")
            self.assertIsNone(client.cpf)
            self.assertIsNone(client.fidelity_code)
            self.assertEqual(client.points, 0)
            self.assertEqual(client.raw_data,
                             {"id": "cli-1", "deleted": True})
            # Venda, item e transação continuam, com os vínculos.
            sale = Sale.query.one()
            self.assertEqual(sale.client_id, client.id)
            item = SaleItem.query.one()
            self.assertEqual(item.product_id, Product.query.one().id)
            self.assertEqual(item.product_name, "Arroz")
            self.assertEqual(FidelityTransaction.query.count(), 1)

        # Deletar a venda é soft: itens históricos permanecem.
        self.assertEqual(self._sync(
            {}, 2, deletions=[{"entity": "sale", "id": "sale-1"}]
        ).status_code, 200)
        with self.app.app_context():
            self.assertIsNotNone(Sale.query.one().deleted_at)
            self.assertEqual(SaleItem.query.count(), 1)

    def test_unique_values_reusable_after_deletion(self):
        self.assertEqual(self._sync(full_snapshot("Um"), 0).status_code,
                         200)
        deletions = [{"entity": "product", "id": "prod-1"},
                     {"entity": "client", "id": "cli-1"},
                     {"entity": "supplier", "id": "sup-1"},
                     {"entity": "purchase_order", "id": "ped-1"}]
        self.assertEqual(self._sync({}, 1, deletions=deletions
                                    ).status_code, 200)
        # Recadastro com id novo reaproveitando código/CPF/CNPJ/número.
        recreated = {
            "suppliers": [{"id": "sup-2", "nome": "Fornecedor Novo",
                           "cnpj": "12345678000199"}],
            "clients": [{"id": "cli-2", "nome": "Ana",
                         "cpf": "12345678901", "fid": "FID-1"}],
            "products": [{"id": "prod-2", "nome": "Arroz",
                          "code": "7891", "preco": 10, "qtd": 1}],
            "pedidos": [{"id": "ped-2", "numero": "PC-2026-0001",
                         "itens": []}],
        }
        response = self._sync(recreated, 2)
        self.assertEqual(response.status_code, 200, response.get_json())

    def test_operator_deletion_rejected_without_blocking_sync(self):
        self.assertEqual(self._sync(full_snapshot("Um"), 0).status_code,
                         200)
        # Operador tenta excluir produto (cadastro protegido) e ao
        # mesmo tempo altera cliente (permitido): sync passa, deleção
        # é recusada e reportada para a fila manter.
        response = self._sync(
            {"clients": [{"id": "cli-1", "nome": "Ana Um",
                          "cpf": "12345678901", "fid": "FID-1",
                          "points": 55}]},
            1, headers=self.operator_headers,
            deletions=[{"entity": "product", "id": "prod-1"},
                       {"entity": "client", "id": "cli-9"}])
        self.assertEqual(response.status_code, 200, response.get_json())
        body = response.get_json()
        self.assertEqual(body["deletions_applied"],
                         [{"entity": "client", "id": "cli-9"}])
        self.assertEqual(len(body["deletions_rejected"]), 1)
        self.assertEqual(body["deletions_rejected"][0]["code"],
                         "DELETION_FORBIDDEN")
        with self.app.app_context():
            self.assertIsNone(Product.query.one().deleted_at)
            self.assertEqual(Client.query.filter_by(
                external_id="cli-1").one().points, 55)
        # Admin sincronizando depois aplica a deleção pendente.
        self.assertEqual(self._sync(
            {}, 2, deletions=[{"entity": "product", "id": "prod-1"}]
        ).status_code, 200)
        with self.app.app_context():
            self.assertIsNotNone(Product.query.one().deleted_at)

    def test_invalid_deletions_return_identifiable_400(self):
        for deletions, field in (
                ([{"entity": "planeta", "id": "x-1"}], "entity"),
                ([{"entity": "product"}], "id"),
                ("não-lista", "deletions")):
            with self.subTest(field=field):
                response = self._sync({}, 0, deletions=deletions)
                self.assertEqual(response.status_code, 400)
                body = response.get_json()
                self.assertEqual(body["section"], "deletions")
                self.assertEqual(body["field"], field)
        self.assertEqual(self._version(), 0)

    def test_references_to_tombstoned_absent_records(self):
        # Fornecedor excluído antes de existir no servidor; produto de
        # snapshot antigo que o referencia sincroniza com FK NULL em
        # vez de derrubar o sync inteiro.
        self.assertEqual(self._sync(
            {}, 0, deletions=[{"entity": "supplier", "id": "sup-x"},
                              {"entity": "client", "id": "cli-x"}]
        ).status_code, 200)
        response = self._sync({
            "products": [{"id": "prod-1", "nome": "Arroz", "preco": 10,
                          "supplierId": "sup-x"}],
            "fidelityTransactions": [
                {"id": "ftx-1", "clientId": "cli-x", "points": 5}],
        }, 1)
        self.assertEqual(response.status_code, 200, response.get_json())
        with self.app.app_context():
            self.assertIsNone(Product.query.one().supplier_id)
            self.assertEqual(FidelityTransaction.query.count(), 0)

    def test_crud_delete_creates_tombstone(self):
        self.assertEqual(self._sync(full_snapshot("Um"), 0).status_code,
                         200)
        deleted = self.client.delete("/api/clients/cli-1",
                                     headers=self.headers)
        self.assertEqual(deleted.status_code, 200, deleted.get_json())
        self.assertTrue(deleted.get_json()["tombstone"])
        # Idempotente.
        again = self.client.delete("/api/clients/cli-1",
                                   headers=self.headers)
        self.assertEqual(again.status_code, 200)
        self.assertTrue(again.get_json()["already_deleted"])
        # Snapshot antigo não ressuscita quem o CRUD excluiu.
        self.assertEqual(self._sync(full_snapshot("Um"), 1
                                    ).status_code, 200)
        with self.app.app_context():
            self.assertEqual(Client.query.one().nome,
                             "Cliente excluído")
            tombstone = SyncTombstone.query.one()
            self.assertEqual(tombstone.origin, "crud")

    def test_price_history_tombstone_and_clear(self):
        self.assertEqual(self._sync(full_snapshot("Um"), 0).status_code,
                         200)
        self.assertEqual(self._sync(full_snapshot("Dois"), 0,
                                    headers=self.other_headers
                                    ).status_code, 200)
        deleted = self.client.delete("/api/prices/history/price-1",
                                     headers=self.headers)
        self.assertEqual(deleted.status_code, 200, deleted.get_json())
        listed = self.client.get("/api/prices/history",
                                 headers=self.headers)
        self.assertEqual(listed.get_json()["items"], [])
        # Outra loja, mesmo id local: intacta.
        other = self.client.get("/api/prices/history",
                                headers=self.other_headers)
        self.assertEqual(len(other.get_json()["items"]), 1)
        self.assertEqual(other.get_json()["items"][0]["id"], "price-1")
        # Snapshot reenviando a cotação não ressuscita.
        self.assertEqual(self._sync(full_snapshot("Um"), 1
                                    ).status_code, 200)
        listed = self.client.get("/api/prices/history",
                                 headers=self.headers)
        self.assertEqual(listed.get_json()["items"], [])
        # Limpar tudo também tombstona (não apaga fisicamente).
        cleared = self.client.delete("/api/prices/history",
                                     headers=self.other_headers)
        self.assertEqual(cleared.get_json()["count"], 1)
        with self.app.app_context():
            self.assertEqual(PriceHistory.query.count(), 2)
            self.assertEqual(SyncTombstone.query.filter_by(
                entity="price_history").count(), 2)

    # -- backup / restore ------------------------------------------------
    def _create_backup(self, headers=None):
        response = self.client.post("/api/admin/backup",
                                    headers=headers or self.headers)
        self.assertEqual(response.status_code, 201, response.get_json())
        return response.get_json()["backup"]["id"]

    def _restore(self, backup_id, headers=None):
        return self.client.post(
            f"/api/admin/backups/{backup_id}/restore",
            headers=headers or self.headers,
            json={"dry_run": False, "confirm": "RESTAURAR"})

    def test_backup_restore_with_same_ids_in_two_stores(self):
        self.assertEqual(self._sync(full_snapshot("Um"), 0).status_code,
                         200)
        self.assertEqual(self._sync(full_snapshot("Dois"), 0,
                                    headers=self.other_headers
                                    ).status_code, 200)
        backup_id = self._create_backup(headers=self.other_headers)
        # Muda a loja dois e restaura: volta ao backup, sem tocar a um.
        changed = full_snapshot("Dois")
        changed["clients"][0]["points"] = 777
        self.assertEqual(self._sync(changed, 1,
                                    headers=self.other_headers
                                    ).status_code, 200)
        restored = self._restore(backup_id,
                                 headers=self.other_headers)
        self.assertEqual(restored.status_code, 200, restored.get_json())
        report = restored.get_json()["report"]
        self.assertTrue(report["applied"])
        self.assertEqual(report["schema_version"], 2)
        with self.app.app_context():
            client = Client.query.filter_by(
                store_id=self.other_id, external_id="cli-1").one()
            self.assertEqual(client.points, 10)
            sale = Sale.query.filter_by(
                store_id=self.other_id, external_id="sale-1").one()
            self.assertEqual(sale.client_id, client.id)
            # Loja um intacta, ids internos continuam distintos.
            self.assertEqual(Client.query.count(), 2)
            self.assertEqual(len({c.id for c in Client.query.all()}), 2)

    def test_restore_does_not_undo_deletion_after_backup(self):
        self.assertEqual(self._sync(full_snapshot("Um"), 0).status_code,
                         200)
        backup_id = self._create_backup()  # backup na versão 1
        # Exclui o cliente DEPOIS do backup (applied_version=2).
        self.assertEqual(self._sync(
            {}, 1, deletions=[{"entity": "client", "id": "cli-1"}]
        ).status_code, 200)
        restored = self._restore(backup_id)
        self.assertEqual(restored.status_code, 200, restored.get_json())
        report = restored.get_json()["report"]
        self.assertEqual(report["tombstones_preserved"], 1)
        with self.app.app_context():
            client = Client.query.one()
            # Não ressuscitou nem desanonimizou.
            self.assertIsNotNone(client.deleted_at)
            self.assertEqual(client.nome, "Cliente excluído")
            self.assertIsNone(client.cpf)
            self.assertEqual(SyncTombstone.query.count(), 1)
            # O resto do backup voltou (produto ativo de novo).
            self.assertIsNone(Product.query.one().deleted_at)

    def test_restore_v1_backup_backfills_external_id(self):
        self.assertEqual(self._sync(full_snapshot("Um"), 0).status_code,
                         200)
        with self.app.app_context():
            document = build_backup_document(self.store_id)
        # Rebaixa o documento para v1: sem sync_tombstones e sem as
        # colunas da Etapa 3, checksums recalculados.
        document = copy.deepcopy(document)
        document["schema_version"] = 1
        document["tables"].pop("sync_tombstones")
        for table in document["tables"].values():
            for row in table["rows"]:
                row.pop("external_id", None)
                row.pop("deleted_at", None)
            table["checksum_sha256"] = checksum_of(table["rows"])
        document["checksum_sha256"] = checksum_of(
            {k: document[k] for k in
             ("kind", "schema_version", "store_id", "tables")})
        with self.app.app_context():
            from backend.backup import restore_backup_document
            report = restore_backup_document(
                document, self.store_id, dry_run=False)
            db.session.commit()
            self.assertEqual(report["schema_version"], 1)
            product = Product.query.one()
            self.assertEqual(product.external_id, product.id)
            self.assertEqual(product.external_id, "prod-1")

    def test_payload_stored_without_tombstoned_records(self):
        # O payload é o que a PWA lê: excluído não volta pela UI.
        self.assertEqual(self._sync(full_snapshot("Um"), 0).status_code,
                         200)
        self.assertEqual(self._sync(
            {}, 1, deletions=[{"entity": "client", "id": "cli-1"}]
        ).status_code, 200)
        # Snapshot antigo reenviando o cliente: relacional ignora e o
        # payload gravado também não o contém.
        self.assertEqual(self._sync(full_snapshot("Um"), 2
                                    ).status_code, 200)
        state = self.client.get("/api/state",
                                headers=self.headers).get_json()
        self.assertEqual(state["state"]["clients"], [])
        self.assertEqual(len(state["state"]["products"]), 1)

    def test_restore_preserves_crud_deletion_after_backup(self):
        # Deleção via CRUD não avança a versão do snapshot: a
        # preservação usa >= versão do backup.
        self.assertEqual(self._sync(full_snapshot("Um"), 0).status_code,
                         200)
        backup_id = self._create_backup()
        deleted = self.client.delete("/api/clients/cli-1",
                                     headers=self.headers)
        self.assertEqual(deleted.status_code, 200)
        restored = self._restore(backup_id)
        self.assertEqual(restored.status_code, 200, restored.get_json())
        self.assertEqual(
            restored.get_json()["report"]["tombstones_preserved"], 1)
        with self.app.app_context():
            self.assertEqual(Client.query.one().nome,
                             "Cliente excluído")
        # MVP usuários: restore trava a senha do admin e limita a
        # sessão à troca (403). Destrava pela CLI reset-password +
        # troca obrigatória, como em produção, e só então lê o state.
        blocked = self.client.get("/api/state", headers=self.headers)
        self.assertEqual(blocked.status_code, 403)
        self.assertEqual(blocked.get_json()["code"],
                         "MUST_CHANGE_PASSWORD")
        import re
        result = self.app.test_cli_runner().invoke(args=[
            "reset-password", "--store", "Loja Um",
            "--username", "admin"])
        self.assertEqual(result.exit_code, 0, result.output)
        temporary = re.search(
            r"obrigatória no primeiro login\): (\S+)",
            result.output).group(1)
        login = self.client.post("/api/auth/login", json={
            "username": "admin", "password": temporary,
            "store": "Loja Um"})
        self.assertEqual(login.status_code, 200)
        headers = {"Authorization":
                   f"Bearer {login.get_json()['access_token']}"}
        changed = self.client.post(
            "/api/auth/change-password", headers=headers, json={
                "current_password": temporary,
                "new_password": "senha-de-teste-nova"})
        self.assertEqual(changed.status_code, 200)
        state = self.client.get("/api/state",
                                headers=headers).get_json()
        self.assertEqual(state["state"]["clients"], [])

    def test_legacy_row_without_external_id_is_adopted(self):
        with self.app.app_context():
            db.session.add(Product(
                id="prod-legado", store_id=self.store_id,
                nome="Legado", code="111", preco=5, qtd=1,
                raw_data={}))
            db.session.commit()
        response = self._sync({"products": [
            {"id": "prod-legado", "nome": "Legado Atualizado",
             "code": "111", "preco": 6, "qtd": 2}]}, 0)
        self.assertEqual(response.status_code, 200, response.get_json())
        with self.app.app_context():
            product = Product.query.one()
            self.assertEqual(product.external_id, "prod-legado")
            self.assertEqual(product.nome, "Legado Atualizado")


class Migration0005TestCase(unittest.TestCase):
    """Migração 0005 sobre schema pré-Etapa 3 com dados (SQLite)."""

    def _load_migration(self):
        path = os.path.join(
            os.path.dirname(__file__), "..", "..", "migrations",
            "versions", "0005_store_identity_tombstones.py")
        spec = importlib.util.spec_from_file_location(
            "migration_0005", os.path.abspath(path))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def _run(self, module, direction):
        from alembic.migration import MigrationContext
        from alembic.operations import Operations
        with db.engine.begin() as connection:
            context = MigrationContext.configure(connection)
            with Operations.context(context):
                getattr(module, direction)()

    def test_upgrade_from_pre_etapa3_schema_with_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            uri = "sqlite:///" + os.path.join(tmp, "legacy.db")
            app = create_app({
                "TESTING": True,
                "SECRET_KEY": "test-secret-for-gst-market-tests-32-bytes",
                "JWT_SECRET_KEY":
                    "test-jwt-secret-for-gst-market-tests-32-bytes",
                "SQLALCHEMY_DATABASE_URI": uri,
            })
            client = app.test_client()
            migration = self._load_migration()
            with app.app_context():
                db.create_all()
                store = Store(name="Loja Legada")
                db.session.add(store)
                db.session.flush()
                store_id = store.id
                db.session.add(User(
                    store_id=store.id, username="admin", name="Admin",
                    password_hash=FAST_HASH, role="admin"))
                db.session.commit()

                # Volta ao schema pré-Etapa 3 e grava dado legado
                # (id local direto na PK, sem external_id).
                self._run(migration, "downgrade")
                import sqlalchemy as sa
                columns = {c["name"] for c in sa.inspect(
                    db.engine).get_columns("products")}
                self.assertNotIn("external_id", columns)
                self.assertNotIn("sync_tombstones",
                                 sa.inspect(db.engine).get_table_names())
                with db.engine.begin() as connection:
                    connection.execute(sa.text(
                        "INSERT INTO products (id, store_id, nome, code,"
                        " unit, preco, qtd, min_stock, sold, active,"
                        " raw_data, created_at, updated_at) VALUES"
                        " ('prod-1', :store, 'Arroz Legado', '7891',"
                        " 'UN', 10, 5, 0, 0, 1, '{}',"
                        " '2026-01-01 00:00:00', '2026-01-01 00:00:00')"),
                        {"store": store_id})

                # Upgrade duas vezes: segunda é no-op (idempotente).
                self._run(migration, "upgrade")
                self._run(migration, "upgrade")
                columns = {c["name"] for c in sa.inspect(
                    db.engine).get_columns("products")}
                self.assertIn("external_id", columns)
                self.assertIn("deleted_at", columns)
                self.assertIn("sync_tombstones",
                              sa.inspect(db.engine).get_table_names())
                db.session.expire_all()
                product = Product.query.one()
                self.assertEqual(product.external_id, "prod-1")
                self.assertIsNone(product.deleted_at)

                # Segunda loja com o mesmo id local agora sincroniza.
                other = Store(name="Outra Loja")
                db.session.add(other)
                db.session.flush()
                db.session.add(User(
                    store_id=other.id, username="admin-outro",
                    name="Outro", password_hash=FAST_HASH, role="admin"))
                db.session.commit()

            login = client.post("/api/auth/login", json={
                "username": "admin-outro", "password": "senha-de-teste"})
            self.assertEqual(login.status_code, 200, login.get_json())
            token = login.get_json()["access_token"]
            response = client.put(
                "/api/sync/snapshot",
                headers={"Authorization": f"Bearer {token}"},
                json={"state": {"products": [
                    {"id": "prod-1", "nome": "Arroz Outra Loja",
                     "code": "7891", "preco": 11, "qtd": 1}]},
                    "version": 0})
            self.assertEqual(response.status_code, 200,
                             response.get_json())
            with app.app_context():
                self.assertEqual(Product.query.count(), 2)
                db.session.remove()
                db.drop_all()


if __name__ == "__main__":
    unittest.main()
