from __future__ import annotations

import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch


APP_DIR = Path(__file__).resolve().parents[1]
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))


class GatewayStateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory(prefix="zhxb-gateway-state-")
        self.env = patch.dict(os.environ, {
            "ZHXB_GATEWAY_STATE_DB": str(Path(self.temp_dir.name) / "gateway.db")
        }, clear=False)
        self.env.start()

    def tearDown(self) -> None:
        self.env.stop()
        self.temp_dir.cleanup()

    def test_concurrent_budget_claims_are_atomic(self) -> None:
        from gateway_state import claim_gateway

        barrier = threading.Barrier(10)
        results = []
        errors = []

        def worker(index: int) -> None:
            try:
                barrier.wait(timeout=2)
                results.append(claim_gateway(
                    idempotency_key=f"admin-{index}",
                    authorization_reference="admin:test-budget",
                    order_id="",
                    case_id="",
                    plan="pro",
                    cost=6,
                    budget=35,
                ))
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(index,)) for index in range(10)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(5)

        self.assertEqual([], errors)
        self.assertEqual(5, sum(result["action"] == "execute" for result in results))
        self.assertEqual(5, sum(result["action"] == "denied" for result in results))

    def test_pending_claim_is_not_retried_after_restart_window(self) -> None:
        from gateway_state import claim_gateway, mark_gateway_inflight

        values = {
            "idempotency_key": "same-request",
            "authorization_reference": "PAY_TEST",
            "order_id": "PAY_TEST",
            "case_id": "CASE_TEST",
            "plan": "basic",
            "cost": 5,
            "budget": 10,
        }
        first = claim_gateway(**values)
        mark_gateway_inflight("same-request")
        second = claim_gateway(**values)

        self.assertEqual("execute", first["action"])
        self.assertEqual("uncertain", second["action"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
