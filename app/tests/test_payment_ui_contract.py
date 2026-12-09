from __future__ import annotations

import unittest
from pathlib import Path


STATIC = Path(__file__).resolve().parents[1] / "static"


class PaymentUiContractTests(unittest.TestCase):
    def test_pricing_page_exposes_six_server_skus(self) -> None:
        text = (STATIC / "plans.html").read_text(encoding="utf-8")
        for sku in (
            "name_free", "identity_1", "screening_9", "full_49",
            "interpret_89", "strategy_399",
        ):
            self.assertIn(sku, text)
        self.assertIn("target_sku: selected", text)
        self.assertNotIn("data-plan=\"basic_49\"", text)
        self.assertNotIn("data-plan=\"pro_99\"", text)
        self.assertIn("/api/pay/plans", text)
        self.assertIn("loadCatalog", text)

    def test_query_page_uses_zero_cost_name_endpoint(self) -> None:
        text = (STATIC / "query.html").read_text(encoding="utf-8")
        self.assertIn("/api/free/company-name", text)
        self.assertNotIn("/api/free/company-confirm", text)
        self.assertIn("0元公司核验", text)
        self.assertIn("营业执照代码", text)
        self.assertIn("免费核验完成", text)

    def test_start_page_truthfully_separates_zero_and_one_yuan_identity_data(self) -> None:
        text = (STATIC / "start.html").read_text(encoding="utf-8")

        self.assertIn("0元步骤使用姓名和营业执照代码免费核验", text)
        self.assertIn("支付1元解锁初步报告", text)
        self.assertNotIn("0元步骤仅保存公司名称", text)

    def test_subject_confirmation_uses_paid_identity_endpoint(self) -> None:
        text = (STATIC / "subject-confirm.html").read_text(encoding="utf-8")
        self.assertIn("identity_1", text)
        self.assertIn("/api/free/identity-confirm", text)
        self.assertIn("1元初步报告", text)
        self.assertIn("再付 8 元", text)

    def test_report_upgrade_uses_generic_sku_quote(self) -> None:
        text = (STATIC / "report.html").read_text(encoding="utf-8")
        self.assertIn("target_sku:sku", text)
        self.assertNotIn("{order_id:orderId,target:'pro'}", text)

    def test_payment_page_uses_real_order_and_proof_api(self) -> None:
        text = (STATIC / "pay.html").read_text(encoding="utf-8")
        self.assertIn("payment_qr_url", text)
        self.assertIn("/proof", text)
        self.assertNotIn("创建演示订单", text)
        self.assertNotIn("DEMO_", text)
        self.assertIn("credited_fen", text)
        self.assertIn("payable_fen", text)
        self.assertIn("验证激活码并继续", text)
        self.assertIn("1、9、49、89、399 元服务", text)
        self.assertNotIn("1、9、49、99、399 元服务", text)

    def test_home_page_exposes_complete_low_price_funnel(self) -> None:
        text = (STATIC / "index.html").read_text(encoding="utf-8")
        for label in ("0 元", "1 元", "9 元", "49 元", "89 元", "399 元"):
            self.assertIn(label, text)
        self.assertIn("原价 99 元", text)
        self.assertNotIn("¥49→¥99 补 ¥50", text)
        self.assertIn("免费核验", text)
        self.assertIn("初步报告", text)
        self.assertNotIn("先免费看结论", text)
        self.assertNotIn("先看结论再决定", text)
        self.assertIn("v1.2.0", text)
        self.assertNotIn("v0.9.1", text)

    def test_lookup_page_renders_sku_and_consultation_status(self) -> None:
        text = (STATIC / "report-lookup.html").read_text(encoding="utf-8")
        for sku in ("identity_1", "screening_9", "full_49", "interpret_89", "strategy_399"):
            self.assertIn(sku, text)
        self.assertIn("item.consultation", text)
        self.assertIn("delivery_summary", text)

    def test_admin_api_helper_can_send_review_posts(self) -> None:
        text = (STATIC / "admin.html").read_text(encoding="utf-8")
        self.assertIn("async function api(path, options={})", text)
        self.assertIn("/approve", text)
        self.assertIn("/reject", text)
        self.assertIn("Content-Type", text)

    def test_admin_activation_code_ui_supports_purpose_batch_and_one_year_expiry(self) -> None:
        text = (STATIC / "admin.html").read_text(encoding="utf-8")
        self.assertIn('id="beta-code-purpose"', text)
        self.assertIn('id="beta-code-batch-note"', text)
        self.assertIn('max="525600"', text)
        self.assertIn("purpose,batch_note", text)
        for sku in ("identity_1", "screening_9", "full_49", "interpret_89", "strategy_399"):
            self.assertIn(f'value="{sku}"', text)
        self.assertIn('id="beta-code-credit-value"', text)

    def test_admin_can_manage_consultation_entitlements(self) -> None:
        text = (STATIC / "admin.html").read_text(encoding="utf-8")
        self.assertIn("/api/admin/service-entitlements", text)
        self.assertIn("delivery_summary", text)
        self.assertIn("internal_note", text)
        self.assertIn("/transition", text)
        self.assertIn('id="sc-consult_slot_capacity"', text)
        self.assertIn("consult_slot_capacity", text)
        self.assertIn("kind:'consultation'", text)
        self.assertIn("完成交付", text)

    def test_admin_funnel_uses_current_tier_names_instead_of_legacy_prices(self) -> None:
        text = (STATIC / "admin.html").read_text(encoding="utf-8")

        for label in ("仅详细报告", "完整报告权益"):
            self.assertIn(label, text)
        for stale in ("卡在 49 元", "已付 49 元", "已付 99 元", "99 元付费"):
            self.assertNotIn(stale, text)

    def test_admin_orders_prefer_public_sku_names_over_internal_report_plans(self) -> None:
        page = (STATIC / "admin.html").read_text(encoding="utf-8")
        api = (STATIC.parent / "api_admin.py").read_text(encoding="utf-8")

        self.assertIn('"sku": o.get("sku")', api)
        self.assertIn('"plan_name": o.get("plan_name")', api)
        self.assertIn("x.plan_name||skuNames[x.sku]||x.plan", page)
        self.assertIn("basic（详细报告/历史订单）", page)
        self.assertIn("pro（完整报告/咨询/历史订单）", page)

    def test_scorecard_upsell_matches_the_current_9_to_49_upgrade(self) -> None:
        text = (STATIC / "scorecard.js").read_text(encoding="utf-8")

        self.assertIn("补 40 元升级 49 元完整报告", text)
        self.assertNotIn("补50元升级99元版", text)

    def test_report_table_formats_nested_provider_values_for_people_and_companies(self) -> None:
        text = (STATIC / "report.html").read_text(encoding="utf-8")
        self.assertIn("function cellValue", text)
        self.assertIn("cellValue(it[f])", text)

    def test_report_distinguishes_empty_results_from_unavailable_results(self) -> None:
        text = (STATIC / "report.html").read_text(encoding="utf-8")
        self.assertIn("已查询，暂无记录", text)
        self.assertIn("本次未取得", text)

    def test_locked_report_fields_have_full_49_upgrade_cta(self) -> None:
        text = (STATIC / "report.html").read_text(encoding="utf-8")
        self.assertIn("支付49元解锁完整报告", text)
        self.assertIn("upgradeTo('full_49')", text)
        self.assertNotIn("实际控制人:<b>—</b>", text)

    def test_loading_page_shows_numeric_eta_and_reduced_motion(self) -> None:
        text = (STATIC / "report.html").read_text(encoding="utf-8")
        self.assertIn('id="etaCountdown"', text)
        self.assertIn("estimated_seconds_remaining", text)
        self.assertIn("预计还需约", text)
        self.assertIn("prefers-reduced-motion:reduce", text)

    def test_initial_report_names_four_paid_metrics(self) -> None:
        text = (STATIC / "subject-confirm.html").read_text(encoding="utf-8")
        for label in ("最近公示年报从业人数", "最近公示年报社保人数", "诉讼信息", "经营异常"):
            self.assertIn(label, text)

    def test_report_wide_provider_tables_scroll_inside_tablet_viewport(self) -> None:
        text = (STATIC / "report.html").read_text(encoding="utf-8")
        self.assertIn("@media(max-width:920px)", text)
        self.assertIn("max-width:100%;overflow-x:auto", text)

    def test_application_has_a_no_content_favicon_route(self) -> None:
        main_text = (STATIC.parent / "main.py").read_text(encoding="utf-8")
        self.assertIn('@app.get("/favicon.ico"', main_text)
        self.assertIn("status_code=204", main_text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
