from __future__ import annotations

import sys
import asyncio
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException


APP_DIR = Path(__file__).resolve().parents[1]
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import api_pay  # noqa: E402
import api_report  # noqa: E402


class PaymentReleaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.case_id = "TEST_PAYMENT_RELEASE_CASE"
        self.order_ids: list[str] = []
        api_pay.CASE_STORE[self.case_id] = {
            "case_id": self.case_id,
            "subject_name": "测试付款权限有限公司",
            "client_name": "测试付款权限有限公司",
        }

    def tearDown(self) -> None:
        api_pay.CASE_STORE.pop(self.case_id, None)
        for order_id in self.order_ids:
            api_pay.ORDER_STORE.pop(order_id, None)

    def test_create_order_waits_for_real_payment_review(self) -> None:
        with patch.object(api_pay, "persist_order"), patch.object(api_pay, "persist_case"):
            order = api_pay.create_pay(api_pay.PayIn(plan="basic", case_id=self.case_id))

        self.order_ids.append(order.order_id)
        self.assertEqual("awaiting_payment", order.status)
        self.assertTrue(order.order_id.startswith("PAY_basic_"))
        self.assertNotIn("demo", order.msg.lower())

    def test_unpaid_request_cannot_read_json_report(self) -> None:
        with patch.object(api_report, "build_report") as build_report:
            with self.assertRaises(HTTPException) as caught:
                api_report.get_report(self.case_id, order_id=None)

        self.assertEqual(402, caught.exception.status_code)
        self.assertEqual("payment_required", caught.exception.detail["code"])
        build_report.assert_not_called()

    def test_unpaid_request_cannot_download_html_or_pdf(self) -> None:
        pending_order = "PAY_basic_PENDING"
        self.order_ids.append(pending_order)
        api_pay.ORDER_STORE[pending_order] = {
            "order_id": pending_order,
            "case_id": self.case_id,
            "plan": "basic",
            "status": "proof_submitted",
        }

        for endpoint in (api_report.download, api_report.download_pdf):
            with self.subTest(endpoint=endpoint.__name__):
                with patch.object(api_report, "build_report") as build_report:
                    with self.assertRaises(HTTPException) as caught:
                        endpoint(self.case_id, order_id=pending_order)
                self.assertEqual(402, caught.exception.status_code)
                build_report.assert_not_called()

    def test_paid_order_from_another_case_is_rejected(self) -> None:
        foreign_order = "PAY_pro_FOREIGN"
        self.order_ids.append(foreign_order)
        api_pay.ORDER_STORE[foreign_order] = {
            "order_id": foreign_order,
            "case_id": "ANOTHER_CASE",
            "plan": "pro",
            "status": "paid",
        }

        with patch.object(api_report, "build_report") as build_report:
            with self.assertRaises(HTTPException) as caught:
                api_report.get_report(self.case_id, order_id=foreign_order)

        self.assertEqual(403, caught.exception.status_code)
        build_report.assert_not_called()

    def test_submitting_proof_does_not_unlock_report_until_approved(self) -> None:
        order_id = "PAY_basic_PROOF"
        self.order_ids.append(order_id)
        api_pay.ORDER_STORE[order_id] = {
            "order_id": order_id,
            "case_id": self.case_id,
            "plan": "basic",
            "price": 49.0,
            "status": "awaiting_payment",
            "expires_at": 4102444800,
        }
        submit = getattr(api_pay, "submit_payment_proof", None)
        self.assertTrue(callable(submit), "payment proof submission service is missing")

        with patch.object(api_pay, "persist_order"):
            result = asyncio.run(submit(
                order_id=order_id,
                payer="张三",
                paid_at="2026-07-28 20:30",
                transfer_tail="1234",
                proof=None,
            ))

        self.assertEqual("proof_submitted", result["status"])
        with self.assertRaises(HTTPException) as caught:
            api_report.get_report(self.case_id, order_id=order_id)
        self.assertEqual(402, caught.exception.status_code)

    def test_only_reviewed_exact_amount_marks_order_paid(self) -> None:
        order_id = "PAY_basic_REVIEW"
        self.order_ids.append(order_id)
        api_pay.ORDER_STORE[order_id] = {
            "order_id": order_id,
            "case_id": self.case_id,
            "plan": "basic",
            "price": 49.0,
            "status": "proof_submitted",
            "proof": {"payer": "张三", "transfer_tail": "1234"},
        }
        review = getattr(api_pay, "review_payment", None)
        self.assertTrue(callable(review), "payment review service is missing")

        with self.assertRaises(HTTPException) as caught:
            review(order_id, action="approve", confirmed_amount=48.0, reviewer="示例律师")
        self.assertEqual(409, caught.exception.status_code)
        self.assertEqual("proof_submitted", api_pay.ORDER_STORE[order_id]["status"])

        with patch.object(api_pay, "persist_order"):
            approved = review(order_id, action="approve", confirmed_amount=49.0, reviewer="示例律师")
        self.assertEqual("paid", approved["status"])
        self.assertEqual("示例律师", approved["reviewed_by"])

    def test_upgrade_requires_paid_basic_parent_and_creates_50_yuan_order(self) -> None:
        source_id = "PAY_basic_UPGRADE"
        self.order_ids.append(source_id)
        api_pay.ORDER_STORE[source_id] = {
            "order_id": source_id,
            "case_id": self.case_id,
            "plan": "basic",
            "price": 49.0,
            "status": "proof_submitted",
        }
        with self.assertRaises(HTTPException) as caught:
            api_pay.upgrade(api_pay.UpgradeIn(order_id=source_id, target="pro"))
        self.assertEqual(409, caught.exception.status_code)

        api_pay.ORDER_STORE[source_id]["status"] = "paid"
        with patch.object(api_pay, "persist_order"), patch.object(api_pay, "persist_upgrade"):
            upgraded = api_pay.upgrade(api_pay.UpgradeIn(order_id=source_id, target="pro"))
        self.order_ids.append(upgraded.new_order_id)
        self.assertEqual(50.0, upgraded.delta)
        self.assertEqual("awaiting_payment", upgraded.status)
        self.assertTrue(upgraded.new_order_id.startswith("PAY_UPG_pro_"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
