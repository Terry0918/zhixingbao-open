from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[2]
TOOLS_DIR = PROJECT_ROOT / "tools"
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))


class PricingMigrationTests(unittest.TestCase):
    def test_dry_run_preserves_order_count_payload_and_paid_total_hash(self) -> None:
        from migrate_pricing_catalog import inspect_pricing_migration

        with tempfile.TemporaryDirectory(prefix="zhxb-pricing-migration-") as tmp:
            db_path = Path(tmp) / "zhxb.db"
            conn = sqlite3.connect(db_path)
            try:
                conn.execute(
                    "CREATE TABLE orders (order_id TEXT PRIMARY KEY, payload TEXT NOT NULL, "
                    "case_id TEXT, plan TEXT, status TEXT, parent_order_id TEXT, created_at INTEGER)"
                )
                rows = [
                    ("PAY_BASIC", {"order_id": "PAY_BASIC", "case_id": "CASE_A", "plan": "basic", "price": 49.0, "status": "paid"}),
                    ("PAY_PRO", {"order_id": "PAY_PRO", "case_id": "CASE_B", "plan": "pro", "price": 99.0, "status": "paid"}),
                    ("PAY_PENDING", {"order_id": "PAY_PENDING", "case_id": "CASE_C", "plan": "basic", "price": 49.0, "status": "awaiting_payment"}),
                ]
                for order_id, payload in rows:
                    conn.execute(
                        "INSERT INTO orders VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (order_id, json.dumps(payload), payload["case_id"], payload["plan"], payload["status"], None, 1),
                    )
                conn.commit()
                payload_before = conn.execute("SELECT order_id, payload FROM orders ORDER BY order_id").fetchall()
            finally:
                conn.close()

            result = inspect_pricing_migration(db_path, dry_run=True)

            conn = sqlite3.connect(db_path)
            try:
                payload_after = conn.execute("SELECT order_id, payload FROM orders ORDER BY order_id").fetchall()
            finally:
                conn.close()
            self.assertTrue(result["dry_run"])
            self.assertEqual(3, result["orders_before"])
            self.assertEqual(result["orders_before"], result["orders_after"])
            self.assertEqual(result["paid_total_sha256_before"], result["paid_total_sha256_after"])
            self.assertEqual(2, result["entitlements_to_create"])
            self.assertEqual(payload_before, payload_after)


if __name__ == "__main__":
    unittest.main()
