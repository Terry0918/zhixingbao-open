from __future__ import annotations

import sys
import json
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.responses import JSONResponse


APP_DIR = Path(__file__).resolve().parents[1]
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import api_report  # noqa: E402
import report_jobs  # noqa: E402
import billing_orchestrator  # noqa: E402
from query_models import QueryJobResult  # noqa: E402
from store import CASE_STORE, ORDER_STORE, REPORT_JOB_STORE  # noqa: E402


class PaidReportJobTests(unittest.TestCase):
    def setUp(self) -> None:
        self.case_id = "TEST_PAID_JOB_CASE"
        self.order_id = "PAY_pro_REPORT_JOB"
        self.name = "东莞市轨道交通有限公司"
        self.uscc = "91440300MA5EXAMPA4"
        CASE_STORE[self.case_id] = {
            "case_id": self.case_id,
            "client_name": "张三",
            "client_phone": "13800138000",
            "company_name": self.name,
            "subject_name": self.name,
            "credit_code": self.uscc,
            "subject_verified": True,
            "verified_company_snapshot": {
                "verified": True,
                "case_id": self.case_id,
                "requested_company_name": self.name,
                "requested_uscc": self.uscc,
                "company": {"current_name": self.name, "credit_code": self.uscc},
                "subject_key": "company:91440300MA5EXAMPA4:test",
                "response_sha256": "a" * 64,
                "queried_at": "2026-07-30T10:00:00",
                "raw_status": 200,
                "data_source": "live",
                "provider": "jinghai",
            },
        }
        ORDER_STORE[self.order_id] = {
            "order_id": self.order_id,
            "case_id": self.case_id,
            "plan": "pro",
            "status": "paid",
        }
        REPORT_JOB_STORE.clear()

    def tearDown(self) -> None:
        CASE_STORE.pop(self.case_id, None)
        ORDER_STORE.pop(self.order_id, None)
        REPORT_JOB_STORE.clear()

    def test_manifests_use_verified_jinghai_contracts_and_never_buy_detail(self) -> None:
        self.assertEqual(
            [
                "company_detail", "jh_10029_case_list", "jh_10031_termination_overview",
                "jh_10034_execution_list", "jh_10035_dishonest_list",
                "jh_10036_high_spending_list", "jh_10037_chattel_mortgage_list",
            ],
            report_jobs.manifest_for_plan("basic"),
        )
        self.assertEqual(
            [
                "company_detail", "jh_10029_case_list", "jh_10031_termination_overview",
                "jh_10034_execution_list", "jh_10035_dishonest_list",
                "jh_10036_high_spending_list", "jh_10037_chattel_mortgage_list",
                "jh_10004_shareholder_list", "jh_10006_key_person_list",
                "jh_10028_court_trial_list", "jh_court_notice_list",
            ],
            report_jobs.manifest_for_plan("pro"),
        )
        self.assertNotIn("record_detail", " ".join(report_jobs.manifest_for_plan("pro")))
        self.assertGreaterEqual(
            billing_orchestrator.TIER_BUDGETS["basic"],
            5 * len(report_jobs.manifest_for_plan("basic")),
        )
        self.assertGreaterEqual(
            billing_orchestrator.TIER_BUDGETS["pro"],
            5 * len(report_jobs.manifest_for_plan("pro")),
        )

    def test_provider_shareholder_aliases_are_normalized_for_full_report(self) -> None:
        with patch.object(report_jobs, "persist_report_job"):
            job = report_jobs.ensure_report_job(self.case_id, self.order_id, "pro")
        job["datasets"]["jh_10004_shareholder_list"] = {
            "status": "success",
            "records": [{
                "name": "示例申请人乙",
                "shareholdingRatio": "23.38%",
                "planPayedNumber": "37.41万",
                "payedNumber": "37.408",
            }],
        }
        snapshot = report_jobs._merge_report_snapshot(CASE_STORE[self.case_id], job)

        self.assertEqual([{
            "name": "示例申请人乙",
            "shareholdingRatio": "23.38%",
            "planPayedNumber": "37.41万",
            "payedNumber": "37.408",
            "holding": "23.38%",
            "subscribed": "37.41万",
            "paid_in": "37.408",
        }], snapshot["shareholders"])

    def test_public_job_status_returns_bounded_eta(self) -> None:
        job = {
            "job_id": "ETA_JOB", "case_id": self.case_id, "order_id": self.order_id,
            "plan": "pro", "status": "running", "current_dataset": "jh_10034_execution_list",
            "completed_count": 4, "total_count": 10, "created_at": 1000, "updated_at": 1040,
            "datasets": {},
        }
        with patch.object(report_jobs.time, "time", return_value=1040):
            status = report_jobs.public_job_status(job)
        self.assertEqual(60, status["estimated_seconds_remaining"])
        self.assertEqual(1100, status["estimated_ready_at"])

    def test_full_report_manifest_covers_every_rendered_risk_card(self) -> None:
        snapshot = {
            "court_notices": [], "service_notices": [], "stock_freezes": [], "stock_pledges": [],
            "paid_dataset_trace": {
                "jh_10034_execution_list": {"status": "empty"},
                "jh_10029_case_list": {"status": "empty"},
                "jh_10028_court_trial_list": {"status": "empty"},
                "jh_court_notice_list": {"status": "empty"},
            },
        }
        sections = {item["name"]: item for item in api_report._v9_risk_sections(snapshot)}

        self.assertIn("jh_court_notice_list", report_jobs.manifest_for_plan("pro"))
        self.assertEqual("已查询，暂无记录", sections["法院公告"]["retrieval_status"])
        for unsupported in ("送达公告", "股权冻结", "股权出质"):
            self.assertEqual("未纳入本报告查询范围", sections[unsupported]["retrieval_status"])

    def test_create_is_idempotent_and_paid_report_returns_real_progress(self) -> None:
        with patch.object(report_jobs, "persist_report_job"):
            first = report_jobs.ensure_report_job(self.case_id, self.order_id, "pro")
            second = report_jobs.ensure_report_job(self.case_id, self.order_id, "pro")
        self.assertEqual(first["job_id"], second["job_id"])
        self.assertEqual(1, len(REPORT_JOB_STORE))

        with patch.object(api_report, "enqueue_report_job"):
            response = api_report.get_report(self.case_id, order_id=self.order_id)
        self.assertIsInstance(response, JSONResponse)
        self.assertEqual(202, response.status_code)
        self.assertIn(b'"status":"queued"', response.body)

    def test_job_records_partial_failure_without_inventing_empty_results(self) -> None:
        ORDER_STORE[self.order_id]["plan"] = "basic"
        with patch.object(report_jobs, "persist_report_job"):
            job = report_jobs.ensure_report_job(self.case_id, self.order_id, "basic")

            def execute(**kwargs):
                dataset_id = kwargs["dataset_id"]
                if dataset_id == "jh_10035_dishonest_list":
                    return QueryJobResult(
                        job_id=job["job_id"], ok=False,
                        error="provider unavailable", error_code="PROVIDER_ERROR",
                    )
                return QueryJobResult(
                    job_id=job["job_id"], ok=True,
                    data={
                        "dataset_id": dataset_id,
                        "records": [],
                        "subject_key": "company:91440300MA5EXAMPA4:test",
                        "response_sha256": "b" * 64,
                        "queried_at": "2026-07-30T10:01:00",
                        "raw_status": 200,
                        "data_source": "live",
                        "_cache_hit": False,
                    },
                    source="live",
                )

            with patch.object(report_jobs.ProviderGateway, "execute", side_effect=execute):
                finished = report_jobs.run_report_job(job["job_id"])

        self.assertEqual("partial", finished["status"])
        failed = finished["datasets"]["jh_10035_dishonest_list"]
        self.assertEqual("failed", failed["status"])
        self.assertEqual("PROVIDER_ERROR", failed["error_code"])
        empty = finished["datasets"]["jh_10034_execution_list"]
        self.assertEqual("empty", empty["status"])

    def test_subject_mismatch_stops_job_and_never_marks_report_ready(self) -> None:
        ORDER_STORE[self.order_id]["plan"] = "basic"
        with patch.object(report_jobs, "persist_report_job"):
            job = report_jobs.ensure_report_job(self.case_id, self.order_id, "basic")
            mismatch = QueryJobResult(
                job_id=job["job_id"], ok=False,
                error="returned another company", error_code="SUBJECT_MISMATCH",
            )
            with patch.object(report_jobs.ProviderGateway, "execute", return_value=mismatch):
                finished = report_jobs.run_report_job(job["job_id"])
        self.assertEqual("failed", finished["status"])
        self.assertEqual("SUBJECT_MISMATCH", finished["error_code"])
        self.assertNotIn("report_snapshot", finished)

    def test_restart_recovers_running_job_without_resetting_completed_dataset(self) -> None:
        ORDER_STORE[self.order_id]["plan"] = "basic"
        with patch.object(report_jobs, "persist_report_job"):
            job = report_jobs.ensure_report_job(self.case_id, self.order_id, "basic")
            job["status"] = "running"
            job["datasets"]["company_detail"] = {
                "status": "success", "response_sha256": "c" * 64,
            }
            recovered = report_jobs.recover_report_jobs()
        self.assertEqual(1, recovered)
        self.assertEqual("queued", job["status"])
        self.assertEqual("success", job["datasets"]["company_detail"]["status"])

    def test_startup_reconciles_paid_order_that_missed_job_creation(self) -> None:
        with patch.object(report_jobs, "persist_report_job"), \
             patch.object(report_jobs, "enqueue_report_job") as enqueue:
            created = report_jobs.reconcile_paid_report_jobs()
        self.assertEqual(1, created)
        job = next(iter(REPORT_JOB_STORE.values()))
        self.assertEqual(self.order_id, job["order_id"])
        enqueue.assert_called_once_with(job["job_id"])

    def test_lookup_requires_exact_name_and_phone_and_returns_masked_result(self) -> None:
        with patch.object(report_jobs, "persist_report_job"):
            job = report_jobs.ensure_report_job(self.case_id, self.order_id, "pro")
        with patch.object(api_report, "issue_report_access_token", return_value="signed-token"):
            found = api_report.lookup_reports(api_report.ReportLookupIn(
                name="张三", phone="13800138000",
            ))
            missing = api_report.lookup_reports(api_report.ReportLookupIn(
                name="李四", phone="13800138000",
            ))
        self.assertEqual(1, len(found["items"]))
        self.assertEqual("138****8000", found["items"][0]["phone"])
        self.assertNotIn(self.uscc, str(found))
        self.assertEqual([], missing["items"])
        self.assertEqual(found["message"], missing["message"])

    def test_paid_dataset_snapshot_is_visible_in_report_without_demo_facts(self) -> None:
        with patch.object(report_jobs, "persist_report_job"), patch.object(api_report, "persist_report"):
            job = report_jobs.ensure_report_job(self.case_id, self.order_id, "pro")
            fixtures = {
                "company_detail": {"payload": {"companyName": self.name, "creditNumber": self.uscc}},
                "jh_10029_case_list": {"records": [{"case_no": "（2026）粤01民初1号", "court": "测试法院"}]},
                "jh_10031_termination_overview": {"payload": {"count": 1, "amount": "1000"}},
                "jh_10034_execution_list": {"records": [{"case_no": "（2026）粤01执1号", "amount": "1000"}]},
                "jh_10035_dishonest_list": {"records": [{"case_no": "（2026）粤01执1号", "status": "已发布"}]},
                "jh_10036_high_spending_list": {"records": [{"case_no": "（2026）粤01执1号", "status": "限制中"}]},
                "jh_10037_chattel_mortgage_list": {"records": [{"register_no": "MORT-1", "amount": "5000"}]},
                "jh_10004_shareholder_list": {"records": [{"name": "测试股东"}]},
                "jh_10006_key_person_list": {"records": [{"name": "测试人员", "position": "经理"}]},
                "jh_10028_court_trial_list": {"records": [{"case_no": "（2026）粤01民初1号", "session_date": "2026-08-01"}]},
                "jh_court_notice_list": {"records": [{"court": "测试法院", "type": "裁判文书"}]},
            }
            for dataset_id, values in fixtures.items():
                job["datasets"][dataset_id] = {
                    "status": "success", "subject_key": "company:91440300MA5EXAMPA4:test",
                    "response_sha256": "d" * 64, **values,
                }
            snapshot = report_jobs._merge_report_snapshot(CASE_STORE[self.case_id], job)
            CASE_STORE[self.case_id]["verified_company_snapshot"] = snapshot
            report = api_report.build_report(self.case_id, "pro")

        names = {section["name"] for section in report["risk_sections"]}
        self.assertTrue({"立案", "终本概况", "被执行", "失信", "限高", "动产抵押", "开庭公告"}.issubset(names))
        self.assertEqual("MORT-1", report["asset_clues"][0]["register_no"])
        self.assertEqual("MORT-1", report["asset_clue_groups"][0]["clues"][0]["name"])
        self.assertEqual("测试人员", report["key_persons"][0]["name"])
        self.assertIn("clues", report["sections_manifest"])
        self.assertNotIn("仅取得工商详情", report["case_analysis"][0]["body"])
        self.assertIn("立案", report["case_analysis"][0]["body"])
        self.assertIn("被执行", report["case_analysis"][0]["body"])
        job["status"] = "ready"
        html_download = api_report.download(self.case_id, order_id=self.order_id)
        self.assertEqual(200, html_download.status_code)
        self.assertIn("attachment", html_download.headers["content-disposition"])
        serialized = json.dumps(report, ensure_ascii=False)
        for forbidden in ("幸运印花", "示例盈科集团", "21 家投资", "东莞梵帝芯"):
            self.assertNotIn(forbidden, serialized)


if __name__ == "__main__":
    unittest.main(verbosity=2)
