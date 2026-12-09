from __future__ import annotations

import os
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch


APP_DIR = Path(__file__).resolve().parents[1]
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))


class ProductCatalogTests(unittest.TestCase):
    def test_v2_catalog_prices_plans_and_entitlements(self) -> None:
        from product_catalog import get_catalog

        catalog = get_catalog("v2")

        self.assertEqual(0, catalog["name_free"].price_fen)
        self.assertEqual(100, catalog["identity_1"].price_fen)
        self.assertEqual((900, "basic"), (
            catalog["screening_9"].price_fen,
            catalog["screening_9"].report_plan,
        ))
        self.assertEqual((4900, "pro"), (
            catalog["full_49"].price_fen,
            catalog["full_49"].report_plan,
        ))
        self.assertEqual(15, catalog["interpret_99"].consult_minutes)
        self.assertIn("consult:15m", catalog["interpret_99"].entitlements)
        self.assertEqual(120, catalog["strategy_399"].consult_minutes)
        self.assertIn("strategy:checklist", catalog["strategy_399"].entitlements)

    def test_catalog_switch_defaults_to_v1_and_accepts_v2(self) -> None:
        from product_catalog import active_catalog_version

        original = os.environ.get("ZHXB_PRICING_CATALOG")
        try:
            os.environ.pop("ZHXB_PRICING_CATALOG", None)
            self.assertEqual("v1", active_catalog_version())
            os.environ["ZHXB_PRICING_CATALOG"] = "v2"
            self.assertEqual("v2", active_catalog_version())
            os.environ["ZHXB_PRICING_CATALOG"] = "invalid"
            with self.assertRaises(ValueError):
                active_catalog_version()
        finally:
            if original is None:
                os.environ.pop("ZHXB_PRICING_CATALOG", None)
            else:
                os.environ["ZHXB_PRICING_CATALOG"] = original

    def test_same_case_real_payments_reduce_server_quote(self) -> None:
        from product_catalog import quote_upgrade

        orders = {
            "PAY_IDENTITY": {
                "order_id": "PAY_IDENTITY",
                "case_id": "CASE_A",
                "status": "paid",
                "payable_fen": 100,
                "paid_fen": 100,
                "non_revenue": False,
            },
            "PAY_OTHER_CASE": {
                "order_id": "PAY_OTHER_CASE",
                "case_id": "CASE_B",
                "status": "paid",
                "paid_fen": 4900,
                "non_revenue": False,
            },
            "PAY_DEMO_CODE": {
                "order_id": "PAY_DEMO_CODE",
                "case_id": "CASE_A",
                "status": "paid",
                "paid_fen": 4900,
                "non_revenue": True,
            },
        }

        quote = quote_upgrade("CASE_A", "screening_9", orders, catalog_version="v2")

        self.assertEqual(900, quote.list_price_fen)
        self.assertEqual(100, quote.credited_fen)
        self.assertEqual(800, quote.payable_fen)
        self.assertEqual(("PAY_IDENTITY",), quote.credit_order_ids)

    def test_existing_higher_entitlement_rejects_duplicate_or_downgrade_quote(self) -> None:
        from product_catalog import ProductAlreadyOwnedError, quote_upgrade

        orders = {
            "PAY_FULL": {
                "order_id": "PAY_FULL",
                "case_id": "CASE_A",
                "sku": "full_49",
                "catalog_version": "v2",
                "status": "paid",
                "paid_fen": 4900,
            },
        }

        for target_sku in ("identity_1", "screening_9", "full_49"):
            with self.subTest(target_sku=target_sku):
                with self.assertRaises(ProductAlreadyOwnedError):
                    quote_upgrade("CASE_A", target_sku, orders, catalog_version="v2")

    def test_full_report_promotion_is_only_exposed_inside_configured_window(self) -> None:
        from product_catalog import public_catalog_items

        environment = {
            "ZHXB_FULL_49_PROMO_START": "2026-07-01T00:00:00+08:00",
            "ZHXB_FULL_49_PROMO_END": "2026-08-31T23:59:59+08:00",
        }
        with patch.dict(os.environ, environment, clear=False):
            active = public_catalog_items(
                "v2", now=datetime(2026, 7, 31, 0, 0, tzinfo=timezone.utc)
            )
            expired = public_catalog_items(
                "v2", now=datetime(2026, 9, 1, 0, 0, tzinfo=timezone.utc)
            )

        active_full = next(item for item in active if item["key"] == "full_49")
        expired_full = next(item for item in expired if item["key"] == "full_49")
        self.assertEqual(9900, active_full["display_list_price_fen"])
        self.assertTrue(active_full["promotion_active"])
        self.assertIsNone(expired_full["display_list_price_fen"])
        self.assertFalse(expired_full["promotion_active"])

    def test_historical_orders_keep_their_paid_value_and_rights(self) -> None:
        from product_catalog import normalize_order_product

        old_basic = normalize_order_product({
            "order_id": "PAY_basic_OLD",
            "case_id": "CASE_A",
            "plan": "basic",
            "price": 49.0,
            "status": "paid",
        })
        old_pro = normalize_order_product({
            "order_id": "PAY_pro_OLD",
            "case_id": "CASE_A",
            "plan": "pro",
            "price": 99.0,
            "status": "paid",
        })

        self.assertEqual(("screening_9", 4900), (old_basic["sku"], old_basic["paid_fen"]))
        self.assertIn("report:basic", old_basic["entitlements"])
        self.assertEqual(("interpret_99", 9900), (old_pro["sku"], old_pro["paid_fen"]))
        self.assertIn("report:pro", old_pro["entitlements"])
        self.assertIn("consult:15m", old_pro["entitlements"])


if __name__ == "__main__":
    unittest.main()
