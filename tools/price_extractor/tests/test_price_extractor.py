import sys
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from price_extractor import (build_entries, dedupe, normalize_item, pack_size,
                             parse_price, stable_id, unit_price, valid_ean,
                             validate_upload_entries)


class PriceExtractorTests(unittest.TestCase):
    def test_parse_brazilian_prices(self):
        self.assertEqual(parse_price("R$ 19,90"), Decimal("19.90"))
        self.assertEqual(parse_price("1.299,90"), Decimal("1299.90"))
        self.assertEqual(parse_price("1.299"), Decimal("1299.00"))
        self.assertEqual(parse_price("12.99"), Decimal("12.99"))
        self.assertIsNone(parse_price(True))
        self.assertIsNone(parse_price("ilegível"))

    def test_ean_checksum(self):
        self.assertEqual(valid_ean("7894900011517"), "7894900011517")
        self.assertIsNone(valid_ean("7894900011518"))

    def test_normalize_item_rejects_invalid_and_clamps_confidence(self):
        self.assertIsNone(normalize_item({"nome": "Arroz", "preco": 0}))
        item = normalize_item({"nome": "Arroz 5kg", "preco": "29,90", "confianca": 1.5})
        self.assertEqual(item["preco"], Decimal("29.90"))
        self.assertEqual(item["confianca"], 1.0)

    def test_unit_price_for_mass_and_volume(self):
        self.assertEqual(pack_size("Arroz tipo 1 5kg"), ("mass", Decimal("5000")))
        self.assertEqual(unit_price("Arroz 5kg", Decimal("30.00")), {"base": "kg", "value": 6.0})
        self.assertEqual(unit_price("Leite 1L", Decimal("5.49")), {"base": "l", "value": 5.49})

    def test_dedupe_uses_name_price_and_ean(self):
        item = normalize_item({"nome": "Arroz 5kg", "preco": "29,90"})
        self.assertEqual(len(dedupe([item, dict(item)])), 1)

    def test_upload_validation_requires_store_city_and_valid_source_type(self):
        item = normalize_item({"nome": "Arroz 5kg", "preco": "29,90", "confianca": 0.99})
        observed = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)
        entry = build_entries([item], "Mercado Exemplo", "Franca", "competitor", observed)[0]
        self.assertEqual(validate_upload_entries([entry]), [entry])
        invalid = dict(entry)
        invalid["observedCity"] = ""
        with self.assertRaisesRegex(ValueError, "sem cidade"):
            validate_upload_entries([invalid])

    def test_payload_matches_existing_price_history_contract(self):
        item = normalize_item({"nome": "Arroz 5kg", "preco": "29,90", "confianca": 0.99})
        observed = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)
        entry = build_entries([item], "Mercado Exemplo", "Franca", "competitor", observed, "vision-test")[0]
        self.assertLessEqual(len(entry["id"]), 100)
        self.assertEqual(entry["productName"], "Arroz 5kg")
        self.assertEqual(entry["price"], 29.9)
        self.assertEqual(entry["source"], "Mercado Exemplo")
        self.assertEqual(entry["sourceType"], "competitor")
        self.assertEqual(entry["observedCity"], "Franca")
        self.assertEqual(entry["date"], observed.isoformat())
        self.assertEqual(entry["unitPrice"], {"base": "kg", "value": 5.98})
        self.assertEqual(stable_id("Mercado Exemplo", "Franca", item, observed), entry["id"])


if __name__ == "__main__":
    unittest.main()
