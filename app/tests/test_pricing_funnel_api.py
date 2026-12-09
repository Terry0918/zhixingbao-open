from __future__ import annotations

import os
import sys
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException


APP_DIR = Path(__file__).resolve().parents[1]
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import api_free  # noqa: E402
import api_pay  # noqa: E402
import api_report  # noqa: E402
import provider_gateway  # noqa: E402
from query_models import QueryJobResult  # noqa: E402
from store import REPORT_JOB_STORE, SERVICE_ENTITLEMENT_STORE  # noqa: E402


class PricingFunnelApiTests(unittest.TestCase):
    USCC = "91440300MA5EXAMPA2"

    def setUp(self) -> None:
        self.original_catalog = os.environ.get("ZHXB_PRICING_CATALOG")
        os.environ["ZHXB_PRICING_CATALOG"] = "v2"
        self.case_ids: list[str] = []
        self.order_ids: list[str] = []

    def tearDown(self) -> None:
        if self.original_catalog is None:
            os.environ.pop("ZHXB_PRICING_CATALOG", None)
        else:
            os.environ["ZHXB_PRICING_CATALOG"] = self.original_catalog
        for case_id in self.case_ids:
            api_pay.CASE_STORE.pop(case_id, None)
        for order_id in self.order_ids:
            api_pay.ORDER_STORE.pop(order_id, None)
        for job_id, job in list(REPORT_JOB_STORE.items()):
            if job.get("case_id") in self.case_ids:
                REPORT_JOB_STORE.pop(job_id, None)
        for entitlement_id, entitlement in list(SERVICE_ENTITLEMENT_STORE.items()):
            if entitlement.get("case_id") in self.case_ids:
                SERVICE_ENTITLEMENT_STORE.pop(entitlement_id, None)

    def _free_identity_payload(self, *, cache: bool = False) -> dict:
        return {
            "found": True,
            "data": {
                "name": "目标企业有限公司",
                "creditNumber": self.USCC,
                "juridicalPerson": "李四",
                "companyStatus": "存续",
                "registeredCapital": "1000万元",
                "establishTime": "2020-01-01",
            },
            "subject_key": f"company:{self.USCC}:abc",
            "response_sha256": "a" * 64,
            "queried_at": "2026-07-31T10:00:00",
            "data_source": "cache" if cache else "live",
        }

    def _name_lead(self, *, provider_data: dict | None = None, cache: bool = False) -> dict:
        with patch.object(
            api_free, "snap_status",
            return_value={"status": api_free.SnapshotStatus.FRESH if cache else api_free.SnapshotStatus.MISSING},
        ), patch.object(
            api_free, "check_daily_counter", return_value=(True, 2)
        ), patch.object(api_free, "refund_daily_counter"), patch.object(
            api_free, "persist_case"
        ), patch.object(api_free.ProviderGateway, "execute") as provider:
            provider.return_value = QueryJobResult(
                job_id="FREE_CHECK",
                ok=True,
                data=provider_data or self._free_identity_payload(cache=cache),
            )
            result = api_free.company_name_lookup(api_free.CompanyNameIn(
                client_name="张三",
                client_phone="13800138000",
                case_location="东莞市",
                query_consent=True,
                company_name="目标企业有限公司",
                uscc=self.USCC,
            ))
        self.assertEqual(1, provider.call_count)
        self.case_ids.append(result["case_id"])
        return result

    def test_zero_yuan_check_returns_company_identity(self) -> None:
        result = self._name_lead()

        self.assertEqual("free_checked", result["status"])
        self.assertEqual("目标企业有限公司", result["company_name"])
        self.assertEqual(self.USCC, result["uscc"])
        self.assertEqual("李四", result["legal_representative"])
        self.assertEqual("存续", result["registration_status"])
        self.assertEqual("identity_1", result["next_sku"])

    def test_zero_yuan_cache_hit_returns_full_identity_without_consuming_quota(self) -> None:
        result = self._name_lead(cache=True)

        self.assertEqual("fresh", result["cache_status"])
        self.assertEqual("目标企业有限公司", result["company_name"])
        self.assertEqual(self.USCC, result["uscc"])
        self.assertEqual("李四", result["legal_representative"])
        self.assertEqual("存续", result["registration_status"])

    def test_zero_yuan_provider_timeout_returns_safe_chinese_message(self) -> None:
        with patch.object(
            api_free, "snap_status", return_value={"status": api_free.SnapshotStatus.MISSING}
        ), patch.object(
            api_free, "check_daily_counter", return_value=(True, 2)
        ), patch.object(api_free, "refund_daily_counter"), patch.object(
            api_free, "persist_case"
        ), patch.object(api_free.ProviderGateway, "execute") as provider:
            provider.return_value = QueryJobResult(
                job_id="FREE_CHECK_TIMEOUT",
                ok=False,
                error=(
                    "ReadTimeout: HTTPSConnectionPool(host='www.kqdaas.com', port=443): "
                    "Read timed out. (read timeout=12)"
                ),
                error_code="PROVIDER_ERROR",
            )
            result = api_free.company_name_lookup(api_free.CompanyNameIn(
                client_name="张三",
                client_phone="13800138000",
                case_location="东莞市",
                query_consent=True,
                company_name="东莞达明发展有限公司",
                uscc="91440300MA5EXAMPL9",
            ))

        self.case_ids.append(result["case_id"])
        self.assertFalse(result["ok"])
        self.assertEqual("供应商查询超时，请稍后重试；本次不计入今日免费次数", result["message"])
        self.assertNotIn("HTTPSConnectionPool", result["message"])

    def test_zero_yuan_name_lookup_rejects_ip_after_daily_limit(self) -> None:
        body = api_free.CompanyNameIn(
            client_name="张三",
            client_phone="13800138000",
            case_location="东莞市",
            query_consent=True,
            company_name="目标企业有限公司",
            uscc=self.USCC,
        )

        with patch.object(
            api_free, "snap_status",
            return_value={"status": api_free.SnapshotStatus.MISSING},
        ), patch.object(api_free, "check_daily_counter", return_value=(False, 0)), \
                patch.object(api_free, "persist_case") as persist, \
                patch.object(api_free.ProviderGateway, "execute") as provider:
            with self.assertRaises(HTTPException) as caught:
                api_free.company_name_lookup(body)

        self.assertEqual(429, caught.exception.status_code)
        persist.assert_not_called()
        provider.assert_not_called()

    def test_zero_yuan_name_limit_survives_daily_counter_cleanup(self) -> None:
        import rate_limit

        original = {
            "buckets": dict(rate_limit._mem_state.get("buckets", {})),
            "day_counters": dict(rate_limit._mem_state.get("day_counters", {})),
        }
        counter_key = f"free-check:203.0.113.10:{rate_limit._today_key()}"
        try:
            rate_limit._mem_state["buckets"] = {}
            rate_limit._mem_state["day_counters"] = {counter_key: 3}

            rate_limit.cleanup_expired()

            self.assertEqual(3, rate_limit._mem_state["day_counters"].get(counter_key))
        finally:
            rate_limit._mem_state.clear()
            rate_limit._mem_state.update(original)

    def test_v2_order_uses_server_quote_and_ignores_client_amount(self) -> None:
        lead = self._name_lead()
        with patch.object(api_pay, "persist_order"), patch.object(api_pay, "persist_case"):
            order = api_pay.create_pay(api_pay.PayIn(
                case_id=lead["case_id"],
                target_sku="identity_1",
                client_amount="0.01",
            ))
        self.order_ids.append(order.order_id)
        stored = api_pay.ORDER_STORE[order.order_id]

        self.assertEqual(1.0, order.price)
        self.assertEqual("identity_1", stored["sku"])
        self.assertEqual(100, stored["list_price_fen"])
        self.assertEqual(0, stored["credited_fen"])
        self.assertEqual(100, stored["payable_fen"])

    def test_v2_plan_endpoint_returns_complete_server_catalog(self) -> None:
        result = api_pay.list_plans()

        self.assertEqual("v2", result["catalog_version"])
        self.assertEqual(
            [
                "name_free", "identity_1", "screening_9", "full_49",
                "interpret_89", "strategy_399",
            ],
            [item["key"] for item in result["plans"]],
        )
        full = next(item for item in result["plans"] if item["key"] == "full_49")
        self.assertEqual(4900, full["price_fen"])
        self.assertEqual("pro", full["report_plan"])
        self.assertIn("report:pro", full["entitlements"])

    def test_identity_one_returns_workforce_litigation_and_abnormal_metrics(self) -> None:
        lead = self._name_lead()
        case_id = lead["case_id"]
        order_id = "PAY_IDENTITY_TEST"
        self.order_ids.append(order_id)
        api_pay.ORDER_STORE[order_id] = {
            "order_id": order_id,
            "case_id": case_id,
            "sku": "identity_1",
            "catalog_version": "v2",
            "plan": "initial",
            "price": 1.0,
            "payable_fen": 100,
            "status": "awaiting_payment",
        }
        body = api_free.IdentityConfirmIn(order_id=order_id, uscc="")
        with self.assertRaises(HTTPException) as caught:
            api_free.confirm_paid_identity(body)
        self.assertEqual(402, caught.exception.status_code)

        api_pay.ORDER_STORE[order_id]["status"] = "paid"
        metric_results = {
            "jh_business_count": {"data": {"operationExcepteNum": 0, "total": 0}},
            "jh_judicial_count": {"data": {"judicialDocumentsNum": 12, "casesInfoNum": 3}},
            "jh_latest_annual_report": {"data": {
                "report": {"reportName": "2025年度报告"},
                "detail": {"employeeCount": "26人", "socialSecurity": {"yanglaobxNum": "21人"}},
            }},
        }
        def metric_result(**kwargs):
            return QueryJobResult(
                job_id="IDENTITY_METRIC",
                ok=True,
                data={
                    "found": True,
                    "dataset_id": kwargs["dataset_id"],
                    "subject_key": "company:metric:test",
                    "queried_at": "2026-08-01T10:00:00",
                    **metric_results[kwargs["dataset_id"]],
                },
            )

        with patch.object(api_free.ProviderGateway, "execute", side_effect=metric_result) as provider, \
                patch.object(api_free, "persist_case"), patch.object(api_free, "persist_order"):
            first = api_free.confirm_paid_identity(body)
            second = api_free.confirm_paid_identity(body)

        self.assertEqual(3, provider.call_count)
        self.assertEqual("initial_report_ready", first["status"])
        self.assertEqual("91440300MA5EXAMPA2", first["uscc"])
        self.assertEqual("李四", first["legal_representative"])
        self.assertEqual("26人", first["workforce"]["employee_count"])
        self.assertEqual("21人", first["social_security"]["insured_count"])
        self.assertEqual(12, first["litigation_counts"]["judicial_documents"])
        self.assertEqual(3, first["litigation_counts"]["case_filings"])
        self.assertEqual(0, first["business_abnormal"]["count"])
        self.assertEqual("2025年度报告", first["workforce"]["period"])
        self.assertEqual(first, second)
        self.assertTrue(api_pay.CASE_STORE[case_id]["subject_verified"])

    def test_identity_confirmation_accepts_equivalent_full_width_parentheses(self) -> None:
        case_id = "CASE_IDENTITY_PARENTHESES"
        order_id = "PAY_IDENTITY_PARENTHESES"
        self.case_ids.append(case_id)
        self.order_ids.append(order_id)
        api_pay.CASE_STORE[case_id] = {
            "case_id": case_id,
            "company_name": "示例恒海股权投资合伙企业(有限合伙)",
        }
        api_pay.ORDER_STORE[order_id] = {
            "order_id": order_id,
            "case_id": case_id,
            "sku": "identity_1",
            "catalog_version": "v2",
            "plan": "identity",
            "status": "paid",
        }
        provider_data = {
            "found": True,
            "data": {
                "name": "示例恒海股权投资合伙企业（有限合伙）",
                "creditNumber": "91441900MA5EXAMPA8",
                "juridicalPerson": "测试法人",
            },
            "subject_key": "company:91441900MA5EXAMPA8:test",
            "response_sha256": "b" * 64,
            "data_source": "live",
        }
        with patch.object(
            api_free.ProviderGateway,
            "execute",
            return_value=QueryJobResult(job_id="IDENTITY_PARENTHESES", ok=True, data=provider_data),
        ), patch.object(api_free, "persist_case"), patch.object(api_free, "persist_order"):
            result = api_free.confirm_paid_identity(api_free.IdentityConfirmIn(
                order_id=order_id,
                uscc="91441900MA5EXAMPA8",
            ))

        self.assertEqual("identity_verified", result["status"])
        self.assertEqual("示例恒海股权投资合伙企业（有限合伙）", result["company_name"])

    def test_server_quote_supports_direct_cross_level_upgrade(self) -> None:
        lead = self._name_lead()
        case_id = lead["case_id"]
        self.order_ids.append("PAY_ONE")
        api_pay.ORDER_STORE["PAY_ONE"] = {
            "order_id": "PAY_ONE",
            "case_id": case_id,
            "sku": "identity_1",
            "catalog_version": "v2",
            "status": "paid",
            "paid_fen": 100,
        }

        quote = api_pay.quote_product(api_pay.ProductQuoteIn(
            case_id=case_id,
            target_sku="full_49",
        ))

        self.assertEqual(4900, quote["list_price_fen"])
        self.assertEqual(100, quote["credited_fen"])
        self.assertEqual(4800, quote["payable_fen"])
        self.assertEqual(["PAY_ONE"], quote["credit_order_ids"])

    def test_fully_credited_upgrade_is_granted_without_an_unpayable_zero_yuan_order(self) -> None:
        case_id = "CASE_FULLY_CREDITED"
        source_order_id = "PAY_LEGACY_BASIC_49"
        self.case_ids.append(case_id)
        self.order_ids.append(source_order_id)
        api_pay.CASE_STORE[case_id] = {"case_id": case_id, "subject_verified": True}
        api_pay.ORDER_STORE[source_order_id] = {
            "order_id": source_order_id,
            "case_id": case_id,
            "plan": "basic",
            "catalog_version": "v1",
            "status": "paid",
            "price": 49.0,
            "paid_fen": 4900,
        }

        with patch.object(api_pay, "persist_order"), patch.object(
            api_pay, "persist_case"
        ), patch.object(api_pay, "enqueue_report_job"), patch(
            "report_jobs.persist_report_job"
        ), patch("service_entitlements.persist_service_entitlement"):
            result = api_pay.create_pay(api_pay.PayIn(
                case_id=case_id,
                target_sku="full_49",
            ))

        self.order_ids.append(result.order_id)
        stored = api_pay.ORDER_STORE[result.order_id]
        report_jobs = [job for job in REPORT_JOB_STORE.values() if job.get("order_id") == result.order_id]
        pro_rights = [
            item for item in SERVICE_ENTITLEMENT_STORE.values()
            if item.get("source_order_id") == result.order_id
            and item.get("entitlement_type") == "report:pro"
        ]

        self.assertEqual("paid", result.status)
        self.assertEqual(0.0, result.price)
        self.assertEqual("same_case_credit", stored["payment_method"])
        self.assertEqual(4900, stored["credited_fen"])
        self.assertEqual(0, stored["paid_fen"])
        self.assertEqual(1, len(report_jobs))
        self.assertEqual(1, len(pro_rights))

    def test_paid_identity_order_passes_provider_policy_with_initial_report_budget(self) -> None:
        case_id = "CASE_IDENTITY_POLICY"
        order_id = "PAY_IDENTITY_POLICY"
        self.case_ids.append(case_id)
        self.order_ids.append(order_id)
        api_pay.CASE_STORE[case_id] = {
            "case_id": case_id,
            "company_name": "目标企业有限公司",
            "query_consent": True,
            "lead_captured": True,
        }
        api_pay.ORDER_STORE[order_id] = {
            "order_id": order_id,
            "case_id": case_id,
            "sku": "identity_1",
            "plan": "identity",
            "status": "paid",
        }
        provider_data = {
            "found": True,
            "data": {
                "name": "目标企业有限公司",
                "creditNumber": "91440300MA5EXAMPA2",
                "juridicalPerson": "李四",
            },
            "data_source": "live",
        }
        with patch.object(provider_gateway, "snap_status", return_value={
            "status": provider_gateway.SnapshotStatus.MISSING,
        }), patch.object(
            provider_gateway, "_claim_gateway_entry", return_value=("execute", None)
        ), patch.object(
            provider_gateway, "mark_gateway_inflight"
        ), patch.object(
            provider_gateway, "_jinghai_search_company_exact", return_value=provider_data
        ) as live_call, patch.object(
            provider_gateway, "_bind_verified_company_snapshot", return_value=None
        ), patch.object(provider_gateway, "_finalize_gateway_entry"):
            result = provider_gateway.ProviderGateway.execute(
                dataset_id="company_search_list",
                subject_key=f"case:{case_id}",
                order_id=order_id,
                case_id=case_id,
                actor=f"order:{order_id}",
                purpose="paid_identity_confirm",
                company_name="目标企业有限公司",
                tier="identity",
            )

        self.assertTrue(result.ok, result.error_code)
        self.assertEqual(1, live_call.call_count)
        self.assertEqual(20, provider_gateway._plan_budget("identity"))

    def test_interpret_payment_creates_pro_report_and_one_consult_entitlement(self) -> None:
        from service_entitlements import SERVICE_ENTITLEMENT_STORE

        case_id = "CASE_INTERPRET"
        order_id = "PAY_INTERPRET"
        self.case_ids.append(case_id)
        self.order_ids.append(order_id)
        api_pay.CASE_STORE[case_id] = {"case_id": case_id, "subject_verified": True}
        api_pay.ORDER_STORE[order_id] = {
            "order_id": order_id,
            "case_id": case_id,
            "sku": "interpret_99",
            "catalog_version": "v2",
            "plan": "pro",
            "price": 99.0,
            "payable_fen": 9900,
            "status": "awaiting_payment",
        }
        with patch.object(api_pay, "persist_order"), patch.object(
            api_pay, "ensure_report_job", return_value={"job_id": "JOB_INTERPRET"}
        ) as ensure_job, patch.object(api_pay, "enqueue_report_job"), patch(
            "service_entitlements.persist_service_entitlement"
        ):
            first, first_idempotent = api_pay.mark_order_paid(
                order_id,
                confirmed_amount="99.00",
                reviewer="test",
                payment_method="epay",
                allowed_statuses={"awaiting_payment"},
                channel_trade_no="TRADE_INTERPRET",
            )
            second, second_idempotent = api_pay.mark_order_paid(
                order_id,
                confirmed_amount="99.00",
                reviewer="test",
                payment_method="epay",
                allowed_statuses={"awaiting_payment"},
                channel_trade_no="TRADE_INTERPRET",
            )

        self.assertFalse(first_idempotent)
        self.assertTrue(second_idempotent)
        self.assertEqual(9900, first["paid_fen"])
        ensure_job.assert_called_with(case_id, order_id, "pro")
        consults = [
            item for item in SERVICE_ENTITLEMENT_STORE.values()
            if item.get("case_id") == case_id
            and item.get("entitlement_type") == "consult:15m"
        ]
        self.assertEqual(1, len(consults))

    def test_generic_upgrade_uses_target_sku_and_same_case_credit(self) -> None:
        case_id = "CASE_GENERIC_UPGRADE"
        source_order_id = "PAY_GENERIC_SOURCE"
        self.case_ids.append(case_id)
        self.order_ids.append(source_order_id)
        api_pay.CASE_STORE[case_id] = {"case_id": case_id}
        api_pay.ORDER_STORE[source_order_id] = {
            "order_id": source_order_id,
            "case_id": case_id,
            "sku": "identity_1",
            "catalog_version": "v2",
            "plan": "identity",
            "status": "paid",
            "paid_fen": 100,
        }
        with patch.object(api_pay, "persist_order"), patch.object(api_pay, "persist_upgrade"):
            result = api_pay.upgrade(api_pay.UpgradeIn(
                order_id=source_order_id,
                target_sku="strategy_399",
            ))
        self.order_ids.append(result.new_order_id)
        stored = api_pay.ORDER_STORE[result.new_order_id]

        self.assertEqual("strategy_399", stored["sku"])
        self.assertEqual(39900, stored["list_price_fen"])
        self.assertEqual(100, stored["credited_fen"])
        self.assertEqual(39800, stored["payable_fen"])

    def test_activation_code_model_supports_v2_sku_and_credit_value(self) -> None:
        body = api_pay.BetaCodeCreateIn(
            sku="strategy_399",
            expires_minutes=60,
            purpose="sale",
            credit_value_fen=39900,
        )

        self.assertEqual("strategy_399", body.sku)
        self.assertEqual(39900, body.credit_value_fen)

    def test_identity_activation_code_redirects_to_confirmation_and_stays_non_revenue(self) -> None:
        case_id = "CASE_IDENTITY_CODE"
        order_id = "PAY_IDENTITY_CODE"
        self.case_ids.append(case_id)
        self.order_ids.append(order_id)
        api_pay.CASE_STORE[case_id] = {"case_id": case_id, "company_name": "目标企业有限公司"}
        api_pay.ORDER_STORE[order_id] = {
            "order_id": order_id,
            "case_id": case_id,
            "sku": "identity_1",
            "catalog_version": "v2",
            "plan": "identity",
            "price": 1.0,
            "status": "awaiting_payment",
            "expires_at": 4_102_444_800,
        }
        api_pay.BETA_CODE_STORE.clear()
        try:
            with patch.dict(os.environ, {
                "ZHXB_ADMIN_TOKEN": "ACTIVATION-ADMIN",
                "ZHXB_BETA_CODE_ENABLED": "true",
            }, clear=False), patch.object(
                api_pay,
                "persist_beta_code",
                side_effect=lambda code_hash, record: api_pay.BETA_CODE_STORE.__setitem__(code_hash, dict(record)),
            ), patch.object(
                api_pay,
                "redeem_beta_code_atomic",
                side_effect=lambda code_hash, beta, oid, order: (
                    api_pay.BETA_CODE_STORE.__setitem__(code_hash, dict(beta)),
                    api_pay.ORDER_STORE.__setitem__(oid, dict(order)),
                ),
            ), patch.object(
                api_pay, "create_entitlements_for_paid_order", return_value=[],
            ):
                generated = api_pay.generate_beta_code(
                    api_pay.BetaCodeCreateIn(sku="identity_1", purpose="demo"),
                    x_admin_token="ACTIVATION-ADMIN",
                )
                result = api_pay.redeem_beta_code(api_pay.BetaCodeRedeemIn(
                    order_id=order_id, code=generated["code"],
                ))

            self.assertIn("/subject-confirm.html", result["next_url"])
            self.assertTrue(api_pay.ORDER_STORE[order_id]["non_revenue"])
            self.assertEqual(0, api_pay.ORDER_STORE[order_id]["paid_fen"])
            self.assertEqual(0, api_pay.ORDER_STORE[order_id]["credit_value_fen"])
        finally:
            api_pay.BETA_CODE_STORE.clear()

    def test_activation_code_concurrent_redemption_unlocks_only_one_order(self) -> None:
        cases = ["CASE_CODE_A", "CASE_CODE_B"]
        orders = ["PAY_CODE_A", "PAY_CODE_B"]
        self.case_ids.extend(cases)
        self.order_ids.extend(orders)
        for case_id, order_id in zip(cases, orders):
            api_pay.CASE_STORE[case_id] = {"case_id": case_id, "company_name": "目标企业有限公司"}
            api_pay.ORDER_STORE[order_id] = {
                "order_id": order_id, "case_id": case_id, "sku": "full_49",
                "catalog_version": "v2", "plan": "pro", "price": 49.0,
                "status": "awaiting_payment", "expires_at": 4_102_444_800,
            }
        api_pay.BETA_CODE_STORE.clear()
        api_pay._BETA_REDEEM_FAILURES.clear()
        results: list[str] = []
        barrier = threading.Barrier(2)

        def persist_code(code_hash: str, record: dict) -> None:
            api_pay.BETA_CODE_STORE[code_hash] = dict(record)

        def redeem_atomic(code_hash: str, beta: dict, order_id: str, order: dict) -> None:
            api_pay.BETA_CODE_STORE[code_hash] = dict(beta)
            api_pay.ORDER_STORE[order_id] = dict(order)

        try:
            with patch.dict(os.environ, {
                "ZHXB_ADMIN_TOKEN": "ACTIVATION-ADMIN",
                "ZHXB_BETA_CODE_ENABLED": "true",
            }, clear=False), patch.object(api_pay, "persist_beta_code", side_effect=persist_code), patch.object(
                api_pay, "redeem_beta_code_atomic", side_effect=redeem_atomic,
            ), patch.object(api_pay, "create_entitlements_for_paid_order", return_value=[]), patch.object(
                api_pay, "ensure_report_job", return_value={"job_id": "JOB_CODE", "status": "ready"},
            ), patch.object(api_pay, "enqueue_report_job"):
                generated = api_pay.generate_beta_code(
                    api_pay.BetaCodeCreateIn(sku="full_49", purpose="demo"),
                    x_admin_token="ACTIVATION-ADMIN",
                )

                def worker(order_id: str) -> None:
                    barrier.wait()
                    try:
                        api_pay.redeem_beta_code(api_pay.BetaCodeRedeemIn(
                            order_id=order_id, code=generated["code"],
                        ))
                        results.append("paid")
                    except HTTPException as exc:
                        results.append(f"rejected:{exc.status_code}")

                threads = [threading.Thread(target=worker, args=(order_id,)) for order_id in orders]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(5)

            self.assertEqual(1, results.count("paid"))
            self.assertEqual(1, len([value for value in results if value.startswith("rejected:")]))
            self.assertEqual(1, len([o for o in orders if api_pay.ORDER_STORE[o]["status"] == "paid"]))
        finally:
            api_pay.BETA_CODE_STORE.clear()
            api_pay._BETA_REDEEM_FAILURES.clear()

    def test_paid_identity_order_redirects_to_identity_confirmation(self) -> None:
        order_id = "PAY_IDENTITY_REDIRECT"
        self.order_ids.append(order_id)
        api_pay.ORDER_STORE[order_id] = {
            "order_id": order_id,
            "case_id": "CASE_IDENTITY_REDIRECT",
            "sku": "identity_1",
            "catalog_version": "v2",
            "plan": "identity",
            "price": 1.0,
            "status": "paid",
        }

        result = api_pay.get_order(order_id)

        self.assertIn("/subject-confirm.html", result["next_url"])
        self.assertIn(order_id, result["next_url"])
        self.assertEqual("identity_1", result["sku"])

    def test_report_products_require_paid_initial_report(self) -> None:
        lead = self._name_lead()
        with self.assertRaises(HTTPException) as caught:
            api_pay.create_pay(api_pay.PayIn(
                case_id=lead["case_id"], target_sku="screening_9",
            ))
        self.assertEqual(409, caught.exception.status_code)
        self.assertEqual("initial_report_required", caught.exception.detail["code"])

    def test_report_products_allowed_after_paid_initial_report(self) -> None:
        lead = self._name_lead()
        order_id = "PAY_INITIAL_ALLOWS_REPORT"
        self.order_ids.append(order_id)
        api_pay.ORDER_STORE[order_id] = {
            "order_id": order_id,
            "case_id": lead["case_id"],
            "sku": "identity_1",
            "catalog_version": "v2",
            "plan": "initial",
            "status": "paid",
            "paid_fen": 100,
        }
        with patch.object(api_pay, "persist_order"), patch.object(api_pay, "persist_case"):
            result = api_pay.create_pay(api_pay.PayIn(
                case_id=lead["case_id"], target_sku="screening_9",
            ))
        self.order_ids.append(result.order_id)
        self.assertEqual("screening_9", result.sku)
        self.assertEqual(800, result.payable_fen)

    def test_lookup_finds_paid_identity_without_report_job(self) -> None:
        case_id = "CASE_IDENTITY_LOOKUP"
        order_id = "PAY_IDENTITY_LOOKUP"
        phone = "13800000003"
        self.case_ids.append(case_id)
        self.order_ids.append(order_id)
        api_pay.CASE_STORE[case_id] = {
            "case_id": case_id, "client_name": "李四", "client_phone": phone,
            "company_name": "目标企业有限公司", "subject_verified": True,
            "status": "identity_verified",
        }
        api_pay.ORDER_STORE[order_id] = {
            "order_id": order_id, "case_id": case_id, "sku": "identity_1",
            "catalog_version": "v2", "plan": "identity", "status": "paid",
        }
        api_report._REPORT_LOOKUP_ATTEMPTS.clear()
        with patch.dict(os.environ, {"ZHXB_REPORT_LINK_SECRET": "test-secret"}):
            result = api_report.lookup_reports(api_report.ReportLookupIn(
                name="李四", phone=phone,
            ))

        self.assertEqual(1, len(result["items"]))
        self.assertEqual("identity_1", result["items"][0]["sku"])
        self.assertEqual("identity_verified", result["items"][0]["status"])
        self.assertIn("/subject-confirm.html", result["items"][0]["next_url"])

    def test_report_customer_label_comes_from_paid_sku_not_internal_plan(self) -> None:
        case_id = "CASE_FULL_REPORT_LABEL"
        order_id = "PAY_FULL_REPORT_LABEL"
        self.case_ids.append(case_id)
        self.order_ids.append(order_id)
        api_pay.CASE_STORE[case_id] = {"case_id": case_id, "subject_verified": True}
        api_pay.ORDER_STORE[order_id] = {
            "order_id": order_id,
            "case_id": case_id,
            "sku": "full_49",
            "catalog_version": "v2",
            "plan": "pro",
            "status": "paid",
            "list_price_fen": 4900,
            "payable_fen": 4000,
            "credited_fen": 900,
        }
        base_report = {"plan": "pro", "tier": "pro", "plan_name": "99元内部档位"}
        with patch.object(api_report, "snapshot_for", return_value={"company": {}}), patch.object(
            api_report, "ensure_report_job", return_value={"job_id": "JOB_LABEL", "status": "ready"}
        ), patch.object(api_report, "build_report", return_value=base_report):
            result = api_report.get_report(case_id, order_id=order_id)

        self.assertEqual("full_49", result["sku"])
        self.assertEqual("49元·完整执行分析报告", result["plan_name"])
        self.assertEqual(900, result["credited_fen"])
        self.assertNotIn("99元内部档位", str(result))


if __name__ == "__main__":
    unittest.main()
