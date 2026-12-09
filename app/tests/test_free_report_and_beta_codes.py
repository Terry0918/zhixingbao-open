from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException, Request
from pydantic import ValidationError


APP_DIR = Path(__file__).resolve().parents[1]
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import api_free  # noqa: E402
import api_pay  # noqa: E402
import api_report  # noqa: E402
from query_models import QueryJobResult  # noqa: E402
from store import CASE_STORE, ORDER_STORE, init_db  # noqa: E402


init_db()


class FreeIdentityAndReportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.created_case_ids: list[str] = []

    def test_free_daily_limit_is_configurable_but_bounded(self) -> None:
        with patch.dict(os.environ, {"ZHXB_FREE_DAILY_LIMIT": "25"}):
            self.assertEqual(api_free._daily_limit(), 25)
        with patch.dict(os.environ, {"ZHXB_FREE_DAILY_LIMIT": "999"}):
            self.assertEqual(api_free._daily_limit(), 100)
        with patch.dict(os.environ, {"ZHXB_FREE_DAILY_LIMIT": "invalid"}):
            self.assertEqual(api_free._daily_limit(), 10)

    def tearDown(self) -> None:
        for case_id in self.created_case_ids:
            CASE_STORE.pop(case_id, None)

    @staticmethod
    def request() -> Request:
        return Request({
            "type": "http",
            "method": "POST",
            "path": "/api/free/company-confirm",
            "headers": [],
            "client": ("127.0.0.1", 12345),
        })

    def valid_body(self, **overrides):
        values = {
            "client_name": "张三",
            "client_phone": "13800138000",
            "case_location": "广东省东莞市",
            "query_consent": True,
            "company_name": "东莞市轨道交通有限公司",
            "uscc": "91440300MA5EXAMPA4",
        }
        values.update(overrides)
        return api_free.CompanyConfirmIn(**values)

    def test_free_lookup_requires_location_and_explicit_consent(self) -> None:
        with self.assertRaises(ValidationError):
            api_free.CompanyConfirmIn(
                client_name="张三",
                client_phone="13800138000",
                company_name="东莞市轨道交通有限公司",
                uscc="91440300MA5EXAMPA4",
            )
        with self.assertRaises(ValidationError):
            self.valid_body(query_consent=False)

    def test_free_lookup_creates_lead_and_returns_only_verified_three_elements(self) -> None:
        provider_data = {
            "found": True,
            "data": {
                "name": "东莞市轨道交通有限公司",
                "creditNumber": "91440300MA5EXAMPA4",
                "juridicalPerson": "测试法定代表人",
                "registeredCapital": "应被免费响应过滤",
            },
            "subject_key": "company:91440300MA5EXAMPA4:trace",
            "response_sha256": "a" * 64,
            "queried_at": "2026-07-29T12:00:00+08:00",
            "raw_status": 200,
            "data_source": "live",
        }
        gateway_result = QueryJobResult(
            job_id="free-three-elements",
            ok=True,
            data=provider_data,
            source="live",
        )
        with patch.object(api_free, "snap_status", return_value={
            "status": api_free.SnapshotStatus.MISSING,
            "subject_key": "company:missing",
        }), patch.object(api_free, "check_daily_counter", return_value=(True, 9)), \
             patch.object(api_free, "persist_case", wraps=api_free.persist_case) as persist_case, \
             patch.object(api_free.ProviderGateway, "execute", return_value=gateway_result) as gateway:
            result = api_free.company_confirm(self.request(), self.valid_body())

        case_id = result["case_id"]
        self.created_case_ids.append(case_id)
        self.assertEqual("live_matched", result["route"])
        self.assertEqual({"name", "uscc", "legalRepresentative"}, set(result["candidates"][0]))
        self.assertEqual("测试法定代表人", result["candidates"][0]["legalRepresentative"])
        self.assertEqual("广东省东莞市", CASE_STORE[case_id]["case_location"])
        self.assertTrue(CASE_STORE[case_id]["query_consent"])
        self.assertTrue(CASE_STORE[case_id]["lead_captured"])
        self.assertEqual("free_subject_confirm", gateway.call_args.kwargs["purpose"])
        persist_case.assert_called()

    def test_verified_real_case_can_read_free_draft_without_order(self) -> None:
        case_id = "TEST_FREE_DRAFT_CASE"
        self.created_case_ids.append(case_id)
        CASE_STORE[case_id] = {
            "case_id": case_id,
            "clue_id": case_id,
            "client_name": "张三",
            "client_phone": "13800138000",
            "case_location": "广东省东莞市",
            "query_consent": True,
            "company_name": "东莞市轨道交通有限公司",
            "subject_name": "东莞市轨道交通有限公司",
            "credit_code": "91440300MA5EXAMPA4",
            "subject_verified": True,
            "verified_company_snapshot": {
                "verified": True,
                "case_id": case_id,
                "requested_company_name": "东莞市轨道交通有限公司",
                "requested_uscc": "91440300MA5EXAMPA4",
                "company": {
                    "current_name": "东莞市轨道交通有限公司",
                    "credit_code": "91440300MA5EXAMPA4",
                    "juridicalPerson": "测试法定代表人",
                    "registered_capital": "不应出现在免费响应",
                },
                "company_fields": {
                    "name": "东莞市轨道交通有限公司",
                    "creditNumber": "91440300MA5EXAMPA4",
                    "juridicalPerson": "测试法定代表人",
                },
                "provider": "jinghai_rest",
                "subject_key": "company:91440300MA5EXAMPA4:trace",
                "response_sha256": "b" * 64,
                "queried_at": "2026-07-29T12:00:00+08:00",
                "raw_status": 200,
                "data_source": "live",
                "limitations": ["仅查询企业身份三要素；案件、执行、财产未查询。"],
            },
        }

        with patch.object(api_report, "persist_report"):
            report = api_report.get_report(case_id, order_id=None, plan="free")

        self.assertEqual("free", report["tier"])
        self.assertEqual("0元主体确认初稿", report["plan_name"])
        self.assertEqual({
            "current_name": "东莞市轨道交通有限公司",
            "credit_code": "91440300MA5EXAMPA4",
            "legal_representative": "测试法定代表人",
        }, report["subject"])
        self.assertEqual([], report["execution_records"])
        self.assertEqual([], report["asset_clues"])
        self.assertIn("案件情况", report["locked_sections"])
        self.assertTrue(report["upgrade_teaser"])

    def test_name_only_lookup_accepts_provider_uscc_when_report_revalidates_snapshot(self) -> None:
        case_id = "TEST_NAME_ONLY_FREE_DRAFT"
        self.created_case_ids.append(case_id)
        CASE_STORE[case_id] = {
            "case_id": case_id,
            "company_name": "华为技术有限公司",
            "subject_name": "华为技术有限公司",
            "credit_code": "91440300MA5EXAMPA1",
            "subject_verified": True,
            "verified_company_snapshot": {
                "verified": True,
                "case_id": case_id,
                "requested_company_name": "华为技术有限公司",
                "requested_uscc": "",
                "company": {
                    "current_name": "华为技术有限公司",
                    "credit_code": "91440300MA5EXAMPA1",
                    "juridicalPerson": "赵明路",
                },
                "provider": "jinghai_rest",
                "subject_key": "company:91440300MA5EXAMPA1:trace",
                "response_sha256": "c" * 64,
                "queried_at": "2026-07-30T09:00:00+08:00",
                "raw_status": 200,
                "data_source": "live",
            },
        }

        with patch.object(api_report, "persist_report"):
            report = api_report.build_free_report(case_id)

        self.assertEqual("91440300MA5EXAMPA1", report["subject"]["credit_code"])


class BetaCodeAndPaidRedirectTests(unittest.TestCase):
    def setUp(self) -> None:
        self.case_id = "TEST_BETA_CODE_CASE"
        self.order_id = "PAY_basic_BETA_CODE"
        CASE_STORE[self.case_id] = {
            "case_id": self.case_id,
            "company_name": "测试内测码有限公司",
        }
        ORDER_STORE[self.order_id] = {
            "order_id": self.order_id,
            "case_id": self.case_id,
            "plan": "basic",
            "plan_name": "49元·单主体线索初筛",
            "price": 49.0,
            "status": "awaiting_payment",
            "expires_at": 4102444800,
        }
        beta_store = getattr(api_pay, "BETA_CODE_STORE", None)
        if isinstance(beta_store, dict):
            beta_store.clear()
        failures = getattr(api_pay, "_BETA_REDEEM_FAILURES", None)
        if isinstance(failures, dict):
            failures.clear()

    def tearDown(self) -> None:
        CASE_STORE.pop(self.case_id, None)
        ORDER_STORE.pop(self.order_id, None)
        beta_store = getattr(api_pay, "BETA_CODE_STORE", None)
        if isinstance(beta_store, dict):
            beta_store.clear()

    def test_one_time_beta_code_hashes_secret_and_unlocks_only_once(self) -> None:
        generate = getattr(api_pay, "generate_beta_code", None)
        redeem = getattr(api_pay, "redeem_beta_code", None)
        self.assertTrue(callable(generate), "后台内测码生成功能缺失")
        self.assertTrue(callable(redeem), "付款页内测码兑换功能缺失")

        with patch.dict(os.environ, {
            "ZHXB_BETA_CODE_ENABLED": "true",
            "ZHXB_ADMIN_TOKEN": "TEST-ADMIN-TOKEN",
        }, clear=False):
            generated = generate(
                api_pay.BetaCodeCreateIn(plan="basic", expires_minutes=30),
                x_admin_token="TEST-ADMIN-TOKEN",
            )
            code = generated["code"]
            self.assertNotIn(code, api_pay.BETA_CODE_STORE)
            self.assertTrue(all(code not in str(item) for item in api_pay.BETA_CODE_STORE.values()))

            unlocked = redeem(api_pay.BetaCodeRedeemIn(
                order_id=self.order_id,
                code=code,
            ))
            self.assertEqual("paid", ORDER_STORE[self.order_id]["status"])
            self.assertEqual("beta_code", ORDER_STORE[self.order_id]["payment_method"])
            self.assertTrue(ORDER_STORE[self.order_id]["non_revenue_test_unlock"])
            self.assertEqual(
                f"/report.html?case_id={self.case_id}&order_id={self.order_id}",
                unlocked["next_url"],
            )
            with self.assertRaises(HTTPException) as replay:
                redeem(api_pay.BetaCodeRedeemIn(order_id=self.order_id, code=code))
            self.assertEqual(409, replay.exception.status_code)

    def test_paid_order_status_returns_server_bound_next_url(self) -> None:
        ORDER_STORE[self.order_id]["status"] = "paid"
        status = api_pay.get_order(self.order_id)
        self.assertEqual(
            f"/report.html?case_id={self.case_id}&order_id={self.order_id}",
            status["next_url"],
        )

    def test_beta_code_guessing_is_rate_limited_per_order(self) -> None:
        with patch.dict(os.environ, {
            "ZHXB_BETA_CODE_ENABLED": "true",
            "ZHXB_ADMIN_TOKEN": "TEST-ADMIN-TOKEN",
        }, clear=False):
            generated = api_pay.generate_beta_code(
                api_pay.BetaCodeCreateIn(plan="basic", expires_minutes=30),
                x_admin_token="TEST-ADMIN-TOKEN",
            )
            for attempt in range(5):
                with self.assertRaises(HTTPException) as rejected:
                    api_pay.redeem_beta_code(api_pay.BetaCodeRedeemIn(
                        order_id=self.order_id,
                        code=f"WRONG-CODE-{attempt}",
                    ))
                self.assertEqual(409, rejected.exception.status_code)
            with self.assertRaises(HTTPException) as limited:
                api_pay.redeem_beta_code(api_pay.BetaCodeRedeemIn(
                    order_id=self.order_id,
                    code=generated["code"],
                ))
            self.assertEqual(429, limited.exception.status_code)

    def test_activation_codes_are_on_by_default_and_support_operations_metadata(self) -> None:
        with patch.dict(os.environ, {"ZHXB_ADMIN_TOKEN": "TEST-ADMIN-TOKEN"}, clear=False):
            os.environ.pop("ZHXB_BETA_CODE_ENABLED", None)
            generated = api_pay.generate_beta_code(
                api_pay.BetaCodeCreateIn(
                    plan="pro",
                    expires_minutes=365 * 24 * 60,
                    purpose="campaign",
                    batch_note="宣讲会第一批",
                ),
                x_admin_token="TEST-ADMIN-TOKEN",
            )
        self.assertEqual("campaign", generated["purpose"])
        self.assertEqual("宣讲会第一批", generated["batch_note"])
        record = next(iter(api_pay.BETA_CODE_STORE.values()))
        self.assertEqual("campaign", record["purpose"])
        self.assertNotIn(generated["code"], str(record))

    def test_activation_code_redemption_starts_report_job(self) -> None:
        with patch.dict(os.environ, {"ZHXB_ADMIN_TOKEN": "TEST-ADMIN-TOKEN"}, clear=False):
            os.environ.pop("ZHXB_BETA_CODE_ENABLED", None)
            generated = api_pay.generate_beta_code(
                api_pay.BetaCodeCreateIn(plan="basic", expires_minutes=30),
                x_admin_token="TEST-ADMIN-TOKEN",
            )
            with patch.object(api_pay, "ensure_report_job") as ensure_job:
                api_pay.redeem_beta_code(api_pay.BetaCodeRedeemIn(
                    order_id=self.order_id, code=generated["code"],
                ))
        ensure_job.assert_called_once_with(self.case_id, self.order_id, "basic")

    def test_appointment_requires_date_and_time_slot_with_legacy_compatibility(self) -> None:
        with self.assertRaises(ValidationError):
            api_pay.ConsultIn(
                case_id=self.case_id,
                name="张三",
                phone="13800138000",
                location="东莞市",
            )
        modern = api_pay.ConsultIn(
            case_id=self.case_id,
            name="张三",
            phone="13800138000",
            location="东莞市",
            appointment_date="2026-08-01",
            appointment_slot="14:00-18:00",
        )
        self.assertEqual("2026-08-01", modern.appointment_date)
        self.assertEqual("14:00-18:00", modern.appointment_slot)


if __name__ == "__main__":
    unittest.main(verbosity=2)
