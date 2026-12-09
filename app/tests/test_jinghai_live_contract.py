from __future__ import annotations

import json
import hashlib
import os
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch


APP_DIR = Path(__file__).resolve().parents[1]
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from providers import jinghai  # noqa: E402
from providers import jinghai_datasets  # noqa: E402


class JinghaiLiveContractTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = patch.dict(os.environ, {
            "JINGXIAN_ALLOW_LIVE_TEST": "1",
            "JINGXIAN_APP_ID": "test-app-id",
            "JINGXIAN_API_SECRET": "test-secret",
        })
        self.env.start()
        jinghai.reset_live_call_counter()

    def tearDown(self) -> None:
        self.env.stop()

    @staticmethod
    def response(payload: dict) -> Mock:
        response = Mock()
        response.status_code = 200
        response.text = json.dumps(payload, ensure_ascii=False)
        response.content = response.text.encode("utf-8")
        response.raise_for_status.return_value = None
        return response

    def call(self, *, name: str = "深圳市腾讯计算机系统有限公司", uscc: str = "91440300MA5EXAMPL8") -> dict:
        return jinghai.get_company_detail(
            name,
            job_id="job-live-contract",
            order_id="ORDER_TEST",
            actor="test-suite",
            purpose="contract-test",
            uscc=uscc,
        )

    def test_live_call_cap_is_scoped_per_order_or_authorization(self) -> None:
        with patch.object(jinghai, "MAX_LIVE_CALLS_PER_TEST_RUN", 2):
            jinghai._reserve_budget("ORDER_A")
            jinghai._reserve_budget("ORDER_A")
            with self.assertRaises(jinghai.ProviderError) as blocked:
                jinghai._reserve_budget("ORDER_A")

            jinghai._reserve_budget("ORDER_B")

        self.assertEqual("LIVE_TEST_BUDGET_EXCEEDED", blocked.exception.code)
        self.assertEqual(3, jinghai.get_live_call_count())

    def test_paid_dataset_uses_default_query_type_for_provider_company_id(self) -> None:
        provider_response = self.response({"status": 200, "data": {"records": []}})
        with patch.object(jinghai_datasets, "_load_cache", return_value={}), \
             patch.object(jinghai_datasets, "_save_cache"), \
             patch("requests.post", return_value=provider_response) as provider_post:
            result = jinghai_datasets.query_company_dataset(
                "jh_10034_execution_list",
                subject_key="company:91440300MA5EXAMPA0:trace",
                company_name="东莞银行股份有限公司",
                uscc="91440300MA5EXAMPA0",
                provider_company_id="5bb6c9eaa9ae9a74da89dccf",
                actor="case:TEST",
                job_id="JOB_TEST",
                order_id="ORDER_TEST",
                purpose="paid_report",
            )

        self.assertTrue(result["found"])
        self.assertTrue(provider_post.call_args.args[0].endswith("/5bb6c9eaa9ae9a74da89dccf"))
        self.assertNotIn("queryType", provider_post.call_args.kwargs["json"])

    def test_paid_dataset_uses_uscc_query_type_when_provider_company_id_is_missing(self) -> None:
        provider_response = self.response({"status": 200, "data": {"records": []}})
        with patch.object(jinghai_datasets, "_load_cache", return_value={}), \
             patch.object(jinghai_datasets, "_save_cache"), \
             patch("requests.post", return_value=provider_response) as provider_post:
            result = jinghai_datasets.query_company_dataset(
                "jh_10034_execution_list",
                subject_key="company:91440300MA5EXAMPA0:trace",
                company_name="东莞银行股份有限公司",
                uscc="91440300MA5EXAMPA0",
                provider_company_id="",
                actor="case:TEST",
                job_id="JOB_TEST",
                order_id="ORDER_TEST",
                purpose="paid_report",
            )

        self.assertTrue(result["found"])
        self.assertTrue(provider_post.call_args.args[0].endswith("/91440300MA5EXAMPA0"))
        self.assertEqual(2, provider_post.call_args.kwargs["json"]["queryType"])

    def test_http_200_business_success_without_company_identity_is_failure(self) -> None:
        with patch.object(jinghai, "_load_cache", return_value={}), \
             patch.object(jinghai, "_save_cache") as save_cache, \
             patch("requests.get", return_value=self.response({"status": 200, "data": {}})):
            result = self.call()

        self.assertFalse(result["found"])
        self.assertEqual("provider_error", result["data_source"])
        save_cache.assert_not_called()

    def test_live_company_identity_is_hashed_and_cached_by_name_and_uscc(self) -> None:
        payload = {
            "status": 200,
            "message": "Success",
            "data": {
                "name": "深圳市腾讯计算机系统有限公司",
                "creditNumber": "91440300MA5EXAMPL8",
                "businessStatus": "存续",
            },
        }
        cache: dict = {}
        with patch.object(jinghai, "_load_cache", return_value=cache), \
             patch.object(jinghai, "_save_cache") as save_cache, \
             patch("requests.get", return_value=self.response(payload)):
            result = self.call()

        self.assertTrue(result["found"])
        self.assertEqual("live", result["data_source"])
        expected_hash = hashlib.sha256(json.dumps(payload, ensure_ascii=False).encode("utf-8")).hexdigest()
        self.assertEqual(expected_hash, result["response_sha256"])
        saved = save_cache.call_args.args[1]
        self.assertEqual(2, len(saved))
        self.assertTrue(all("腾讯" not in cache_key for cache_key in saved))
        self.assertIn("91440300MA5EXAMPL8", result["subject_key"])

    def test_name_only_lookup_reuses_verified_identity_cache_without_second_provider_call(self) -> None:
        payload = {
            "status": 200,
            "message": "Success",
            "data": {
                "name": "东莞银行股份有限公司",
                "creditNumber": "91440300MA5EXAMPA0",
                "juridicalPerson": "示例银行客户",
            },
        }
        cache: dict = {}
        response = self.response(payload)
        with patch.object(jinghai, "_load_cache", return_value=cache), \
             patch.object(jinghai, "_save_cache"), \
             patch("requests.get", return_value=response) as provider_get:
            first = self.call(name="东莞银行股份有限公司", uscc="")
            second = self.call(name="东莞银行股份有限公司", uscc="")

        self.assertTrue(first["found"])
        self.assertEqual("live", first["data_source"])
        self.assertTrue(second["found"])
        self.assertEqual("cache", second["data_source"])
        self.assertTrue(second["_cache_hit"])
        self.assertEqual(0, second["_tokens_cost_estimate"])
        self.assertEqual(1, provider_get.call_count)
        self.assertEqual(2, len(cache))
        self.assertTrue(all("东莞银行" not in key for key in cache))

    def test_name_only_lookup_backfills_alias_for_valid_primary_v2_cache(self) -> None:
        company_name = "东莞银行股份有限公司"
        uscc = "91440300MA5EXAMPA0"
        entry = {
            "found": True,
            "data": {
                "name": company_name,
                "creditNumber": uscc,
                "juridicalPerson": "示例银行客户",
            },
            "subject_key": jinghai._build_subject_key(company_name, uscc),
            "response_sha256": "a" * 64,
            "queried_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "data_source": "live",
        }
        cache = {jinghai._cache_key(entry["subject_key"]): entry}
        with patch.object(jinghai, "_load_cache", return_value=cache), \
             patch.object(jinghai, "_save_cache") as save_cache, \
             patch("requests.get", return_value=self.response({"status": 500})) as provider_get:
            result = self.call(name=company_name, uscc="")

        self.assertTrue(result["found"])
        self.assertEqual("cache", result["data_source"])
        self.assertEqual(0, provider_get.call_count)
        self.assertEqual(2, len(cache))
        save_cache.assert_called_once()

    def test_mismatched_company_is_not_cached_as_requested_subject(self) -> None:
        payload = {
            "status": 200,
            "data": {
                "name": "示例印花材料有限公司",
                "creditNumber": "91440300MA5EXAMPL2",
            },
        }
        with patch.object(jinghai, "_load_cache", return_value={}), \
             patch.object(jinghai, "_save_cache") as save_cache, \
             patch("requests.get", return_value=self.response(payload)):
            result = self.call()

        self.assertFalse(result["found"])
        self.assertEqual("subject_mismatch", result["_reason"])
        save_cache.assert_not_called()

    def test_live_company_without_returned_uscc_is_failure(self) -> None:
        payload = {
            "status": 200,
            "message": "Success",
            "data": {"name": "深圳市腾讯计算机系统有限公司"},
        }
        with patch.object(jinghai, "_load_cache", return_value={}), \
             patch.object(jinghai, "_save_cache") as save_cache, \
             patch("requests.get", return_value=self.response(payload)):
            result = self.call()

        self.assertFalse(result["found"])
        self.assertEqual("provider_error", result["data_source"])
        self.assertEqual("missing_company_identity", result["_reason"])
        save_cache.assert_not_called()

    def test_mismatched_uscc_is_not_cached(self) -> None:
        payload = {
            "status": 200,
            "message": "Success",
            "data": {
                "name": "深圳市腾讯计算机系统有限公司",
                "creditNumber": "91440300MA5EXAMPA9",
            },
        }
        with patch.object(jinghai, "_load_cache", return_value={}), \
             patch.object(jinghai, "_save_cache") as save_cache, \
             patch("requests.get", return_value=self.response(payload)):
            result = self.call()

        self.assertFalse(result["found"])
        self.assertEqual("subject_mismatch", result["_reason"])
        save_cache.assert_not_called()

    def test_normalized_parentheses_match_without_fuzzy_matching(self) -> None:
        payload = {
            "status": 200,
            "message": "Success",
            "data": {
                "name": "示例律师事务所",
                "creditNumber": "91440300MA5EXAMPL3",
            },
        }
        with patch.object(jinghai, "_load_cache", return_value={}), \
             patch.object(jinghai, "_save_cache"), \
             patch("requests.get", return_value=self.response(payload)):
            result = self.call(
                name="示例律师事务所",
                uscc="91440300MA5EXAMPL3",
            )

        self.assertTrue(result["found"])
        self.assertEqual("示例律师事务所", result["data"]["name"])

    def test_company_search_list_selects_exact_name_instead_of_first_similar_company(self) -> None:
        payload = {
            "status": 200,
            "message": "Success",
            "success": True,
            "data": {
                "pageIndex": 1,
                "pageSize": 5,
                "records": [
                    {
                        "companyName": "东莞轨道公交集团有限公司",
                        "creditNumber": "91441900MA5EXAMPB1",
                        "juridicalPerson": "相似企业法人",
                    },
                    {"companyName": "东莞市轨道交通有限公司运营分公司", "creditNumber": "A1", "juridicalPerson": "甲"},
                    {"companyName": "东莞市轨道交通有限公司工会委员会", "creditNumber": "A2", "juridicalPerson": "乙"},
                    {"companyName": "东莞市轨道交通建设有限公司", "creditNumber": "A3", "juridicalPerson": "丙"},
                    {"companyName": "东莞市轨道交通产业有限公司", "creditNumber": "A4", "juridicalPerson": "丁"},
                    {
                        "companyName": "<strong>东</strong><strong>莞</strong><strong>市</strong><strong>轨</strong><strong>道</strong><strong>交</strong><strong>通</strong>有限公司",
                        "creditNumber": "91440300MA5EXAMPA4",
                        "juridicalPerson": "梁添武",
                    },
                ],
            },
        }
        with patch.object(jinghai, "_load_cache", return_value={}), \
             patch.object(jinghai, "_save_cache") as save_cache, \
             patch("requests.post", return_value=self.response(payload)) as provider_post:
            result = jinghai.search_company_exact(
                "东莞市轨道交通有限公司",
                job_id="job-search-contract",
                order_id="FREE_AUTH_TEST",
                actor="test-suite",
                purpose="free_subject_confirm",
            )

        self.assertTrue(result["found"])
        self.assertEqual("东莞市轨道交通有限公司", result["data"]["name"])
        self.assertEqual("91440300MA5EXAMPA4", result["data"]["creditNumber"])
        self.assertEqual("梁添武", result["data"]["juridicalPerson"])
        self.assertIn("/DataService/api/v3/company/list/filter", provider_post.call_args.args[0])
        self.assertEqual(50, provider_post.call_args.kwargs["json"]["pageSize"])
        save_cache.assert_called_once()

    def test_company_search_accepts_canonical_name_when_uscc_matches_exactly(self) -> None:
        payload = {
            "status": 200,
            "message": "Success",
            "success": True,
            "data": {
                "records": [{
                    "companyName": "东莞市达明发展有限公司",
                    "creditNumber": "91440300MA5EXAMPL9",
                    "juridicalPerson": "测试法人",
                }],
            },
        }
        with patch.object(jinghai, "_load_cache", return_value={}), \
             patch.object(jinghai, "_save_cache"), \
             patch("requests.post", return_value=self.response(payload)) as provider_post:
            result = jinghai.search_company_exact(
                "东莞达明发展有限公司",
                job_id="job-uscc-canonical-name",
                order_id="FREE_AUTH_TEST",
                actor="test-suite",
                purpose="free_subject_confirm",
                uscc="91440300MA5EXAMPL9",
            )

        self.assertTrue(result["found"])
        self.assertEqual("东莞市达明发展有限公司", result["data"]["name"])
        self.assertEqual("91440300MA5EXAMPL9", result["data"]["creditNumber"])
        self.assertEqual("91440300MA5EXAMPL9", provider_post.call_args.kwargs["json"]["keywords"])

    def test_company_search_rejects_similar_name_when_uscc_differs(self) -> None:
        payload = {
            "status": 200,
            "success": True,
            "data": {
                "records": [{
                    "companyName": "东莞市达明发展有限公司",
                    "creditNumber": "91440300MA5EXAMPA3",
                    "juridicalPerson": "其他法人",
                }],
            },
        }
        with patch.object(jinghai, "_load_cache", return_value={}), \
             patch.object(jinghai, "_save_cache") as save_cache, \
             patch("requests.post", return_value=self.response(payload)):
            result = jinghai.search_company_exact(
                "东莞达明发展有限公司",
                job_id="job-uscc-mismatch",
                order_id="FREE_AUTH_TEST",
                actor="test-suite",
                purpose="free_subject_confirm",
                uscc="91440300MA5EXAMPL9",
            )

        self.assertFalse(result["found"])
        self.assertEqual("subject_mismatch", result["_reason"])
        save_cache.assert_not_called()

    def test_company_search_cache_accepts_canonical_name_when_uscc_matches_exactly(self) -> None:
        cached = {
            "found": True,
            "data": {
                "name": "东莞市达明发展有限公司",
                "companyName": "东莞市达明发展有限公司",
                "creditNumber": "91440300MA5EXAMPL9",
                "juridicalPerson": "测试法人",
            },
            "subject_key": jinghai._build_subject_key(
                "东莞市达明发展有限公司", "91440300MA5EXAMPL9"
            ),
            "response_sha256": "a" * 64,
            "queried_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "data_source": "live",
        }
        cache = {jinghai._uscc_cache_key("91440300MA5EXAMPL9"): cached}
        with patch.object(jinghai, "_load_cache", return_value=cache), \
             patch("requests.post") as provider_post:
            result = jinghai.search_company_exact(
                "东莞达明发展有限公司",
                job_id="job-uscc-cache",
                order_id="FREE_AUTH_TEST",
                actor="test-suite",
                purpose="free_subject_confirm",
                uscc="91440300MA5EXAMPL9",
            )

        self.assertTrue(result["found"])
        self.assertEqual("cache", result["data_source"])
        self.assertEqual("东莞市达明发展有限公司", result["data"]["name"])
        provider_post.assert_not_called()

    def test_company_search_decodes_utf8_bytes_when_response_text_is_mojibake(self) -> None:
        payload = {
            "status": 200,
            "data": {
                "records": [{
                    "companyName": "<strong>东</strong><strong>莞</strong>市轨道交通有限公司",
                    "creditNumber": "91440300MA5EXAMPA4",
                    "juridicalPerson": "梁添武",
                }],
            },
        }
        response = self.response(payload)
        response.text = response.content.decode("ascii", errors="replace")

        with patch.object(jinghai, "_load_cache", return_value={}), \
             patch.object(jinghai, "_save_cache"), \
             patch("requests.post", return_value=response):
            result = jinghai.search_company_exact(
                "东莞市轨道交通有限公司",
                job_id="job-utf8-contract",
                order_id="FREE_AUTH_TEST",
                actor="test-suite",
                purpose="free_subject_confirm",
            )

        self.assertTrue(result["found"])
        self.assertEqual("东莞市轨道交通有限公司", result["data"]["name"])
        self.assertEqual("梁添武", result["data"]["juridicalPerson"])

    def test_latest_annual_report_fetches_only_latest_detail(self) -> None:
        annuals = self.response({"status": 200, "data": {"records": [
            {"id": "ANNUAL_2024", "reportName": "2024年度报告", "reportDate": 1},
            {"id": "ANNUAL_2025", "reportName": "2025年度报告", "reportDate": 2},
        ]}})
        detail = self.response({"status": 200, "data": {
            "employeeCount": "26人", "socialSecurity": {"yanglaobxNum": "21人"},
        }})
        with patch.object(jinghai_datasets, "_load_cache", return_value={}), \
             patch.object(jinghai_datasets, "_save_cache"), \
             patch("requests.get", side_effect=[annuals, detail]) as provider_get:
            result = jinghai_datasets.query_company_dataset(
                "jh_latest_annual_report",
                subject_key="company:91440300MA5EXAMPL9:test",
                company_name="东莞市达明发展有限公司",
                uscc="91440300MA5EXAMPL9",
                provider_company_id="5bb6da74a9ae9a780ea2572b",
                actor="test-suite", job_id="ANNUAL_JOB", order_id="ORDER_TEST",
                purpose="paid_identity_confirm",
            )

        self.assertTrue(result["found"])
        self.assertEqual("2025年度报告", result["data"]["report"]["reportName"])
        self.assertEqual("21人", result["data"]["detail"]["socialSecurity"]["yanglaobxNum"])
        self.assertEqual(2, provider_get.call_count)
        self.assertTrue(provider_get.call_args_list[1].args[0].endswith("/annualReportDetail/ANNUAL_2025"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
