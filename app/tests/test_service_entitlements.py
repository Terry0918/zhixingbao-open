from __future__ import annotations

import sys
import threading
import time
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch


APP_DIR = Path(__file__).resolve().parents[1]
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))


class ServiceEntitlementTests(unittest.TestCase):
    def setUp(self) -> None:
        from service_entitlements import SERVICE_ENTITLEMENT_STORE

        SERVICE_ENTITLEMENT_STORE.clear()

    def test_paid_interpret_order_creates_one_consult_entitlement(self) -> None:
        from service_entitlements import create_entitlements_for_paid_order

        order = {
            "order_id": "PAY_INTERPRET",
            "case_id": "CASE_A",
            "sku": "interpret_99",
            "catalog_version": "v2",
            "status": "paid",
        }
        with patch("service_entitlements.persist_service_entitlement"):
            first = create_entitlements_for_paid_order(order, now=1_700_000_000)
            second = create_entitlements_for_paid_order(order, now=1_700_000_010)

        self.assertEqual(first, second)
        consults = [item for item in first if item["entitlement_type"] == "consult:15m"]
        self.assertEqual(1, len(consults))
        self.assertEqual(30 * 86400, consults[0]["expires_at"] - consults[0]["created_at"])

    def test_strategy_order_has_120_minutes_and_60_day_expiry(self) -> None:
        from service_entitlements import create_entitlements_for_paid_order

        order = {
            "order_id": "PAY_STRATEGY",
            "case_id": "CASE_A",
            "sku": "strategy_399",
            "catalog_version": "v2",
            "status": "paid",
        }
        with patch("service_entitlements.persist_service_entitlement"):
            items = create_entitlements_for_paid_order(order, now=1_700_000_000)

        consult = next(item for item in items if item["entitlement_type"] == "consult:120m")
        self.assertEqual(120, consult["payload"]["minutes"])
        self.assertEqual(60 * 86400, consult["expires_at"] - consult["created_at"])
        self.assertTrue(any(item["entitlement_type"] == "strategy:checklist" for item in items))

    def test_entitlement_state_machine_rejects_duplicate_consumption(self) -> None:
        from service_entitlements import (
            SERVICE_ENTITLEMENT_STORE,
            EntitlementTransitionError,
            transition_entitlement,
        )

        entitlement_id = "ENT_TEST"
        SERVICE_ENTITLEMENT_STORE[entitlement_id] = {
            "entitlement_id": entitlement_id,
            "case_id": "CASE_A",
            "source_order_id": "PAY_A",
            "entitlement_type": "consult:15m",
            "status": "available",
            "payload": {"minutes": 15},
            "created_at": 1_700_000_000,
            "updated_at": 1_700_000_000,
            "expires_at": 1_800_000_000,
        }
        with patch("service_entitlements.persist_service_entitlement"):
            booked = transition_entitlement(entitlement_id, "booked", now=1_700_000_100)
            completed = transition_entitlement(
                entitlement_id, "completed", now=1_700_000_200,
                delivery_summary="已完成报告解读",
            )
            with self.assertRaises(EntitlementTransitionError):
                transition_entitlement(entitlement_id, "booked", now=1_700_000_300)

        self.assertEqual("booked", booked["status"])
        self.assertEqual("completed", completed["status"])
        self.assertEqual("已完成报告解读", completed["payload"]["delivery_summary"])

    def test_strategy_deliverable_can_complete_directly_with_a_summary(self) -> None:
        from service_entitlements import (
            SERVICE_ENTITLEMENT_STORE,
            EntitlementTransitionError,
            transition_entitlement,
        )

        entitlement_id = "ENT_STRATEGY"
        SERVICE_ENTITLEMENT_STORE[entitlement_id] = {
            "entitlement_id": entitlement_id,
            "case_id": "CASE_A",
            "source_order_id": "PAY_STRATEGY",
            "entitlement_type": "strategy:checklist",
            "status": "available",
            "payload": {"deliverable": "咨询纪要 + 诉讼策略建议清单"},
            "created_at": 1_700_000_000,
            "updated_at": 1_700_000_000,
            "expires_at": 1_800_000_000,
        }

        with patch("service_entitlements.persist_service_entitlement"):
            with self.assertRaisesRegex(EntitlementTransitionError, "交付摘要"):
                transition_entitlement(entitlement_id, "completed", now=1_700_000_100)
            completed = transition_entitlement(
                entitlement_id,
                "completed",
                now=1_700_000_200,
                delivery_summary="已交付咨询纪要和策略建议清单",
            )

        self.assertEqual("completed", completed["status"])
        self.assertEqual("已交付咨询纪要和策略建议清单", completed["payload"]["delivery_summary"])

    def test_unpaid_order_creates_no_entitlement(self) -> None:
        from service_entitlements import create_entitlements_for_paid_order

        with patch("service_entitlements.persist_service_entitlement") as persist:
            result = create_entitlements_for_paid_order({
                "order_id": "PAY_PENDING",
                "case_id": "CASE_A",
                "sku": "interpret_99",
                "catalog_version": "v2",
                "status": "awaiting_payment",
            })

        self.assertEqual([], result)
        persist.assert_not_called()

    def test_paid_consult_booking_consumes_entitlement_once(self) -> None:
        import api_pay
        from service_entitlements import SERVICE_ENTITLEMENT_STORE, create_entitlements_for_paid_order

        case_id = "CASE_BOOKED_CONSULT"
        order_id = "PAY_BOOKED_CONSULT"
        api_pay.CASE_STORE[case_id] = {"case_id": case_id}
        api_pay.ORDER_STORE[order_id] = {
            "order_id": order_id, "case_id": case_id, "sku": "interpret_99",
            "catalog_version": "v2", "plan": "pro", "status": "paid",
        }
        appointment_date = (date.today() + timedelta(days=1)).isoformat()
        body = api_pay.ConsultIn(
            case_id=case_id, order_id=order_id, name="张三", phone="13800138000",
            appointment_date=appointment_date, appointment_slot="14:00-18:00",
            location="东莞市",
        )
        try:
            with patch("service_entitlements.persist_service_entitlement"), patch.object(
                api_pay, "persist_consult"
            ):
                create_entitlements_for_paid_order(api_pay.ORDER_STORE[order_id], now=1_800_000_000)
                first = api_pay.book_consult(body)
                with self.assertRaises(Exception):
                    api_pay.book_consult(body)
            consult = next(
                item for item in SERVICE_ENTITLEMENT_STORE.values()
                if item["entitlement_type"] == "consult:15m"
            )
            self.assertEqual("booked", consult["status"])
            self.assertEqual("booked", first.status)
        finally:
            api_pay.CASE_STORE.pop(case_id, None)
            api_pay.ORDER_STORE.pop(order_id, None)

    def test_booking_persistence_failure_keeps_entitlement_available(self) -> None:
        import api_pay
        from service_entitlements import SERVICE_ENTITLEMENT_STORE

        case_id = "CASE_BOOKING_WRITE_FAIL"
        order_id = "PAY_BOOKING_WRITE_FAIL"
        entitlement_id = "ENT_BOOKING_WRITE_FAIL"
        target_date = (date.today() + timedelta(days=1)).isoformat()
        api_pay.CASE_STORE[case_id] = {"case_id": case_id}
        api_pay.ORDER_STORE[order_id] = {
            "order_id": order_id,
            "case_id": case_id,
            "sku": "interpret_99",
            "catalog_version": "v2",
            "status": "paid",
        }
        SERVICE_ENTITLEMENT_STORE[entitlement_id] = {
            "entitlement_id": entitlement_id,
            "case_id": case_id,
            "source_order_id": order_id,
            "entitlement_type": "consult:15m",
            "status": "available",
            "payload": {"minutes": 15},
            "created_at": 1_800_000_000,
            "updated_at": 1_800_000_000,
            "expires_at": 4_102_444_800,
        }
        body = api_pay.ConsultIn(
            case_id=case_id,
            order_id=order_id,
            name="张三",
            phone="13800138000",
            appointment_date=target_date,
            appointment_slot="14:00-18:00",
            location="东莞市",
        )
        original_consults = list(api_pay.CONSULT_STORE)
        try:
            with patch.object(api_pay, "persist_consult", side_effect=OSError("database unavailable")):
                with self.assertRaises(OSError):
                    api_pay.book_consult(body)

            self.assertEqual("available", SERVICE_ENTITLEMENT_STORE[entitlement_id]["status"])
            self.assertEqual(original_consults, api_pay.CONSULT_STORE)
        finally:
            api_pay.CASE_STORE.pop(case_id, None)
            api_pay.ORDER_STORE.pop(order_id, None)
            SERVICE_ENTITLEMENT_STORE.pop(entitlement_id, None)
            api_pay.CONSULT_STORE[:] = original_consults

    def test_report_only_order_creates_lead_not_purchased_consultation(self) -> None:
        import api_pay

        case_id = "CASE_REPORT_ONLY"
        order_id = "PAY_REPORT_ONLY"
        api_pay.CASE_STORE[case_id] = {"case_id": case_id}
        api_pay.ORDER_STORE[order_id] = {
            "order_id": order_id, "case_id": case_id, "sku": "full_49",
            "catalog_version": "v2", "plan": "pro", "status": "paid",
        }
        body = api_pay.ConsultIn(
            case_id=case_id, order_id=order_id, name="张三", phone="13800138000",
            preferred_time="明天下午", location="东莞市",
        )
        try:
            with patch.object(api_pay, "persist_consult") as persist:
                result = api_pay.book_consult(body)
            record = persist.call_args.args[1]
            self.assertEqual("lead_received", result.status)
            self.assertIs(False, record["purchased_consultation"])
            self.assertNotIn("entitlement_id", record)
        finally:
            api_pay.CASE_STORE.pop(case_id, None)
            api_pay.ORDER_STORE.pop(order_id, None)

    def test_booked_entitlement_can_be_rescheduled_without_creating_another(self) -> None:
        from service_entitlements import SERVICE_ENTITLEMENT_STORE, transition_entitlement

        entitlement_id = "ENT_RESCHEDULE"
        SERVICE_ENTITLEMENT_STORE[entitlement_id] = {
            "entitlement_id": entitlement_id,
            "case_id": "CASE_A",
            "source_order_id": "PAY_A",
            "entitlement_type": "consult:15m",
            "status": "booked",
            "payload": {"minutes": 15, "appointment_id": "BOOK_OLD"},
            "created_at": 1_700_000_000,
            "updated_at": 1_700_000_000,
            "expires_at": 1_900_000_000,
        }
        with patch("service_entitlements.persist_service_entitlement"):
            updated = transition_entitlement(
                entitlement_id,
                "booked",
                now=1_700_000_100,
                appointment_id="BOOK_NEW",
            )

        self.assertEqual(1, len(SERVICE_ENTITLEMENT_STORE))
        self.assertEqual("booked", updated["status"])
        self.assertEqual("BOOK_NEW", updated["payload"]["appointment_id"])

    def test_consultation_slot_capacity_rejects_overselling(self) -> None:
        import api_pay

        target_date = (date.today() + timedelta(days=2)).isoformat()
        api_pay.CONSULT_STORE[:] = [{
            "booking_id": "BOOK_EXISTING",
            "appointment_date": target_date,
            "appointment_slot": "14:00-18:00",
            "purchased_consultation": True,
        }]
        body = api_pay.ConsultIn(
            case_id="DEMO_CAPACITY",
            name="张三",
            phone="13800138000",
            appointment_date=target_date,
            appointment_slot="14:00-18:00",
            location="东莞市",
        )
        with patch.dict("os.environ", {"ZHXB_CONSULT_SLOT_CAPACITY": "1"}, clear=False):
            with self.assertRaises(Exception) as caught:
                api_pay.book_consult(body)
        self.assertEqual(409, caught.exception.status_code)

    def test_concurrent_booking_consumes_one_entitlement_once(self) -> None:
        import api_pay
        from service_entitlements import SERVICE_ENTITLEMENT_STORE

        case_id = "CASE_CONCURRENT_CONSULT"
        order_id = "PAY_CONCURRENT_CONSULT"
        entitlement_id = "ENT_CONCURRENT_CONSULT"
        target_date = (date.today() + timedelta(days=3)).isoformat()
        api_pay.CASE_STORE[case_id] = {"case_id": case_id}
        api_pay.ORDER_STORE[order_id] = {
            "order_id": order_id,
            "case_id": case_id,
            "sku": "interpret_99",
            "catalog_version": "v2",
            "status": "paid",
        }
        SERVICE_ENTITLEMENT_STORE[entitlement_id] = {
            "entitlement_id": entitlement_id,
            "case_id": case_id,
            "source_order_id": order_id,
            "entitlement_type": "consult:15m",
            "status": "available",
            "payload": {"minutes": 15},
            "created_at": 1_800_000_000,
            "updated_at": 1_800_000_000,
            "expires_at": 4_102_444_800,
        }
        body = api_pay.ConsultIn(
            case_id=case_id,
            order_id=order_id,
            name="张三",
            phone="13800138000",
            appointment_date=target_date,
            appointment_slot="14:00-18:00",
            location="东莞市",
        )
        results: list[str] = []
        original_get = api_pay.get_case_entitlements
        stale_snapshot = original_get(case_id)

        def synchronized_get(target_case_id: str) -> list[dict]:
            self.assertEqual(case_id, target_case_id)
            return [dict(item) for item in stale_snapshot]

        def worker() -> None:
            try:
                api_pay.book_consult(body)
                results.append("booked")
            except Exception as exc:
                results.append(f"rejected:{getattr(exc, 'status_code', 0)}")

        try:
            with patch.object(api_pay, "get_case_entitlements", side_effect=synchronized_get), \
                    patch("service_entitlements.persist_service_entitlement"), \
                    patch.object(api_pay, "persist_consult"):
                threads = [threading.Thread(target=worker) for _ in range(2)]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(5)

            self.assertEqual(1, results.count("booked"), results)
            self.assertEqual(1, len([item for item in results if item.startswith("rejected:409")]), results)
        finally:
            api_pay.CASE_STORE.pop(case_id, None)
            api_pay.ORDER_STORE.pop(order_id, None)
            SERVICE_ENTITLEMENT_STORE.pop(entitlement_id, None)

    def test_concurrent_capacity_check_does_not_oversell_last_slot(self) -> None:
        import api_pay

        target_date = (date.today() + timedelta(days=4)).isoformat()
        body = api_pay.ConsultIn(
            case_id="DEMO_CONCURRENT_CAPACITY",
            name="张三",
            phone="13800138000",
            appointment_date=target_date,
            appointment_slot="14:00-18:00",
            location="东莞市",
        )
        original_consults = list(api_pay.CONSULT_STORE)
        api_pay.CONSULT_STORE[:] = []
        start = threading.Barrier(2)
        results: list[str] = []

        def slow_persist(_booking_id: str, record: dict) -> None:
            time.sleep(0.05)
            api_pay.CONSULT_STORE.append(dict(record))

        def worker() -> None:
            start.wait(timeout=3)
            try:
                api_pay.book_consult(body)
                results.append("booked")
            except Exception as exc:
                results.append(f"rejected:{getattr(exc, 'status_code', 0)}")

        try:
            with patch.dict("os.environ", {"ZHXB_CONSULT_SLOT_CAPACITY": "1"}, clear=False), \
                    patch.object(api_pay, "persist_consult", side_effect=slow_persist):
                threads = [threading.Thread(target=worker) for _ in range(2)]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(5)

            self.assertEqual(1, results.count("booked"), results)
            self.assertEqual(1, len([item for item in results if item.startswith("rejected:409")]), results)
            self.assertEqual(1, len(api_pay.CONSULT_STORE))
        finally:
            api_pay.CONSULT_STORE[:] = original_consults

    def test_admin_settings_accept_bounded_consultation_capacity(self) -> None:
        import api_admin
        from pydantic import ValidationError

        self.assertEqual(8, api_admin.SettingsIn(consult_slot_capacity=8).consult_slot_capacity)
        with self.assertRaises(ValidationError):
            api_admin.SettingsIn(consult_slot_capacity=0)
        with self.assertRaises(ValidationError):
            api_admin.SettingsIn(consult_slot_capacity=101)

    def test_admin_controls_entitlement_and_public_lookup_hides_internal_note(self) -> None:
        import api_admin
        import api_pay
        import api_report
        from service_entitlements import SERVICE_ENTITLEMENT_STORE

        case_id = "CASE_ENTITLEMENT_ADMIN"
        order_id = "PAY_ENTITLEMENT_ADMIN"
        entitlement_id = "ENT_ADMIN"
        api_pay.CASE_STORE[case_id] = {
            "case_id": case_id,
            "client_name": "张三",
            "client_phone": "13800138000",
            "company_name": "测试咨询有限公司",
        }
        api_pay.ORDER_STORE[order_id] = {
            "order_id": order_id,
            "case_id": case_id,
            "sku": "strategy_399",
            "plan": "pro",
            "status": "paid",
        }
        SERVICE_ENTITLEMENT_STORE[entitlement_id] = {
            "entitlement_id": entitlement_id,
            "case_id": case_id,
            "source_order_id": order_id,
            "entitlement_type": "consult:120m",
            "status": "booked",
            "payload": {"minutes": 120, "appointment_id": "BOOK_ADMIN"},
            "created_at": 1_700_000_000,
            "updated_at": 1_700_000_000,
            "expires_at": 1_900_000_000,
        }
        try:
            with patch.dict("os.environ", {
                "ZHXB_REPORT_LINK_SECRET": "LOOKUP-TEST",
            }, clear=False), patch("service_entitlements.persist_service_entitlement"):
                updated = api_admin.update_service_entitlement(
                    entitlement_id,
                    api_admin.ServiceEntitlementUpdateIn(
                        status="completed",
                        delivery_summary="已完成咨询纪要和策略清单",
                        internal_note="客户内部沟通细节",
                    ),
                    x_admin_token=api_admin.ADMIN_TOKEN,
                )
                admin_items = api_admin.list_service_entitlements(
                    x_admin_token=api_admin.ADMIN_TOKEN, status="completed", limit=50, offset=0,
                )["items"]
                api_report._REPORT_LOOKUP_ATTEMPTS.clear()
                public = api_report.lookup_reports(api_report.ReportLookupIn(
                    name="张三", phone="13800138000",
                ))

            self.assertEqual("completed", updated["status"])
            self.assertEqual("客户内部沟通细节", admin_items[0]["internal_note"])
            self.assertEqual("completed", public["items"][0]["consultation"]["status"])
            self.assertEqual(
                "已完成咨询纪要和策略清单",
                public["items"][0]["consultation"]["delivery_summary"],
            )
            self.assertNotIn("客户内部沟通细节", str(public))
        finally:
            api_pay.CASE_STORE.pop(case_id, None)
            api_pay.ORDER_STORE.pop(order_id, None)


if __name__ == "__main__":
    unittest.main()
