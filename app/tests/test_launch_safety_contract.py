from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


APP_DIR = Path(__file__).resolve().parents[1]
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import api_clue  # noqa: E402
import api_free  # noqa: E402
import rate_limit  # noqa: E402
import site_config  # noqa: E402
from query_models import QueryJobResult  # noqa: E402
from starlette.requests import Request  # noqa: E402


class LaunchSafetyContractTests(unittest.TestCase):
    def test_real_ip_prefers_cloudflare_header_over_spoofed_forwarded_for(self) -> None:
        request = SimpleNamespace(
            headers={
                "cf-connecting-ip": "203.0.113.8",
                "x-forwarded-for": "198.51.100.99, 203.0.113.8",
            },
            client=SimpleNamespace(host="127.0.0.1"),
        )

        self.assertEqual("203.0.113.8", rate_limit.get_real_ip(request))

    def test_placeholder_credentials_are_not_reported_configured(self) -> None:
        with patch.dict(os.environ, {
            "JINGXIAN_APP_ID": "YOUR_JINGXIAN_APP_ID",
            "JINGXIAN_API_SECRET": "PLACEHOLDER",
        }, clear=False), patch.object(site_config, "_parse_env_file", return_value={}):
            status = site_config.get_key_status()

        self.assertFalse(status["JINGXIAN_APP_ID"]["configured"])
        self.assertEqual("placeholder", status["JINGXIAN_APP_ID"]["state"])
        self.assertFalse(status["JINGXIAN_API_SECRET"]["configured"])

    def test_identify_never_claims_unverified_subject_is_matched(self) -> None:
        body = api_clue.IdentifyIn(
            subject_type="company",
            company_name="示例示例盈科集团控股集团有限公司",
            credit_code="91440300MA5EXAMPL1",
            client_name="测试客户",
            client_phone="13800138000",
        )
        with patch.object(api_clue, "persist_case"):
            result = api_clue.identify(body)

        self.assertFalse(result["matched"])
        self.assertFalse(result["subject_verified"])

    def test_plan_page_has_no_demo_case_or_default_subject(self) -> None:
        text = (APP_DIR / "static" / "plans.html").read_text(encoding="utf-8")

        self.assertNotIn("DEMO_", text)
        self.assertNotIn("|| '示例律师事务所'", text)
        self.assertIn("realCaseId", text)

    def test_free_company_confirmation_only_calls_controlled_identity_dataset(self) -> None:
        request = Request({
            "type": "http",
            "method": "POST",
            "path": "/api/free/company-confirm",
            "headers": [],
            "client": ("127.0.0.1", 12345),
        })
        body = api_free.CompanyConfirmIn(
            client_name="测试客户",
            client_phone="13800138000",
            case_location="广东省广州市",
            query_consent=True,
            company_name="广州测试样本企业有限公司",
            uscc="91440300MA5EXAMPA5",
        )
        provider_result = QueryJobResult(
            job_id="free-safety-contract",
            ok=True,
            data={
                "found": True,
                "data": {
                    "name": "广州测试样本企业有限公司",
                    "creditNumber": "91440300MA5EXAMPA5",
                    "juridicalPerson": "测试法人",
                },
                "subject_key": "company:91440300MA5EXAMPA5:trace",
                "response_sha256": "a" * 64,
                "queried_at": "2026-07-29T12:00:00+08:00",
                "raw_status": 200,
                "data_source": "live",
            },
            source="live",
        )
        with patch.object(api_free, "snap_status", return_value={"status": api_free.SnapshotStatus.MISSING}), \
             patch.object(api_free, "check_daily_counter", return_value=(True, 9)), \
             patch.object(api_free.ProviderGateway, "execute", return_value=provider_result) as gateway:
            result = api_free.company_confirm(request, body)

        self.assertEqual("live_matched", result["route"])
        self.assertEqual(
            {"name", "uscc", "legalRepresentative"},
            set(result["candidates"][0]),
        )
        self.assertEqual("company_search_list", gateway.call_args.kwargs["dataset_id"])
        self.assertEqual("free", gateway.call_args.kwargs["tier"])
        self.assertEqual("free_subject_confirm", gateway.call_args.kwargs["purpose"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
