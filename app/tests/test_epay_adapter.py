from __future__ import annotations

import hashlib
import os
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException
from fastapi import FastAPI
from fastapi.testclient import TestClient


APP_DIR = Path(__file__).resolve().parents[1]
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import api_pay  # noqa: E402


def _sign(params: dict[str, str], key: str) -> str:
    canonical = "&".join(
        f"{name}={params[name]}"
        for name in sorted(params)
        if name not in {"sign", "sign_type"} and params[name] not in (None, "")
    )
    return hashlib.md5((canonical + key).encode("utf-8")).hexdigest()


class EpayAdapterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.audit_patcher = patch.object(api_pay, "_payment_audit")
        self.audit_mock = self.audit_patcher.start()
        self.case_id = "TEST_EPAY_CASE"
        self.order_id = "PAY_basic_EPAY"
        api_pay.CASE_STORE[self.case_id] = {
            "case_id": self.case_id,
            "company_name": "易支付测试有限公司",
        }
        api_pay.ORDER_STORE[self.order_id] = {
            "order_id": self.order_id,
            "case_id": self.case_id,
            "plan": "basic",
            "plan_name": "49元初筛报告",
            "price": 49.0,
            "status": "awaiting_payment",
        }
        self.env = {
            "EPAY_ENABLED": "true",
            "EPAY_API_BASE": "https://www.ezfpy.cn",
            "EPAY_PID": "TEST_PID",
            "EPAY_KEY": "TEST_SECRET_ONLY_FOR_UNIT_TESTS",
            "ZHXB_PUBLIC_BASE_URL": "https://app.example.test",
        }

    def tearDown(self) -> None:
        self.audit_patcher.stop()
        api_pay.CASE_STORE.pop(self.case_id, None)
        api_pay.ORDER_STORE.pop(self.order_id, None)

    def _callback(self, **overrides: str) -> dict[str, str]:
        params = {
            "pid": self.env["EPAY_PID"],
            "trade_no": "EPAY_TRADE_001",
            "out_trade_no": self.order_id,
            "type": "wxpay",
            "name": "49元初筛报告",
            "money": "49.00",
            "trade_status": "TRADE_SUCCESS",
            "sign_type": "MD5",
        }
        params.update(overrides)
        params["sign"] = _sign(params, self.env["EPAY_KEY"])
        return params

    def test_checkout_uses_server_order_and_never_returns_secret(self) -> None:
        with patch.dict(os.environ, self.env, clear=False), patch.object(api_pay, "persist_order"):
            result = api_pay.create_epay_checkout(self.order_id, "wxpay")

        self.assertEqual("https://www.ezfpy.cn/submit.php", result["gateway"])
        self.assertEqual("49.00", result["params"]["money"])
        self.assertEqual(self.order_id, result["params"]["out_trade_no"])
        self.assertEqual("https://app.example.test/api/pay/callback/epay", result["params"]["notify_url"])
        self.assertEqual("MD5", result["params"]["sign_type"])
        self.assertNotIn(self.env["EPAY_KEY"], repr(result))
        self.assertRegex(result["params"]["sign"], r"^[0-9a-f]{32}$")

    def test_placeholder_or_disabled_config_cannot_create_checkout(self) -> None:
        bad_env = {**self.env, "EPAY_KEY": "YOUR_EPAY_KEY"}
        with patch.dict(os.environ, bad_env, clear=False):
            with self.assertRaises(HTTPException) as caught:
                api_pay.create_epay_checkout(self.order_id, "wxpay")
        self.assertEqual(503, caught.exception.status_code)

    def test_valid_callback_marks_order_paid_once(self) -> None:
        callback = self._callback()
        api_pay.ORDER_STORE[self.order_id]["payment_method"] = "epay_v1"
        with patch.dict(os.environ, self.env, clear=False), patch.object(api_pay, "persist_order") as persist:
            first = api_pay.process_epay_notification(callback)
            second = api_pay.process_epay_notification(callback)

        self.assertEqual("success", first["ack"])
        self.assertFalse(first["idempotent"])
        self.assertTrue(second["idempotent"])
        self.assertEqual(1, persist.call_count)
        order = api_pay.ORDER_STORE[self.order_id]
        self.assertEqual("paid", order["status"])
        self.assertEqual("epay_v1", order["payment_method"])
        self.assertEqual("EPAY_TRADE_001", order["channel_trade_no"])

    def test_bad_signature_or_amount_never_unlocks(self) -> None:
        cases = [
            {**self._callback(), "sign": "0" * 32},
            self._callback(money="48.00"),
        ]
        for callback in cases:
            with self.subTest(callback=callback["money"]), patch.dict(os.environ, self.env, clear=False):
                api_pay.ORDER_STORE[self.order_id]["status"] = "awaiting_payment"
                with self.assertRaises(HTTPException):
                    api_pay.process_epay_notification(callback)
                self.assertEqual("awaiting_payment", api_pay.ORDER_STORE[self.order_id]["status"])

    def test_browser_return_is_read_only(self) -> None:
        callback = self._callback()
        with patch.dict(os.environ, self.env, clear=False), patch.object(api_pay, "persist_order") as persist:
            result = api_pay.process_epay_return(callback)

        self.assertEqual("awaiting_payment", api_pay.ORDER_STORE[self.order_id]["status"])
        persist.assert_not_called()
        self.assertIn(self.order_id, result["next_url"])
        self.assertIn(self.case_id, result["next_url"])

    def test_http_checkout_and_callback_routes(self) -> None:
        app = FastAPI()
        app.include_router(api_pay.router, prefix="/api/pay")
        client = TestClient(app)
        with patch.dict(os.environ, self.env, clear=False), patch.object(api_pay, "persist_order"):
            checkout = client.post(
                f"/api/pay/{self.order_id}/epay-checkout",
                json={"pay_type": "wxpay"},
            )
            self.assertEqual(200, checkout.status_code)
            self.assertNotIn(self.env["EPAY_KEY"], checkout.text)

            callback = client.get("/api/pay/callback/epay", params=self._callback())
            self.assertEqual(200, callback.status_code)
            self.assertEqual("success", callback.text)
        self.assertEqual("paid", api_pay.ORDER_STORE[self.order_id]["status"])

    def test_persistence_failure_never_leaves_memory_order_paid(self) -> None:
        callback = self._callback()
        api_pay.ORDER_STORE[self.order_id]["payment_method"] = "epay_v1"
        with patch.dict(os.environ, self.env, clear=False), patch.object(
            api_pay, "persist_order", side_effect=OSError("disk full")
        ):
            with self.assertRaises(OSError):
                api_pay.process_epay_notification(callback)

        self.assertEqual("awaiting_payment", api_pay.ORDER_STORE[self.order_id]["status"])
        self.assertNotIn("channel_trade_no", api_pay.ORDER_STORE[self.order_id])

    def test_expired_order_cannot_checkout_or_unlock(self) -> None:
        api_pay.ORDER_STORE[self.order_id]["expires_at"] = int(time.time()) - 1
        api_pay.ORDER_STORE[self.order_id]["payment_method"] = "epay_v1"
        with patch.dict(os.environ, self.env, clear=False), patch.object(api_pay, "persist_order"):
            with self.assertRaises(HTTPException) as checkout_error:
                api_pay.create_epay_checkout(self.order_id, "wxpay")
            self.assertEqual(410, checkout_error.exception.status_code)

            api_pay.ORDER_STORE[self.order_id]["status"] = "awaiting_payment"
            with self.assertRaises(HTTPException) as callback_error:
                api_pay.process_epay_notification(self._callback())
            self.assertEqual(410, callback_error.exception.status_code)
        self.assertNotEqual("paid", api_pay.ORDER_STORE[self.order_id]["status"])

    def test_channel_trade_number_cannot_unlock_two_orders(self) -> None:
        second_order_id = "PAY_basic_EPAY_SECOND"
        api_pay.ORDER_STORE[self.order_id]["payment_method"] = "epay_v1"
        api_pay.ORDER_STORE[second_order_id] = {
            **api_pay.ORDER_STORE[self.order_id],
            "order_id": second_order_id,
        }
        try:
            with patch.dict(os.environ, self.env, clear=False), patch.object(api_pay, "persist_order"):
                api_pay.process_epay_notification(self._callback())
                with self.assertRaises(HTTPException) as caught:
                    api_pay.process_epay_notification(
                        self._callback(out_trade_no=second_order_id)
                    )
            self.assertEqual(409, caught.exception.status_code)
            self.assertEqual("awaiting_payment", api_pay.ORDER_STORE[second_order_id]["status"])
        finally:
            api_pay.ORDER_STORE.pop(second_order_id, None)

    def test_failed_and_successful_callbacks_are_audited(self) -> None:
        api_pay.ORDER_STORE[self.order_id]["payment_method"] = "epay_v1"
        self.audit_mock.reset_mock()
        with patch.dict(os.environ, self.env, clear=False), patch.object(api_pay, "persist_order"):
            with self.assertRaises(HTTPException):
                api_pay.process_epay_notification({**self._callback(), "sign": "0" * 32})
            api_pay.process_epay_notification(self._callback())

        outcomes = [call.args[0] for call in self.audit_mock.call_args_list]
        self.assertIn("epay_callback_rejected", outcomes)
        self.assertIn("epay_callback_accepted", outcomes)


if __name__ == "__main__":
    unittest.main(verbosity=2)
