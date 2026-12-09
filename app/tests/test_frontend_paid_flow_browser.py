from __future__ import annotations

import json
import threading
import unittest
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

from playwright.sync_api import Route, sync_playwright


STATIC = Path(__file__).resolve().parents[1] / "static"
EDGE = Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe")


class _StaticHandler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(STATIC), **kwargs)

    def log_message(self, _format: str, *args) -> None:
        return

    def translate_path(self, path: str) -> str:
        parsed = urlparse(path).path
        if parsed.startswith("/static/"):
            parsed = parsed[len("/static") :]
        return str(STATIC / parsed.lstrip("/"))


def _report_payload(
    *,
    tier: str = "basic",
    upgrade: bool | str = False,
    sku: str = "",
    key_persons: list[dict] | None = None,
) -> dict:
    return {
        "tier": tier,
        "plan": tier,
        "sku": sku,
        "plan_name": "49元初筛报告" if tier == "basic" else "99元完整报告",
        "sections_manifest": [],
        "report_meta": {"subject_name": "甲公司", "credit_code": "91320000TEST000001"},
        "subject": {"current_name": "甲公司"},
        "key_persons": key_persons or [],
        "lawyer_contact": {},
        "limitations": ["案件、执行、财产未查询"],
        "upgrade_teaser": upgrade,
    }


class FrontendPaidFlowBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not EDGE.exists():
            raise RuntimeError(f"Edge executable not found: {EDGE}")
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _StaticHandler)
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.httpd.server_port}"
        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch(headless=True, executable_path=str(EDGE))

    @classmethod
    def tearDownClass(cls) -> None:
        cls.browser.close()
        cls.pw.stop()
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def setUp(self) -> None:
        self.context = self.browser.new_context()
        self.page = self.context.new_page()
        self.page.set_default_timeout(2500)
        self.page.set_default_navigation_timeout(5000)
        self.api_calls: list[dict] = []

    def tearDown(self) -> None:
        self.context.close()

    def _route_json(self, responder) -> None:
        def handler(route: Route) -> None:
            request = route.request
            entry = {
                "method": request.method,
                "path": urlparse(request.url).path,
                "url": request.url,
                "body": request.post_data_json if request.post_data else None,
            }
            self.api_calls.append(entry)
            status, payload = responder(entry)
            route.fulfill(status=status, content_type="application/json", body=json.dumps(payload, ensure_ascii=False))

        self.page.route("**/api/**", handler)

    def test_report_missing_case_never_opens_demo(self) -> None:
        self._route_json(lambda _entry: (500, {"detail": "unexpected api call"}))
        self.page.goto(f"{self.base}/report.html")
        self.page.wait_for_selector("text=缺少案件编号")
        self.assertFalse(any(call["path"].startswith("/api/report/") for call in self.api_calls))
        self.assertTrue(self.page.locator("a[href*='query.html']").count())

    def test_query_with_stale_lead_returns_to_contact_step_without_api_call(self) -> None:
        self._route_json(lambda _entry: (500, {"detail": "unexpected api call"}))
        self.page.add_init_script(
            "sessionStorage.setItem('zhxb_lead', JSON.stringify({name:'张三',phone:'13800138000'}));"
        )
        self.page.goto(f"{self.base}/query.html")
        self.page.wait_for_url("**/start.html?reason=lead_incomplete")
        self.assertFalse(any(call["path"] == "/api/free/company-name" for call in self.api_calls))

    def test_query_preserves_intentional_blank_uscc_for_restored_company(self) -> None:
        self.page.add_init_script(
            "sessionStorage.setItem('zhxb_lead', JSON.stringify({name:'张三',phone:'13800138000',location:'东莞',query_consent:true}));"
            "sessionStorage.setItem('zhxb_company_input', '东莞市轨道交通有限公司');"
            "sessionStorage.setItem('zhxb_company_uscc', '');"
        )
        self.page.goto(f"{self.base}/query.html")

        self.assertEqual("东莞市轨道交通有限公司", self.page.locator("#company_name").input_value())
        self.assertEqual("", self.page.locator("#company_uscc").input_value())

    def test_query_renders_backend_validation_error_instead_of_not_found(self) -> None:
        def responder(entry: dict):
            if entry["path"] == "/api/free/company-name":
                return 422, {
                    "detail": [{"loc": ["body", "case_location"], "msg": "Field required"}],
                }
            return 500, {"detail": "unexpected"}

        self._route_json(responder)
        self.page.add_init_script(
            "sessionStorage.setItem('zhxb_lead', JSON.stringify({name:'张三',phone:'13800138000',location:'东莞',query_consent:true}));"
        )
        self.page.goto(f"{self.base}/query.html")
        self.page.locator("#company_name").fill("华为技术有限公司")
        self.page.locator("#company_uscc").fill("91440300MA5EXAMPB0")
        self.page.get_by_role("button", name="0元免费核验").click()
        self.page.wait_for_selector("text=Field required")
        body = self.page.locator("body").inner_text()
        self.assertNotIn("暂时没有核验到这家公司", body)

    def test_demo_requires_explicit_opt_in(self) -> None:
        self._route_json(lambda _entry: (200, _report_payload(tier="pro")))
        self.page.goto(f"{self.base}/report.html?case_id=DEMO_demo_case_b")
        self.page.wait_for_selector("text=演示报告需要从演示入口打开")
        self.assertFalse(any(call["path"].startswith("/api/report/") for call in self.api_calls))

        self.page.goto(f"{self.base}/report.html?case_id=DEMO_demo_case_b&demo=1")
        self.page.wait_for_selector("text=99元完整报告")
        self.assertTrue(any(call["path"] == "/api/report/demo" for call in self.api_calls))

    def test_payment_case_mismatch_hides_proof_controls(self) -> None:
        def responder(entry: dict):
            if entry["path"] == "/api/pay/PAY_A":
                return 200, {
                    "order_id": "PAY_A",
                    "case_id": "CASE_B",
                    "plan": "basic",
                    "plan_name": "49元初筛报告",
                    "price": 49,
                    "status": "awaiting_payment",
                }
            if entry["path"] == "/api/site-config":
                return 200, {"payment_qr_url": "/static/payment_qr.png"}
            return 500, {"detail": "unexpected"}

        self._route_json(responder)
        self.page.goto(f"{self.base}/pay.html?order_id=PAY_A&case_id=CASE_A")
        self.page.wait_for_selector("text=订单与案件不匹配")
        self.page.wait_for_selector("#paymentPanel", state="hidden")
        self.assertFalse(self.page.locator("#proofForm").is_visible())

    def test_configured_epay_posts_signed_form_to_gateway(self) -> None:
        gateway_requests: list[dict] = []

        def responder(entry: dict):
            if entry["path"] == "/api/pay/PAY_A":
                return 200, {
                    "order_id": "PAY_A",
                    "case_id": "CASE_A",
                    "plan": "basic",
                    "plan_name": "49元初筛报告",
                    "price": 49,
                    "status": "awaiting_payment",
                    "online_payment_status": "configured",
                }
            if entry["path"] == "/api/site-config":
                return 200, {"payment_qr_url": ""}
            if entry["path"] == "/api/pay/PAY_A/epay-checkout":
                self.assertEqual({"pay_type": "wxpay"}, entry["body"])
                return 200, {
                    "gateway": f"{self.base}/submit.php",
                    "params": {
                        "pid": "1000",
                        "type": "wxpay",
                        "out_trade_no": "PAY_A",
                        "money": "49.00",
                        "sign": "a" * 32,
                        "sign_type": "MD5",
                    },
                }
            return 500, {"detail": "unexpected"}

        self._route_json(responder)
        self.page.route(
            "**/submit.php",
            lambda route: (
                gateway_requests.append({
                    "method": route.request.method,
                    "body": route.request.post_data or "",
                }),
                route.fulfill(status=200, content_type="text/html", body="<h1>支付平台</h1>"),
            )[-1],
        )
        self.page.goto(f"{self.base}/pay.html?order_id=PAY_A&case_id=CASE_A")
        self.page.get_by_role("button", name="微信在线支付").click()
        self.page.wait_for_url("**/submit.php")
        self.assertTrue(any(call["path"].endswith("/epay-checkout") for call in self.api_calls))
        self.assertEqual("POST", gateway_requests[0]["method"])
        self.assertIn("out_trade_no=PAY_A", gateway_requests[0]["body"])

    def test_paid_basic_upgrade_creates_server_quoted_full_report_order(self) -> None:
        def responder(entry: dict):
            if entry["path"] == "/api/report/case/CASE_A":
                return 200, _report_payload(tier="basic", upgrade=True)
            if entry["path"] == "/api/pay/create":
                self.assertEqual("POST", entry["method"])
                self.assertEqual({"case_id": "CASE_A", "target_sku": "full_49"}, entry["body"])
                return 200, {
                    "order_id": "PAY_UPGRADE",
                    "case_id": "CASE_A",
                    "price": 40,
                    "next_url": "/pay.html?order_id=PAY_UPGRADE&case_id=CASE_A&plan=pro&sku=full_49",
                }
            if entry["path"] in {"/api/pay/PAY_UPGRADE", "/api/site-config"}:
                return 200, {}
            return 500, {"detail": f"unexpected {entry['path']}"}

        self._route_json(responder)
        self.page.goto(f"{self.base}/report.html?case_id=CASE_A&order_id=PAY_BASIC")
        self.page.get_by_role("button", name="支付49元解锁完整报告").last.click()
        self.page.wait_for_url("**/pay.html?order_id=PAY_UPGRADE**")
        self.assertTrue(any(call["path"] == "/api/pay/create" for call in self.api_calls))
        self.assertFalse(any(call["path"] == "/api/pay/upgrade" for call in self.api_calls))

    def test_capture_report_value_delivery_screenshots(self) -> None:
        output = Path(__file__).resolve().parents[2] / ".delivery" / "runs" / "report-value" / "screenshots"
        output.mkdir(parents=True, exist_ok=True)

        identity = {
            "ok": True, "case_id": "CASE_A", "order_id": "PAY_IDENTITY", "company_name": "东莞市达明发展有限公司",
            "uscc": "91440300MA5EXAMPL9", "legal_representative": "示例申请人乙", "registration_status": "存续",
            "workforce": {"employee_count": "26人", "period": "2025年度报告", "status": "queried"},
            "social_security": {"insured_count": "21人", "period": "2025年度报告", "status": "queried"},
            "litigation_counts": {"judicial_documents": 12, "case_filings": 3, "status": "queried"},
            "business_abnormal": {"count": 0, "status": "queried"},
        }
        self.page.set_viewport_size({"width": 390, "height": 844})
        self.page.add_init_script(
            "sessionStorage.setItem('zhxb_company_input','东莞市达明发展有限公司');"
            "sessionStorage.setItem('zhxb_company_uscc','91440300MA5EXAMPL9');"
        )
        self._route_json(lambda entry: (200, identity) if entry["path"] == "/api/free/identity-confirm" else (200, {}))
        self.page.goto(f"{self.base}/subject-confirm.html?case_id=CASE_A&order_id=PAY_IDENTITY")
        self.page.wait_for_selector("text=最近公示年报从业人数")
        self.page.screenshot(path=str(output / "initial-metrics-390.png"), full_page=True)

        self.page.unroute("**/api/**")
        def report_responder(entry: dict):
            if entry["path"] == "/api/report/case/CASE_A" and "PAY_LOADING" in entry["url"]:
                return 202, {"job_id": "JOB_A", "status": "running", "completed_count": 4, "total_count": 10, "estimated_seconds_remaining": 60}
            if entry["path"] == "/api/report/jobs/JOB_A":
                return 200, {"job_id": "JOB_A", "status": "running", "completed_count": 4, "total_count": 10, "estimated_seconds_remaining": 60}
            if entry["path"] == "/api/report/case/CASE_A" and "PAY_FULL" in entry["url"]:
                payload = _report_payload(tier="pro", sku="full_49")
                payload.update({
                    "sections_manifest": ["profile"],
                    "subject": {"current_name": "东莞市达明发展有限公司", "credit_code": "91440300MA5EXAMPL9", "status": "存续", "legal_representative": "示例申请人乙"},
                    "shareholders": [{"name": "示例申请人乙", "holding": "23.38%", "subscribed": "37.41万", "paid_in": "37.408万"}],
                })
                return 200, payload
            if entry["path"] == "/api/report/case/CASE_A":
                payload = _report_payload(tier="basic", upgrade=True, sku="screening_9")
                payload["sections_manifest"] = ["profile"]
                return 200, payload
            return 200, {}
        self._route_json(report_responder)

        self.page.set_viewport_size({"width": 1440, "height": 900})
        self.page.goto(f"{self.base}/report.html?case_id=CASE_A&order_id=PAY_LOADING")
        self.page.wait_for_selector("text=预计还需约 1:00")
        self.page.screenshot(path=str(output / "loading-eta-1440.png"), full_page=False)

        self.page.set_viewport_size({"width": 430, "height": 932})
        self.page.goto(f"{self.base}/report.html?case_id=CASE_A&order_id=PAY_BASIC")
        self.page.wait_for_selector("text=支付49元解锁完整报告")
        self.page.screenshot(path=str(output / "screening-full49-cta-430.png"), full_page=True)

        self.page.set_viewport_size({"width": 1440, "height": 900})
        self.page.goto(f"{self.base}/report.html?case_id=CASE_A&order_id=PAY_FULL")
        self.page.wait_for_selector("text=23.38%")
        self.page.screenshot(path=str(output / "full-shareholders-1440.png"), full_page=True)

    def test_full_report_renders_paid_key_people(self) -> None:
        payload = _report_payload(
            tier="pro",
            sku="full_49",
            key_persons=[{"name": "测试人员", "position": "经理"}],
        )
        payload["sections_manifest"] = ["profile"]
        self._route_json(lambda _entry: (200, payload))

        self.page.goto(f"{self.base}/report.html?case_id=CASE_A&order_id=PAY_FULL")
        self.page.wait_for_selector("text=测试人员")

        self.assertTrue(self.page.get_by_role("heading", name="主要人员").is_visible())
        self.assertIn("经理", self.page.locator("#app").inner_text())

    def test_interpret_report_only_offers_strategy_upgrade(self) -> None:
        payload = _report_payload(
            tier="pro",
            sku="interpret_89",
            upgrade="399 元含最长 2 小时诉讼策略咨询。",
        )
        self._route_json(lambda _entry: (200, payload))

        self.page.goto(f"{self.base}/report.html?case_id=CASE_A&order_id=PAY_INTERPRET")
        self.page.wait_for_selector("text=升级 ¥399 诉讼策略咨询")

        self.assertEqual(0, self.page.get_by_role("button", name="升级 ¥49 完整报告").count())
        self.assertEqual(0, self.page.get_by_role("button", name="¥89 律师协助解读报告").count())
        self.assertEqual(1, self.page.get_by_role("button", name="升级 ¥399 诉讼策略咨询").count())

    def test_structured_report_error_links_to_payment(self) -> None:
        self._route_json(
            lambda _entry: (
                402,
                {"detail": {"code": "payment_required", "message": "请先付款并等待到账确认"}},
            )
        )
        self.page.goto(f"{self.base}/report.html?case_id=CASE_A")
        self.page.wait_for_selector("text=请先付款并等待到账确认")
        self.assertTrue(self.page.locator("a[href*='plans.html'][href*='CASE_A']").count())
        self.assertNotIn("[object Object]", self.page.locator("#app").inner_text())

    def test_success_without_case_disables_report_link(self) -> None:
        self.page.goto(f"{self.base}/success.html?booking_id=BOOK_A")
        self.page.wait_for_selector("text=缺少案件编号")
        report = self.page.locator("#report")
        self.assertEqual("true", report.get_attribute("aria-disabled"))
        self.assertNotIn("DEMO", report.get_attribute("href") or "")

    def test_pending_subject_copy_does_not_claim_verified(self) -> None:
        self.page.add_init_script(
            """
            sessionStorage.setItem('zhxb_company_input', '甲公司');
            sessionStorage.setItem('zhxb_case_id', 'CASE_PENDING');
            sessionStorage.setItem('zhxb_company_uscc', '91320000TEST000001');
            sessionStorage.setItem('zhxb_company_confirm', JSON.stringify({
              route: 'manual_official_verification',
              uscc_provided: true,
              uscc: '91320000TEST000001'
            }));
            """
        )
        self.page.goto(f"{self.base}/subject-confirm.html?case_id=CASE_PENDING")
        body = self.page.locator("body").inner_text()
        self.assertIn("免费核验已完成", body)
        self.assertIn("支付1元解锁初步报告", body)
        self.assertNotIn("初步报告已生成", body)

    def test_subject_confirm_uscc_creates_identity_order(self) -> None:
        def responder(entry: dict):
            if entry["path"] == "/api/pay/create":
                return 200, {
                    "order_id": "PAY_IDENTITY",
                    "case_id": "CASE_IDENTITY",
                    "next_url": "/pay.html?order_id=PAY_IDENTITY&case_id=CASE_IDENTITY&sku=identity_1",
                }
            return 500, {"detail": "unexpected"}

        self._route_json(responder)
        self.page.add_init_script(
            """
            if (location.pathname.includes('subject-confirm')) {
              sessionStorage.setItem('zhxb_lead', JSON.stringify({
                name: '张三', phone: '13800138000', location: '东莞', query_consent: true
              }));
              sessionStorage.setItem('zhxb_company_input', '东莞市轨道交通有限公司');
              sessionStorage.setItem('zhxb_case_id', 'CASE_IDENTITY');
              sessionStorage.setItem('zhxb_company_uscc', '91440300MA5EXAMPA4');
            }
            """
        )
        self.page.goto(f"{self.base}/subject-confirm.html?case_id=CASE_IDENTITY")
        with self.page.expect_request("**/api/pay/create") as request_info:
            self.page.get_by_role("button", name="支付1元解锁初步报告").click()

        body = request_info.value.post_data_json
        self.assertEqual("CASE_IDENTITY", body["case_id"])
        self.assertEqual("identity_1", body["target_sku"])
        self.page.wait_for_url("**/pay.html?order_id=PAY_IDENTITY**")
        self.assertEqual("91440300MA5EXAMPA4", self.page.evaluate("sessionStorage.getItem('zhxb_company_uscc')"))

    def test_paid_identity_confirmation_renders_basic_fields_and_eight_yuan_cta(self) -> None:
        def responder(entry: dict):
            if entry["path"] == "/api/free/identity-confirm":
                self.assertEqual({"order_id": "PAY_IDENTITY", "uscc": "91440300MA5EXAMPA4"}, entry["body"])
                return 200, {
                    "ok": True, "case_id": "CASE_IDENTITY", "order_id": "PAY_IDENTITY",
                    "company_name": "东莞市轨道交通有限公司", "uscc": "91440300MA5EXAMPA4",
                    "legal_representative": "测试法人", "registration_status": "存续",
                    "registered_capital": "1000万元", "established_at": "2009-01-01",
                }
            return 500, {"detail": "unexpected"}

        self._route_json(responder)
        self.page.add_init_script(
            "sessionStorage.setItem('zhxb_case_id','CASE_IDENTITY');"
            "sessionStorage.setItem('zhxb_company_input','东莞市轨道交通有限公司');"
            "sessionStorage.setItem('zhxb_company_uscc','91440300MA5EXAMPA4');"
        )
        self.page.goto(f"{self.base}/subject-confirm.html?case_id=CASE_IDENTITY&order_id=PAY_IDENTITY")
        self.page.wait_for_selector("text=初步报告已生成")
        self.assertIn("测试法人", self.page.locator("body").inner_text())
        self.assertTrue(self.page.get_by_role("button", name="再付 8 元查看9元报告").is_visible())

    def test_consultation_prefills_and_submits_real_case(self) -> None:
        def responder(entry: dict):
            if entry["path"] == "/api/report/case/CASE_A":
                return 200, _report_payload(tier="basic")
            if entry["path"] == "/api/consult/book":
                self.assertEqual("CASE_A", entry["body"]["case_id"])
                self.assertEqual("2026-08-01", entry["body"]["appointment_date"])
                self.assertEqual("14:00-18:00", entry["body"]["appointment_slot"])
                return 200, {"booking_id": "BOOK_A", "status": "submitted", "msg": "ok", "contact": {}}
            return 500, {"detail": "unexpected"}

        self.page.add_init_script(
            "sessionStorage.setItem('zhxb_lead', JSON.stringify({name:'张三',phone:'13800138000',location:'东莞'}));"
        )
        self._route_json(responder)
        self.page.goto(f"{self.base}/report.html?case_id=CASE_A&order_id=PAY_BASIC")
        self.page.get_by_role("link", name="预约律师线上解读").click()
        self.assertEqual("张三", self.page.locator("#cName").input_value())
        self.assertEqual("13800138000", self.page.locator("#cPhone").input_value())
        self.assertEqual("东莞", self.page.locator("#cLoc").input_value())
        self.page.get_by_role("button", name="提交预约").click()
        self.assertIn("请选择方便联系的日期", self.page.locator("#cDateError").inner_text())
        self.assertIn("请选择方便联系的时间", self.page.locator("#cSlotError").inner_text())
        self.assertFalse(any(call["path"] == "/api/consult/book" for call in self.api_calls))
        self.page.locator("#cDate").fill("2026-08-01")
        self.page.locator("#cSlot").select_option("14:00-18:00")
        self.page.get_by_role("button", name="提交预约").click()
        self.page.wait_for_url("**/success.html?**")
        self.assertTrue(any(call["path"] == "/api/consult/book" for call in self.api_calls))

    def test_report_processing_polls_real_job_progress_until_ready(self) -> None:
        report_calls = {"count": 0}

        def responder(entry: dict):
            if entry["path"] == "/api/report/case/CASE_A":
                report_calls["count"] += 1
                if report_calls["count"] == 1:
                    return 202, {
                        "code": "report_processing", "job_id": "JOB_A", "status": "running",
                        "completed_count": 3, "total_count": 7, "current_dataset": "jh_10034_execution_list",
                    }
                return 200, _report_payload(tier="basic")
            if entry["path"] == "/api/report/jobs/JOB_A":
                return 200, {
                    "job_id": "JOB_A", "status": "ready", "completed_count": 7,
                    "total_count": 7, "current_dataset": "",
                }
            return 500, {"detail": "unexpected"}

        self._route_json(responder)
        self.page.goto(f"{self.base}/report.html?case_id=CASE_A&order_id=PAY_BASIC")
        self.page.wait_for_function("document.body.innerText.includes('甲公司')")
        self.assertGreaterEqual(report_calls["count"], 2)
        self.assertEqual("none", self.page.locator("#loading").evaluate("el => el.style.display"))

    def test_report_lookup_page_posts_identity_and_renders_masked_result(self) -> None:
        def responder(entry: dict):
            if entry["path"] == "/api/report/lookup":
                self.assertEqual("POST", entry["method"])
                self.assertEqual({"name": "张三", "phone": "13800138000"}, entry["body"])
                return 200, {
                    "message": "查询已完成。若信息匹配，报告会显示在下方。",
                    "items": [{
                        "job_id": "JOB_A", "company_name": "甲***公司", "plan": "basic",
                        "status": "running", "next_url": "/report.html?case_id=CASE_A&order_id=PAY_A&access_token=TOKEN",
                    }],
                }
            return 500, {"detail": "unexpected"}

        self._route_json(responder)
        self.page.goto(f"{self.base}/report-lookup.html")
        self.page.locator("#lookupName").fill("张三")
        self.page.locator("#lookupPhone").fill("13800138000")
        self.page.get_by_role("button", name="查询我的报告").click()
        self.page.wait_for_selector("text=甲***公司")
        self.assertTrue(self.page.locator("a[href*='access_token=TOKEN']").count())

    def test_all_release_pages_fit_four_viewports_without_console_errors(self) -> None:
        pages = [
            "index.html", "start.html", "query.html", "subject-confirm.html",
            "plans.html", "report.html", "pay.html", "success.html",
            "preview.html", "assessment.html", "clue.html", "natural-person.html",
            "report-lookup.html", "admin.html",
        ]
        console_errors: list[str] = []
        failed_responses: list[str] = []
        self.page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)
        self.page.on("response", lambda response: failed_responses.append(response.url) if response.status >= 400 else None)
        self.page.route(
            "**/api/site-config",
            lambda route: route.fulfill(status=200, content_type="application/json", body="{}"),
        )
        catalog = {
            "catalog_version": "v2",
            "plans": [
                {"key": key, "name": name, "price_fen": price, "report_plan": plan,
                 "consult_minutes": minutes, "entitlements": [],
                 "display_list_price_fen": None, "promotion_active": False}
                for key, name, price, plan, minutes in (
                    ("name_free", "0元·公司核验卡", 0, None, 0),
                    ("identity_1", "1元·初步报告", 100, "initial", 0),
                    ("screening_9", "9元·详细报告", 900, "basic", 0),
                    ("full_49", "49元·完整执行分析报告", 4900, "pro", 0),
                    ("interpret_89", "89元·律师协助解读报告", 8900, "pro", 15),
                    ("strategy_399", "399元·诉讼策略咨询", 39900, "pro", 120),
                )
            ],
        }
        self.page.route(
            "**/api/pay/plans",
            lambda route: route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(catalog, ensure_ascii=False),
            ),
        )
        for width in (390, 430, 768, 1440):
            self.page.set_viewport_size({"width": width, "height": 900})
            for path in pages:
                self.page.goto(f"{self.base}/{path}")
                self.assertTrue(self.page.locator("body").inner_text().strip(), f"{width}px {path} 页面为空")
                overflow = self.page.evaluate("document.documentElement.scrollWidth - window.innerWidth")
                self.assertLessEqual(overflow, 1, f"{width}px {path} 横向溢出 {overflow}px")
        self.assertEqual([], console_errors, f"失败请求：{failed_responses}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
