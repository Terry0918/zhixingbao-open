from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException


APP_DIR = Path(__file__).resolve().parents[1]
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import api_report  # noqa: E402
import provider_gateway  # noqa: E402
import api_admin  # noqa: E402
import api_v6  # noqa: E402
import api_qcc  # noqa: E402
import mcp_clients  # noqa: E402
from providers import jinghai  # noqa: E402
from query_models import QueryJobResult  # noqa: E402
from store import CASE_STORE, ORDER_STORE, REPORT_STORE, REPORT_JOB_STORE  # noqa: E402
import report_jobs  # noqa: E402


class BackendGatewayReportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.gateway_state_dir = tempfile.TemporaryDirectory(prefix="zhxb-provider-gateway-")
        self.gateway_state_env = patch.dict(os.environ, {
            "ZHXB_GATEWAY_STATE_DB": str(
                Path(self.gateway_state_dir.name) / "gateway.db"
            )
        }, clear=False)
        self.gateway_state_env.start()
        with provider_gateway._GATEWAY_CONDITION:
            provider_gateway._GATEWAY_ENTRIES.clear()
            provider_gateway._GATEWAY_LEDGER.clear()
        self.case_id = "TEST_GATEWAY_CASE_A"
        self.foreign_case_id = "TEST_GATEWAY_CASE_B"
        self.order_id = "PAY_basic_GATEWAY_A"
        self.company_a = "测试甲企业有限公司"
        self.uscc_a = "91440300MA5EXAMPA5"
        CASE_STORE[self.case_id] = {
            "case_id": self.case_id,
            "subject_name": self.company_a,
            "company_name": self.company_a,
            "credit_code": self.uscc_a,
            "client_name": "测试委托人",
            "answers": {},
            "assessment": {},
        }
        CASE_STORE[self.foreign_case_id] = {"case_id": self.foreign_case_id}
        ORDER_STORE[self.order_id] = {
            "order_id": self.order_id,
            "case_id": self.case_id,
            "plan": "basic",
            "status": "paid",
        }
        REPORT_JOB_STORE.clear()
        self.persist_report = patch.object(api_report, "persist_report")
        self.persist_report.start()
        self.persist_order = patch.object(provider_gateway, "persist_order")
        self.persist_order.start()

    def tearDown(self) -> None:
        self.persist_order.stop()
        self.persist_report.stop()
        CASE_STORE.pop(self.case_id, None)
        CASE_STORE.pop(self.foreign_case_id, None)
        ORDER_STORE.pop(self.order_id, None)
        REPORT_STORE.pop((self.case_id, "basic"), None)
        REPORT_JOB_STORE.clear()
        self.gateway_state_env.stop()
        self.gateway_state_dir.cleanup()

    def gateway_call(self, **overrides):
        values = {
            "dataset_id": "company_detail",
            "subject_key": "company:requested-a",
            "order_id": self.order_id,
            "case_id": self.case_id,
            "actor": "case:TEST_GATEWAY_CASE_A",
            "purpose": "paid_report",
            "company_name": self.company_a,
            "uscc": self.uscc_a,
            "tier": "basic",
        }
        values.update(overrides)
        return provider_gateway.ProviderGateway.execute(**values)

    def verified_snapshot(self, *, case_id=None, company_name=None, uscc=None, data_source="live"):
        case_id = case_id or self.case_id
        company_name = company_name or self.company_a
        uscc = uscc or self.uscc_a
        snapshot = {
            "verified": True,
            "case_id": case_id,
            "requested_company_name": company_name,
            "requested_uscc": uscc,
            "company": {"current_name": company_name, "credit_code": uscc},
            "company_fields": {"name": company_name, "creditNumber": uscc},
            "provider": "jinghai_rest",
            "subject_key": f"company:{uscc}:trace",
            "response_sha256": "f" * 64,
            "queried_at": "2026-07-29T00:00:00",
            "raw_status": 200,
            "data_source": data_source,
            "limitations": ["仅取得工商详情；案件、执行、财产未查询。"],
        }
        if data_source == "cache":
            snapshot.update({
                "origin_data_source": "live",
                "origin_queried_at": "2026-07-29T00:00:00",
                "cache_hit_at": "2026-07-29T00:01:00",
                "cache_hit": True,
                "cost": 0,
            })
        return snapshot

    def test_seed_mock_snapshot_is_rejected_in_production(self) -> None:
        snapshot = self.verified_snapshot(data_source="seed_mock")

        with patch.dict(os.environ, {"ZHXB_ENV": "production"}, clear=False):
            error = provider_gateway.validate_bound_snapshot(
                CASE_STORE[self.case_id],
                snapshot,
            )

        self.assertEqual(
            ("PROVIDER_ERROR", "生产环境禁止把演示数据绑定为已核验企业快照"),
            error,
        )

    def test_seed_mock_snapshot_remains_available_in_test_runtime(self) -> None:
        snapshot = self.verified_snapshot(data_source="seed_mock")

        with patch.dict(os.environ, {"ZHXB_ENV": "test"}, clear=False):
            error = provider_gateway.validate_bound_snapshot(
                CASE_STORE[self.case_id],
                snapshot,
            )

        self.assertIsNone(error)

    def test_unpaid_order_is_rejected_before_provider_call(self) -> None:
        ORDER_STORE[self.order_id]["status"] = "awaiting_payment"
        with patch.object(provider_gateway, "_jinghai_get_company_detail") as provider_call:
            result = self.gateway_call()
        self.assertFalse(result.ok)
        self.assertEqual("PAYMENT_REQUIRED", result.error_code)
        provider_call.assert_not_called()

    def test_cross_case_order_is_rejected_before_provider_call(self) -> None:
        ORDER_STORE[self.order_id]["case_id"] = self.foreign_case_id
        with patch.object(provider_gateway, "_jinghai_get_company_detail") as provider_call:
            result = self.gateway_call()
        self.assertFalse(result.ok)
        self.assertEqual("ORDER_CASE_MISMATCH", result.error_code)
        provider_call.assert_not_called()

    def test_company_detail_rejects_empty_case_and_bogus_order_before_provider_call(self) -> None:
        with patch.object(provider_gateway, "_jinghai_get_company_detail") as provider_call:
            result = self.gateway_call(
                case_id="",
                order_id="BOGUS_ORDER",
                actor="customer:untrusted",
            )
        self.assertFalse(result.ok)
        self.assertEqual("PAYMENT_REQUIRED", result.error_code)
        provider_call.assert_not_called()

    def test_admin_actor_string_is_not_an_authorization_context(self) -> None:
        with patch.object(provider_gateway, "_jinghai_get_company_detail") as provider_call:
            result = self.gateway_call(
                case_id="",
                order_id="",
                actor="admin:forged",
                purpose="admin_supplement",
            )
        self.assertFalse(result.ok)
        self.assertEqual("PAYMENT_REQUIRED", result.error_code)
        provider_call.assert_not_called()

    def test_order_plan_overrides_caller_supplied_tier(self) -> None:
        provider_result = {
            "found": True,
            "data": {"name": self.company_a, "creditNumber": self.uscc_a},
            "subject_key": "company:server-plan",
            "response_sha256": "1" * 64,
            "queried_at": "2026-07-29T00:00:00",
            "raw_status": 200,
            "data_source": "live",
        }
        with patch.object(provider_gateway, "snap_status", return_value={
            "status": provider_gateway.SnapshotStatus.MISSING,
            "subject_key": "company:missing",
        }), patch.object(provider_gateway, "_jinghai_get_company_detail", return_value=provider_result), \
             patch("site_config.get_active_provider", return_value="jinghai_rest"), \
             patch.object(provider_gateway, "persist_case"):
            result = self.gateway_call(tier="pro")
        self.assertTrue(result.ok)
        self.assertEqual("basic", result.metadata["server_plan"])

    def test_concurrent_duplicate_requests_make_one_provider_call(self) -> None:
        provider_entered = threading.Event()
        release_provider = threading.Event()
        provider_result = {
            "found": True,
            "data": {"name": self.company_a, "creditNumber": self.uscc_a},
            "subject_key": "company:concurrent",
            "response_sha256": "2" * 64,
            "queried_at": "2026-07-29T00:00:00",
            "raw_status": 200,
            "data_source": "live",
        }

        def slow_provider(*args, **kwargs):
            provider_entered.set()
            release_provider.wait(2)
            return provider_result

        results = []
        with patch.object(provider_gateway, "snap_status", return_value={
            "status": provider_gateway.SnapshotStatus.MISSING,
            "subject_key": "company:missing",
        }), patch.object(provider_gateway, "_jinghai_get_company_detail", side_effect=slow_provider) as provider_call, \
             patch("site_config.get_active_provider", return_value="jinghai_rest"), \
             patch.object(provider_gateway, "persist_case"), \
             patch.object(provider_gateway, "persist_order", create=True):
            first = threading.Thread(target=lambda: results.append(self.gateway_call()))
            second = threading.Thread(target=lambda: results.append(self.gateway_call()))
            first.start()
            self.assertTrue(provider_entered.wait(1))
            second.start()
            time.sleep(0.05)
            release_provider.set()
            first.join(2)
            second.join(2)

        self.assertEqual(2, len(results))
        self.assertTrue(all(result.ok for result in results))
        self.assertEqual(1, provider_call.call_count)
        self.assertEqual({0, 5}, {result.estimated_points for result in results})

    def test_completed_gateway_result_survives_in_memory_restart(self) -> None:
        provider_result = {
            "found": True,
            "data": {"name": self.company_a, "creditNumber": self.uscc_a},
            "subject_key": "company:restart-safe",
            "response_sha256": "4" * 64,
            "queried_at": "2026-07-29T00:00:00",
            "raw_status": 200,
            "data_source": "live",
        }
        with patch.object(provider_gateway, "snap_status", return_value={
            "status": provider_gateway.SnapshotStatus.MISSING,
            "subject_key": "company:missing",
        }), patch.object(provider_gateway, "_jinghai_get_company_detail", return_value=provider_result) as provider_call, \
             patch("site_config.get_active_provider", return_value="jinghai_rest"), \
             patch.object(provider_gateway, "persist_case"):
            first = self.gateway_call()
            with provider_gateway._GATEWAY_CONDITION:
                provider_gateway._GATEWAY_ENTRIES.clear()
            second = self.gateway_call()

        self.assertTrue(first.ok)
        self.assertTrue(second.ok)
        self.assertEqual(1, provider_call.call_count)
        self.assertTrue(second.metadata["idempotency_reused"])
        self.assertEqual(0, second.estimated_points)

    def test_admin_authorization_has_a_persistent_daily_budget(self) -> None:
        admin_auth = provider_gateway.issue_admin_authorization(
            actor="admin:key-test", purpose="admin_key_test", server_plan="pro"
        )
        provider_result = {
            "found": True,
            "data": {"name": self.company_a, "creditNumber": self.uscc_a},
            "subject_key": "company:admin-budget",
            "response_sha256": "5" * 64,
            "queried_at": "2026-07-29T00:00:00",
            "raw_status": 200,
            "data_source": "live",
            "_tokens_cost_estimate": 6,
        }
        with tempfile.TemporaryDirectory() as temp_dir, patch.object(
            provider_gateway, "_ADMIN_GATEWAY_STATE_FILE", Path(temp_dir) / "admin-state.json", create=True
        ), patch.object(provider_gateway, "snap_status", return_value={
            "status": provider_gateway.SnapshotStatus.MISSING,
            "subject_key": "company:missing",
        }), patch("site_config.get_active_provider", return_value="qcc_mcp"), \
             patch("mcp_clients.qcc_get_company_personnel", return_value=provider_result) as provider_call:
            results = [provider_gateway.ProviderGateway.execute(
                dataset_id="company_detail",
                subject_key=self.company_a,
                actor="admin:key-test",
                purpose="admin_key_test",
                company_name=self.company_a,
                tier="pro",
                metadata={"provider_override": "qcc_mcp", "query_version": f"v{version}"},
                admin_authorization=admin_auth,
            ) for version in range(1, 11)]

        self.assertTrue(all(result.ok for result in results[:9]))
        self.assertFalse(results[9].ok)
        self.assertEqual("TIER_BUDGET_EXCEEDED", results[9].error_code)
        self.assertEqual(9, provider_call.call_count)

    def test_negative_cache_hit_writes_zero_cost_ledger_event(self) -> None:
        with patch.object(provider_gateway, "snap_status", return_value={
            "status": provider_gateway.SnapshotStatus.NEGATIVE,
            "subject_key": "company:negative",
            "version": 2,
            "data": None,
        }), patch.object(provider_gateway, "_jinghai_get_company_detail") as provider_call:
            result = self.gateway_call()
        self.assertTrue(result.ok)
        provider_call.assert_not_called()
        ledger = ORDER_STORE[self.order_id]["provider_gateway_ledger"]
        self.assertEqual("negative_cache_hit", ledger[-1]["status"])
        self.assertEqual(0, ledger[-1]["actual_points"])

    def test_basic_order_budget_is_reserved_before_provider_call(self) -> None:
        provider_result = {
            "found": True,
            "data": {"name": self.company_a, "creditNumber": self.uscc_a},
            "subject_key": "company:budget",
            "response_sha256": "3" * 64,
            "queried_at": "2026-07-29T00:00:00",
            "raw_status": 200,
            "data_source": "live",
        }
        results = []
        with patch.object(provider_gateway, "snap_status", return_value={
            "status": provider_gateway.SnapshotStatus.MISSING,
            "subject_key": "company:missing",
        }), patch.object(provider_gateway, "_jinghai_get_company_detail", return_value=provider_result) as provider_call, \
             patch("site_config.get_active_provider", return_value="jinghai_rest"), \
             patch.object(provider_gateway, "persist_case"), \
             patch.object(provider_gateway, "persist_order", create=True):
            for version in ("v1", "v2", "v3", "v4", "v5", "v6", "v7", "v8"):
                results.append(self.gateway_call(metadata={"query_version": version}))

        self.assertTrue(all(result.ok for result in results[:7]))
        self.assertFalse(results[7].ok)
        self.assertEqual("TIER_BUDGET_EXCEEDED", results[7].error_code)
        self.assertEqual(7, provider_call.call_count)
        self.assertEqual(35, ORDER_STORE[self.order_id]["provider_budget_reserved_points"])
        self.assertEqual(8, len(ORDER_STORE[self.order_id]["provider_gateway_ledger"]))

    def test_verified_response_is_bound_to_the_real_case_with_traceability(self) -> None:
        provider_result = {
            "found": True,
            "company_name": self.company_a,
            "data": {"name": self.company_a, "creditNumber": self.uscc_a, "businessStatus": "存续"},
            "subject_key": "company:91440300MA5EXAMPA5:abc123",
            "response_sha256": "a" * 64,
            "queried_at": "2026-07-28T10:00:00",
            "raw_status": 200,
            "data_source": "live",
        }
        with patch.object(provider_gateway, "_jinghai_get_company_detail", return_value=provider_result), \
             patch("site_config.get_active_provider", return_value="jinghai_rest"), \
             patch.object(provider_gateway, "persist_case") as persist_case:
            result = self.gateway_call()

        self.assertTrue(result.ok)
        snapshot = CASE_STORE[self.case_id]["verified_company_snapshot"]
        self.assertEqual(self.case_id, snapshot["case_id"])
        self.assertEqual(self.company_a, snapshot["requested_company_name"])
        self.assertEqual(self.uscc_a, snapshot["requested_uscc"])
        self.assertEqual("company:91440300MA5EXAMPA5:abc123", snapshot["subject_key"])
        self.assertEqual("a" * 64, snapshot["response_sha256"])
        self.assertEqual("存续", snapshot["company"]["businessStatus"])
        persist_case.assert_called_once()

    def test_verified_global_cache_result_is_bound_without_provider_call(self) -> None:
        cached_result = {
            "found": True,
            "data": {"name": self.company_a, "creditNumber": self.uscc_a},
            "subject_key": "company:cached-trace",
            "response_sha256": "e" * 64,
            "queried_at": "2026-07-29T00:00:00",
            "raw_status": 200,
            "data_source": "live",
        }
        with patch.object(provider_gateway, "snap_status", return_value={
            "status": provider_gateway.SnapshotStatus.FRESH,
            "data": cached_result,
            "subject_key": "company:cached-trace",
            "version": 1,
        }), patch.object(provider_gateway, "_jinghai_get_company_detail") as provider_call, \
             patch.object(provider_gateway, "persist_case"):
            result = self.gateway_call()
        self.assertTrue(result.ok)
        self.assertIn("verified_company_snapshot", CASE_STORE[self.case_id])
        self.assertEqual(0, ORDER_STORE[self.order_id]["provider_budget_reserved_points"])
        ledger = ORDER_STORE[self.order_id]["provider_gateway_ledger"]
        self.assertEqual("cache_hit", ledger[0]["status"])
        self.assertEqual(0, ledger[0]["actual_points"])
        provider_call.assert_not_called()

    def test_company_without_uscc_uses_name_digest_for_global_snapshot_key(self) -> None:
        CASE_STORE[self.case_id]["credit_code"] = ""
        provider_result = {
            "found": True,
            "data": {"name": self.company_a, "creditNumber": self.uscc_a},
            "subject_key": "company:name-digest",
            "response_sha256": "6" * 64,
            "queried_at": "2026-07-29T00:00:00",
            "raw_status": 200,
            "data_source": "live",
        }
        with patch.object(provider_gateway, "snap_status", return_value={
            "status": provider_gateway.SnapshotStatus.MISSING,
            "subject_key": "company:missing",
        }) as snapshot_status, patch.object(
            provider_gateway, "_jinghai_get_company_detail", return_value=provider_result
        ), patch("site_config.get_active_provider", return_value="jinghai_rest"), \
             patch.object(provider_gateway, "persist_case"):
            result = self.gateway_call(uscc="")
        self.assertTrue(result.ok)
        cache_identity = snapshot_status.call_args.kwargs["person_id"]
        self.assertTrue(cache_identity.startswith("name:"))
        self.assertNotIn(self.company_a, cache_identity)
        self.assertNotEqual("name:" + "0" * 64, cache_identity)

    def test_mismatched_response_is_rejected_and_not_bound(self) -> None:
        provider_result = {
            "found": True,
            "company_name": self.company_a,
            "data": {"name": "测试乙企业有限公司", "creditNumber": "91440300MA5EXAMPA6"},
            "subject_key": "company:91440300MA5EXAMPA6:def456",
            "response_sha256": "b" * 64,
            "queried_at": "2026-07-28T10:00:00",
            "raw_status": 200,
            "data_source": "live",
        }
        with patch.object(provider_gateway, "_jinghai_get_company_detail", return_value=provider_result), \
             patch("site_config.get_active_provider", return_value="jinghai_rest"), \
             patch.object(provider_gateway, "persist_case") as persist_case:
            result = self.gateway_call()

        self.assertFalse(result.ok)
        self.assertEqual("SUBJECT_MISMATCH", result.error_code)
        self.assertNotIn("verified_company_snapshot", CASE_STORE[self.case_id])
        persist_case.assert_not_called()

    def test_provider_failure_reason_preserves_subject_contract(self) -> None:
        fixtures = (
            ({"found": False, "_reason": "subject_mismatch", "data_source": "provider_error"}, "SUBJECT_MISMATCH"),
            ({"found": False, "_reason": "missing_company_identity", "data_source": "provider_error"}, "PROVIDER_ERROR"),
        )
        for provider_result, expected_code in fixtures:
            with self.subTest(reason=provider_result["_reason"]), \
                 patch.object(provider_gateway, "snap_status", return_value={
                     "status": provider_gateway.SnapshotStatus.MISSING,
                     "subject_key": "company:missing",
                 }), patch.object(provider_gateway, "_jinghai_get_company_detail", return_value=provider_result), \
                 patch("site_config.get_active_provider", return_value="jinghai_rest"):
                result = self.gateway_call(metadata={"query_version": provider_result["_reason"]})
            self.assertFalse(result.ok)
            self.assertEqual(expected_code, result.error_code)

    def test_incomplete_traceability_is_provider_error_and_not_bound(self) -> None:
        provider_result = {
            "found": True,
            "data": {"name": self.company_a, "creditNumber": self.uscc_a},
            "subject_key": "company:missing-trace",
            "response_sha256": "not-a-sha256",
            "queried_at": "",
            "raw_status": None,
            "data_source": "mock",
        }
        with patch.object(provider_gateway, "_jinghai_get_company_detail", return_value=provider_result), \
             patch("site_config.get_active_provider", return_value="jinghai_rest"), \
             patch.object(provider_gateway, "persist_case") as persist_case:
            result = self.gateway_call()
        self.assertFalse(result.ok)
        self.assertEqual("PROVIDER_ERROR", result.error_code)
        self.assertNotIn("verified_company_snapshot", CASE_STORE[self.case_id])
        persist_case.assert_not_called()

    def test_company_name_matching_uses_nfkc_parenthesis_normalization(self) -> None:
        requested = "示例律师事务所"
        returned = "示例律师事务所"
        CASE_STORE[self.case_id]["company_name"] = requested
        CASE_STORE[self.case_id]["subject_name"] = requested
        provider_result = {
            "found": True,
            "data": {"name": returned, "creditNumber": self.uscc_a},
            "subject_key": "company:nfkc",
            "response_sha256": "d" * 64,
            "queried_at": "2026-07-29T00:00:00",
            "raw_status": 200,
            "data_source": "live",
        }
        with patch.object(provider_gateway, "_jinghai_get_company_detail", return_value=provider_result), \
             patch("site_config.get_active_provider", return_value="jinghai_rest"), \
             patch.object(provider_gateway, "persist_case"):
            result = self.gateway_call(company_name=requested)
        self.assertTrue(result.ok)
        self.assertEqual(returned, CASE_STORE[self.case_id]["verified_company_snapshot"]["company"]["current_name"])

    def test_exact_uscc_allows_provider_canonical_company_name(self) -> None:
        requested = "东莞达明发展有限公司"
        returned = "东莞市达明发展有限公司"
        CASE_STORE[self.case_id]["company_name"] = requested
        CASE_STORE[self.case_id]["subject_name"] = requested
        CASE_STORE[self.case_id]["credit_code"] = "91440300MA5EXAMPL9"
        provider_result = {
            "found": True,
            "data": {"name": returned, "creditNumber": "91440300MA5EXAMPL9"},
            "subject_key": "company:91440300MA5EXAMPL9:canonical",
            "response_sha256": "e" * 64,
            "queried_at": "2026-08-01T00:00:00",
            "raw_status": 200,
            "data_source": "live",
        }
        with patch.object(provider_gateway, "_jinghai_get_company_detail", return_value=provider_result), \
             patch("site_config.get_active_provider", return_value="jinghai_rest"), \
             patch.object(provider_gateway, "persist_case"):
            result = self.gateway_call(
                company_name=requested,
                uscc="91440300MA5EXAMPL9",
            )

        self.assertTrue(result.ok)
        snapshot = CASE_STORE[self.case_id]["verified_company_snapshot"]
        self.assertEqual(returned, snapshot["company"]["current_name"])

        CASE_STORE[self.case_id]["company_name"] = returned
        CASE_STORE[self.case_id]["subject_name"] = returned
        self.assertIsNone(provider_gateway.validate_bound_snapshot(CASE_STORE[self.case_id], snapshot))

    def test_real_report_never_uses_static_subject_snapshot(self) -> None:
        with patch.object(api_report, "DATA_DIR", Path("C:/static-demo-only")):
            report = api_report.build_report(self.case_id, plan="basic")
        self.assertIsNone(report["subject"])
        self.assertIn("未查询", " ".join(report["limitations"]))

    def test_real_report_ignores_preexisting_demo_report_cache(self) -> None:
        REPORT_STORE[(self.case_id, "basic")] = {
            "case_id": self.case_id,
            "plan": "basic",
            "subject": {"current_name": "静态演示企业有限公司"},
            "limitations": [],
        }
        report = api_report.build_report(self.case_id, plan="basic")
        self.assertIsNone(report["subject"])
        self.assertIn("未查询", " ".join(report["limitations"]))

    def test_report_reuses_case_bound_snapshot_without_provider_call(self) -> None:
        CASE_STORE[self.case_id]["verified_company_snapshot"] = self.verified_snapshot()
        CASE_STORE[self.case_id]["subject_verified"] = True
        with patch("provider_gateway.ProviderGateway.execute") as provider_call, \
             patch.object(api_report, "enqueue_report_job"):
            report = api_report.get_report(self.case_id, order_id=self.order_id)
        self.assertEqual(202, report.status_code)
        provider_call.assert_not_called()

    def test_company_only_snapshot_has_identity_header_and_no_fake_score(self) -> None:
        snapshot = self.verified_snapshot()
        snapshot["company"]["juridicalPerson"] = "测试法定代表人"
        CASE_STORE[self.case_id]["verified_company_snapshot"] = snapshot

        report = api_report.build_report(self.case_id, plan="basic")

        self.assertEqual(self.company_a, report["report_meta"]["subject_name"])
        self.assertEqual(self.uscc_a, report["report_meta"]["credit_code"])
        self.assertEqual("测试法定代表人", report["subject"]["legal_representative"])
        self.assertIsNone(report["scorecard"]["total"])
        self.assertEqual("资料不足", report["scorecard"]["grade"])
        self.assertEqual("资料不足", report["decision"]["level"])
        self.assertEqual([], report["crime_matrix"])
        self.assertTrue(all(
            item["retrieval_status"] == "not_queried"
            for item in report["risk_counts"].values()
        ))
        rendered = json.dumps(report, ensure_ascii=False)
        self.assertNotIn("已锁定企业并核验控制关系", rendered)
        self.assertNotIn("D-暂不宜投入重成本", rendered)

    def test_cross_case_or_incomplete_snapshot_is_never_reused(self) -> None:
        CASE_STORE[self.case_id]["verified_company_snapshot"] = self.verified_snapshot(
            case_id=self.foreign_case_id,
            company_name="测试乙企业有限公司",
            uscc="91440300MA5EXAMPA6",
        )
        with patch("api_report.ProviderGateway.execute") as gateway_call, \
             patch.object(api_report, "build_report") as build_report:
            with self.assertRaises(HTTPException) as raised:
                api_report.get_report(self.case_id, order_id=self.order_id)
        self.assertEqual("subject_not_verified", raised.exception.detail["code"])
        gateway_call.assert_not_called()
        build_report.assert_not_called()

    def test_gateway_failure_blocks_json_html_and_pdf_rendering(self) -> None:
        CASE_STORE[self.case_id]["verified_company_snapshot"] = self.verified_snapshot()
        CASE_STORE[self.case_id]["subject_verified"] = True
        with patch.object(report_jobs, "persist_report_job"):
            job = report_jobs.ensure_report_job(self.case_id, self.order_id, "basic")
        job.update({"status": "failed", "error_code": "SUBJECT_MISMATCH"})
        for endpoint in (api_report.get_report, api_report.download, api_report.download_pdf):
            with self.subTest(endpoint=endpoint.__name__), \
                 patch.object(api_report, "build_report") as build_report:
                with self.assertRaises(HTTPException) as raised:
                    endpoint(self.case_id, order_id=self.order_id)
                self.assertEqual("subject_mismatch", raised.exception.detail["code"])
                build_report.assert_not_called()

    def test_missing_case_subject_blocks_json_html_and_pdf_rendering(self) -> None:
        CASE_STORE[self.case_id].pop("company_name", None)
        CASE_STORE[self.case_id].pop("subject_name", None)
        for endpoint in (api_report.get_report, api_report.download, api_report.download_pdf):
            with self.subTest(endpoint=endpoint.__name__), patch.object(api_report, "build_report") as build_report:
                with self.assertRaises(HTTPException) as raised:
                    endpoint(self.case_id, order_id=self.order_id)
                self.assertEqual("subject_not_verified", raised.exception.detail["code"])
                build_report.assert_not_called()

    def test_paid_report_queries_gateway_with_real_case_and_order_before_rendering(self) -> None:
        provider_result = {
            "found": True,
            "company_name": self.company_a,
            "data": {"name": self.company_a, "creditNumber": self.uscc_a},
            "subject_key": "company:91440300MA5EXAMPA5:abc123",
            "response_sha256": "c" * 64,
            "queried_at": "2026-07-28T10:00:00",
            "raw_status": 200,
            "data_source": "live",
        }
        CASE_STORE[self.case_id]["verified_company_snapshot"] = self.verified_snapshot()
        CASE_STORE[self.case_id]["subject_verified"] = True
        with patch.object(api_report, "enqueue_report_job"), \
             patch("api_report.ProviderGateway.execute") as gateway_call:
            report = api_report.get_report(self.case_id, order_id=self.order_id)

        self.assertEqual(202, report.status_code)
        job = next(iter(REPORT_JOB_STORE.values()))
        self.assertEqual(self.case_id, job["case_id"])
        self.assertEqual(self.order_id, job["order_id"])
        gateway_call.assert_not_called()

    def test_admin_live_routes_delegate_to_provider_gateway(self) -> None:
        gateway_result = QueryJobResult(
            job_id="admin-job", ok=True,
            data={"found": True, "company_name": self.company_a, "data_source": "live"},
            source="live",
        )
        request = {"type": "http", "method": "POST", "path": "/api/v6/jh/company/detail", "headers": []}
        with patch.dict("os.environ", {"JINGXIAN_ALLOW_LIVE_TEST": "1"}, clear=False), \
             patch.object(api_admin, "_check_token"), \
             patch.object(api_v6.ProviderGateway, "execute", return_value=gateway_result) as live_gateway:
            result = api_v6.jh_company_detail(
                api_v6.Request(request), api_v6.JHCompanyIn(company_name=self.company_a)
            )
        self.assertTrue(result["found"])
        self.assertEqual("admin:live-company-detail", live_gateway.call_args.kwargs["actor"])
        self.assertEqual("admin_live_company_detail", live_gateway.call_args.kwargs["purpose"])

        with patch.dict("os.environ", {"JINGXIAN_ALLOW_LIVE_TEST": "1"}, clear=False), \
             patch.object(api_admin, "_check_token"), \
             patch.object(api_admin, "_audit"), \
             patch.object(api_admin.ProviderGateway, "execute", return_value=gateway_result) as admin_gateway:
            api_admin.test_api_key(api_admin.KeyTestIn(key="JINGXIAN_APP_ID"), x_admin_token="test")
        self.assertEqual("admin:key-test", admin_gateway.call_args.kwargs["actor"])
        self.assertEqual("admin_key_test", admin_gateway.call_args.kwargs["purpose"])

        supplement_scope = {
            "type": "http", "method": "POST", "path": f"/api/admin/cases/{self.case_id}/supplement",
            "headers": [], "client": ("127.0.0.1", 12345),
        }
        with patch.dict("os.environ", {"JINGXIAN_ALLOW_LIVE_TEST": "1"}, clear=False), \
             patch.object(api_admin, "_check_token"), \
             patch.object(api_admin, "_audit"), \
             patch("rate_limit.check_daily_counter", return_value=(True, 9)), \
             patch("site_config.get_active_provider", return_value="jinghai_rest"), \
             patch.object(api_admin.ProviderGateway, "execute", return_value=gateway_result) as supplement_gateway:
            api_admin.supplement_query(
                self.case_id,
                api_admin.SupplementIn(provider="jinghai_rest"),
                api_admin.Request(supplement_scope),
                x_admin_token="test",
            )
        self.assertEqual("admin:supplement", supplement_gateway.call_args.kwargs["actor"])
        self.assertEqual("admin_supplement", supplement_gateway.call_args.kwargs["purpose"])

    def test_qcc_admin_routes_delegate_to_provider_gateway(self) -> None:
        gateway_result = QueryJobResult(
            job_id="qcc-admin", ok=True,
            data={"found": True, "company_name": self.company_a, "data_source": "live"},
            source="live",
        )
        with patch.dict("os.environ", {"QCC_TOKEN": "TEST_QCC_TOKEN"}, clear=False), \
             patch.object(api_admin, "_check_token"), patch.object(api_admin, "_audit"), \
             patch.object(api_admin.ProviderGateway, "execute", return_value=gateway_result) as key_gateway:
            result = api_admin.test_api_key(api_admin.KeyTestIn(key="QCC_TOKEN"), x_admin_token="test")
        self.assertTrue(result["ok"])
        self.assertEqual("qcc_mcp", key_gateway.call_args.kwargs["metadata"]["provider_override"])

        with patch.dict("os.environ", {"ZHXB_ADMIN_TOKEN": "TEST_ADMIN_TOKEN"}, clear=False), \
             patch.object(api_qcc, "check_qcc_consent", return_value={
                 "agreed": True, "purpose": "测试查询企业人员", "expires_at": "2099-01-01T00:00:00"
             }), patch.object(api_qcc.ProviderGateway, "execute", return_value=gateway_result) as personnel_gateway:
            personnel = api_qcc.qcc_company_personnel(
                {"case_id": self.case_id, "company_name": self.company_a},
                x_admin_token="TEST_ADMIN_TOKEN",
            )
        self.assertTrue(personnel["ok"])
        self.assertEqual(self.case_id, personnel_gateway.call_args.kwargs["case_id"])
        self.assertEqual("qcc_mcp", personnel_gateway.call_args.kwargs["metadata"]["provider_override"])

    def test_admin_real_report_routes_ignore_stale_report_cache(self) -> None:
        CASE_STORE[self.case_id]["verified_company_snapshot"] = self.verified_snapshot()
        REPORT_STORE[(self.case_id, "basic")] = {
            "case_id": self.foreign_case_id,
            "plan": "basic",
            "subject": {"current_name": "STALE_DEMO_B"},
        }
        scope = {"type": "http", "method": "GET", "path": "/", "headers": []}
        with patch.object(api_admin, "_check_token"), patch.object(api_admin, "_audit"), \
             patch("report_html.render_report_html", side_effect=lambda report: report["subject"]["current_name"]):
            view = api_admin.admin_report_view(self.case_id, "basic", x_admin_token="test")
            download = api_admin.admin_report_download(self.case_id, "basic", x_admin_token="test")
        self.assertEqual(self.company_a, view.body.decode("utf-8"))
        self.assertEqual(self.company_a, download.body.decode("utf-8"))

        with patch.object(api_admin, "_check_token"), patch.object(api_admin, "_audit"), \
             patch("report_pdf.normalize_report", side_effect=lambda report, case_id: report), \
             patch("report_pdf.render_report_pdf", side_effect=lambda report: report["subject"]["current_name"].encode("utf-8")), \
             patch("report_pdf.pdf_filename", return_value="report.pdf"):
            pdf = api_admin.admin_report_download_pdf(self.case_id, "basic", x_admin_token="test")
        self.assertEqual(self.company_a, pdf.body.decode("utf-8"))

    def test_admin_endpoints_propagate_gateway_failure_and_refund_supplement_limit(self) -> None:
        failed = QueryJobResult(
            job_id="admin-failed", ok=False, error="provider failed", error_code="PROVIDER_ERROR",
            source="provider_error",
        )
        supplement_scope = {
            "type": "http", "method": "POST", "path": f"/api/admin/cases/{self.case_id}/supplement",
            "headers": [], "client": ("127.0.0.1", 12345),
        }
        with patch.dict("os.environ", {"JINGXIAN_ALLOW_LIVE_TEST": "1"}, clear=False), \
             patch.object(api_admin, "_check_token"), patch.object(api_admin, "_audit"), \
             patch("rate_limit.check_daily_counter", return_value=(True, 9)), \
             patch("rate_limit.refund_daily_counter") as refund, \
             patch("site_config.get_active_provider", return_value="jinghai_rest"), \
             patch.object(api_admin.ProviderGateway, "execute", return_value=failed) as gateway_call:
            supplement = api_admin.supplement_query(
                self.case_id, api_admin.SupplementIn(provider="jinghai_rest"),
                api_admin.Request(supplement_scope), x_admin_token="test",
            )
        self.assertFalse(supplement["ok"])
        self.assertEqual("PROVIDER_ERROR", supplement["error_code"])
        self.assertEqual(self.case_id, gateway_call.call_args.kwargs["case_id"])
        self.assertIn("admin_authorization", gateway_call.call_args.kwargs)
        refund.assert_called_once()

        v6_scope = {"type": "http", "method": "POST", "path": "/api/v6/jh/company/detail", "headers": []}
        with patch.dict("os.environ", {"JINGXIAN_ALLOW_LIVE_TEST": "1"}, clear=False), \
             patch.object(api_admin, "_check_token"), \
             patch.object(api_v6.ProviderGateway, "execute", return_value=failed):
            live = api_v6.jh_company_detail(
                api_v6.Request(v6_scope), api_v6.JHCompanyIn(company_name=self.company_a)
            )
        self.assertFalse(live["ok"])
        self.assertEqual("PROVIDER_ERROR", live["error_code"])

    def test_provider_adapter_allows_explicit_admin_live_purpose_without_order(self) -> None:
        with self.assertRaises(jinghai.ProviderError):
            jinghai._require_order("", "admin:live-company-detail", "admin_live_company_detail")

    def test_provider_disk_cache_hit_is_labeled_cache_with_origin_trace(self) -> None:
        cached = {
            "found": True,
            "data": {"name": self.company_a, "creditNumber": self.uscc_a},
            "subject_key": jinghai._build_subject_key(self.company_a, self.uscc_a),
            "response_sha256": "9" * 64,
            "queried_at": "2026-07-29T00:00:00",
            "raw_status": 200,
            "data_source": "live",
        }
        cache_key = jinghai._cache_key(cached["subject_key"])
        with patch.object(jinghai, "_load_cache", return_value={cache_key: cached}), \
             patch.object(jinghai, "_save_cache") as cache_write, \
             patch.object(jinghai, "log_call"):
            result = jinghai.get_company_detail(
                self.company_a, order_id=self.order_id, actor="case:test",
                purpose="paid_report", uscc=self.uscc_a,
            )
        self.assertEqual("cache", result["data_source"])
        self.assertEqual("live", result["origin_data_source"])
        self.assertEqual("2026-07-29T00:00:00", result["origin_queried_at"])
        self.assertTrue(result["cache_hit_at"])
        self.assertEqual(0, result["_tokens_cost_estimate"])
        cache_write.assert_not_called()

    def test_gateway_cache_hit_releases_reserved_budget_and_binds_cache_trace(self) -> None:
        cached = {
            "found": True,
            "data": {"name": self.company_a, "creditNumber": self.uscc_a},
            "subject_key": jinghai._build_subject_key(self.company_a, self.uscc_a),
            "response_sha256": "8" * 64,
            "queried_at": "2026-07-29T00:00:00",
            "raw_status": 200,
            "data_source": "live",
        }
        cache_key = jinghai._cache_key(cached["subject_key"])
        with patch.object(provider_gateway, "snap_status", return_value={
            "status": provider_gateway.SnapshotStatus.MISSING,
            "subject_key": "company:missing",
        }), patch.object(jinghai, "_load_cache", return_value={cache_key: cached}), \
             patch.object(jinghai, "log_call"), \
             patch.object(provider_gateway, "_jinghai_get_company_detail", wraps=jinghai.get_company_detail), \
             patch("site_config.get_active_provider", return_value="jinghai_rest"), \
             patch.object(provider_gateway, "persist_case"):
            result = self.gateway_call()

        self.assertTrue(result.ok)
        self.assertEqual("cache", result.data["data_source"])
        self.assertEqual(0, ORDER_STORE[self.order_id]["provider_budget_reserved_points"])
        ledger = ORDER_STORE[self.order_id]["provider_gateway_ledger"]
        self.assertEqual(0, ledger[0]["actual_points"])
        snapshot = CASE_STORE[self.case_id]["verified_company_snapshot"]
        self.assertEqual("cache", snapshot["data_source"])
        self.assertEqual("live", snapshot["origin_data_source"])

    def test_default_qcc_route_reserves_its_six_point_cost(self) -> None:
        qcc_result = {
            "found": True,
            "data": {"name": self.company_a, "creditNumber": self.uscc_a},
            "subject_key": "company:qcc-trace",
            "response_sha256": "7" * 64,
            "queried_at": "2026-07-29T00:00:00",
            "raw_status": 200,
            "data_source": "live",
            "_tokens_cost_estimate": 6,
            "_source": "qcc_mcp",
        }
        with patch.object(provider_gateway, "snap_status", return_value={
            "status": provider_gateway.SnapshotStatus.MISSING,
            "subject_key": "company:missing",
        }), patch("site_config.get_active_provider", return_value="qcc_mcp"), \
             patch("mcp_clients.qcc_get_company_personnel", return_value=qcc_result), \
             patch.object(provider_gateway, "persist_case"):
            result = self.gateway_call()

        self.assertTrue(result.ok)
        ledger = ORDER_STORE[self.order_id]["provider_gateway_ledger"]
        self.assertEqual(6, ledger[0]["reserved_points"])
        self.assertEqual(6, ORDER_STORE[self.order_id]["provider_budget_reserved_points"])

    def test_realistic_qcc_shape_is_adapted_to_traceable_company_envelope(self) -> None:
        realistic_qcc = {
            "found": True,
            "company_name": self.company_a,
            "selected_company": {
                "企业名称": self.company_a,
                "统一社会信用代码": self.uscc_a,
                "法定代表人": "测试法定代表人",
            },
            "key_personnel": {"主要人员": []},
            "_fetched_at": "2026-07-29T00:00:00+00:00",
            "_tokens_cost_estimate": 6,
            "_raw_response_sha256": "a" * 64,
            "_raw_status": 200,
            "_cache_source": "fresh",
        }
        with patch.object(provider_gateway, "snap_status", return_value={
            "status": provider_gateway.SnapshotStatus.MISSING,
            "subject_key": "company:missing",
        }), patch("site_config.get_active_provider", return_value="qcc_mcp"), \
             patch("mcp_clients.qcc_get_company_personnel", return_value=realistic_qcc), \
             patch.object(provider_gateway, "persist_case"):
            result = self.gateway_call()

        self.assertTrue(result.ok, result.error)
        self.assertEqual(self.company_a, result.data["data"]["name"])
        self.assertEqual(self.uscc_a, result.data["data"]["creditNumber"])
        self.assertEqual("qcc_mcp", result.data["provider"])
        self.assertEqual("a" * 64, result.data["response_sha256"])

    def test_billable_qcc_cost_is_kept_when_subject_binding_fails(self) -> None:
        mismatched_qcc = {
            "found": True,
            "company_name": "错误乙企业有限公司",
            "selected_company": {
                "企业名称": "错误乙企业有限公司",
                "统一社会信用代码": "91440101MA5EXAMPA7",
            },
            "key_personnel": {"主要人员": []},
            "_fetched_at": "2026-07-29T00:00:00+00:00",
            "_tokens_cost_estimate": 6,
            "_raw_response_sha256": "b" * 64,
            "_raw_status": 200,
            "_cache_source": "fresh",
        }
        with patch.object(provider_gateway, "snap_status", return_value={
            "status": provider_gateway.SnapshotStatus.MISSING,
            "subject_key": "company:missing",
        }), patch("site_config.get_active_provider", return_value="qcc_mcp"), \
             patch("mcp_clients.qcc_get_company_personnel", return_value=mismatched_qcc), \
             patch.object(provider_gateway, "persist_case"):
            result = self.gateway_call()

        self.assertFalse(result.ok)
        self.assertEqual("SUBJECT_MISMATCH", result.error_code)
        ledger = ORDER_STORE[self.order_id]["provider_gateway_ledger"]
        self.assertEqual("failed_billed", ledger[-1]["status"])
        self.assertEqual(6, ledger[-1]["actual_points"])
        self.assertEqual(6, ORDER_STORE[self.order_id]["provider_budget_reserved_points"])

    def test_legacy_rest_compatibility_function_delegates_to_gateway(self) -> None:
        gateway_result = QueryJobResult(
            job_id="legacy-job", ok=True,
            data={"found": True, "company_name": self.company_a, "data_source": "live"},
        )
        with patch("provider_gateway.ProviderGateway.execute", return_value=gateway_result) as gateway_call:
            result = mcp_clients.jh_rest_get_company_detail(self.company_a)
        self.assertTrue(result["found"])
        self.assertEqual(self.company_a, gateway_call.call_args.kwargs["company_name"])
        self.assertEqual("legacy_compat", gateway_call.call_args.kwargs["purpose"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
