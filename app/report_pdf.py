# -*- coding: utf-8 -*-
"""执行宝 v1.2.0 B3 · PDF 报告生成(reportlab 九章文字版)

- render_report_pdf(report_dict) -> bytes:九章结构,版式干净,不复刻 HTML 视觉
- 中文字体:优先 managed runtime bundled NotoSansSC(探测 sys.executable 上三级 +
  daimon_runtime/**/fonts + %APPDATA%/daimon-share),找不到 TTF 用 STSong-Light 兜底
- normalize_report():把 build_report 旧结构(risk_counts/无 report_meta)适配成统一结构,
  供 /api/report/case/{id}/download.pdf 与 admin PDF 导出共用(不编造任何数据)
"""
from __future__ import annotations

import datetime
import os
import re
import sys
from io import BytesIO
from pathlib import Path
from typing import Any, Optional

_CN_NUM = "一二三四五六七八九十"

_FONT_REG = "Helvetica"
_FONT_BOLD = "Helvetica-Bold"
_FONT_READY = False


def _register_cjk_font() -> None:
    """注册 CJK 字体(进程级一次)。找不到 TTF 时用 STSong-Light + UnicodeCIDFont 兜底"""
    global _FONT_REG, _FONT_BOLD, _FONT_READY
    if _FONT_READY:
        return
    _FONT_READY = True
    from reportlab.pdfbase import pdfmetrics

    candidates: list[Path] = []
    exe = Path(sys.executable).resolve()
    # managed runtime:<root>/.venv/Scripts/python.exe → 上三级 = runtime/python(其下有 fonts/)
    for base in (exe.parent, exe.parent.parent, exe.parent.parent.parent, exe.parent.parent.parent.parent):
        candidates.append(base / "fonts")
        # daimon_runtime/**/fonts 探测
        dr = base / "daimon_runtime"
        if dr.is_dir():
            candidates.extend(dr.glob("**/fonts"))
    appdata = os.environ.get("APPDATA")
    if appdata:
        candidates.append(Path(appdata) / "daimon-share" / "daimon" / "runtime" / "python" / "fonts")

    for d in candidates:
        reg = d / "NotoSansSC-Regular.ttf"
        if reg.exists():
            try:
                from reportlab.pdfbase.ttfonts import TTFont
                pdfmetrics.registerFont(TTFont("ZHB-CJK", str(reg)))
                bold = d / "NotoSansSC-Bold.ttf"
                if bold.exists():
                    pdfmetrics.registerFont(TTFont("ZHB-CJK-B", str(bold)))
                else:
                    pdfmetrics.registerFont(TTFont("ZHB-CJK-B", str(reg)))
                _FONT_REG, _FONT_BOLD = "ZHB-CJK", "ZHB-CJK-B"
                return
            except Exception:
                continue
    # 兜底:内置 CID 字体(无需 TTF 文件)
    try:
        from reportlab.pdfbase.cidfonts import UnicodeCIDFont
        pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
        _FONT_REG = _FONT_BOLD = "STSong-Light"
    except Exception:
        pass  # 最后兜底 Helvetica(中文会变豆腐块,仅极端环境)


def _s(x: Any) -> str:
    return str(x if x is not None else "—")


def _strip_no(x: Any) -> str:
    return re.sub(r"^\s*\d+\s*[.、．]\s*", "", str(x if x is not None else ""))


def _xml(x: Any) -> str:
    """platypus Paragraph 转义"""
    s = _s(x)
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def normalize_report(r: dict, case_id: str = "") -> dict:
    """把 build_report 旧结构适配成统一结构(demo 结构直接透传)"""
    r2 = dict(r)
    if not r2.get("risk_sections") and isinstance(r2.get("risk_counts"), dict):
        r2["risk_sections"] = list(r2["risk_counts"].values())
    if not r2.get("report_meta"):
        from site_config import get_config
        cfg = get_config()
        subject = r2.get("subject") or {}
        try:
            from store import CASE_STORE
            case = CASE_STORE.get(case_id) or {}
        except Exception:
            case = {}
        subject_name = (case.get("subject_name") or case.get("company_name")
                        or subject.get("current_name") or case_id or "—")
        brand = cfg.get("report_brand") or f"{cfg['lawyer_firm']} · 执行宝"
        r2["report_meta"] = {
            "brand": brand,
            "brand_display": (f"{cfg['report_brand']} · 企业执行风险与财产尽调报告"
                              if cfg.get("report_brand") else brand),
            "title": "企业执行风险与财产尽调报告",
            "subtitle": cfg.get("report_subtitle"),
            "report_no": f"ZHB-{case_id or 'DEMO'}-{datetime.date.today().isoformat().replace('-', '')}",
            "report_date": datetime.date.today().isoformat(),
            "subject_name": subject_name,
            "credit_code": case.get("credit_code") or r2.get("credit_code") or "—",
            "source_note": f"信源:{r2.get('data_source') or '企业公开信息授权查询通道'} · 数据日期:{r2.get('queried_at') or '—'}",
        }
    if not r2.get("lawyer_contact"):
        from api_report import _site_lawyer_contact
        r2["lawyer_contact"] = _site_lawyer_contact()
    if not r2.get("plan_name"):
        plan = r2.get("plan", "basic")
        r2["plan_name"] = {"pro": "99元·完整执行分析报告", "basic": "49元·执行线索初筛报告"}.get(plan, plan)
    return r2


def render_report_pdf(r: dict) -> bytes:
    """九章文字版 PDF。输入:与 /api/report/demo 同结构(或经 normalize_report 适配)"""
    _register_cjk_font()
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import (Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle)

    NAVY = colors.HexColor("#0b2f5b")
    GOLD = colors.HexColor("#b8933a")
    GRID = colors.HexColor("#c8d2de")
    MUTED = colors.HexColor("#637486")

    def st(name: str, **kw) -> ParagraphStyle:
        base = dict(fontName=_FONT_REG, fontSize=9.5, leading=15, wordWrap="CJK",
                    textColor=colors.HexColor("#1a2332"))
        base.update(kw)
        return ParagraphStyle(name, **base)

    S_TITLE = st("title", fontName=_FONT_BOLD, fontSize=17, leading=23, textColor=NAVY)
    S_BRAND = st("brand", fontName=_FONT_BOLD, fontSize=11.5, leading=16, textColor=NAVY)
    S_META = st("meta", fontSize=9, leading=13.5, textColor=MUTED)
    S_H2 = st("h2", fontName=_FONT_BOLD, fontSize=13, leading=18, textColor=NAVY,
              spaceBefore=10, spaceAfter=4)
    S_LEAD = st("lead", fontName=_FONT_BOLD, fontSize=10.5, leading=16,
                textColor=colors.HexColor("#123a6b"), backColor=colors.HexColor("#f2f6fb"),
                borderPadding=(5, 7, 5, 7), spaceAfter=4)
    S_H3 = st("h3", fontName=_FONT_BOLD, fontSize=10.5, leading=15, textColor=colors.HexColor("#123a6b"),
              spaceBefore=6, spaceAfter=2)
    S_BODY = st("body")
    S_SMALL = st("small", fontSize=8.5, leading=12.5, textColor=MUTED)
    S_CELL = st("cell", fontSize=8, leading=11.5)
    S_CELL_H = st("cellh", fontName=_FONT_BOLD, fontSize=8, leading=11.5, textColor=colors.white)

    def P(text: Any, style: ParagraphStyle = S_BODY) -> Paragraph:
        return Paragraph(_xml(text), style)

    def Tbl(headers: list, rows: list[list]) -> Table:
        data = [[Paragraph(_xml(h), S_CELL_H) for h in headers]] if headers else []
        for row in rows:
            data.append([Paragraph(_xml(c), S_CELL) for c in row])
        if not data:
            data = [[Paragraph("暂无数据", S_CELL)]]
        avail = 180 * mm
        ncol = max(1, len(data[0]))
        t = Table(data, colWidths=[avail / ncol] * ncol, repeatRows=1 if headers else 0)
        t.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), NAVY),
            ("GRID", (0, 0), (-1, -1), 0.5, GRID),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("TOPPADDING", (0, 0), (-1, -1), 3),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
            ("LEFTPADDING", (0, 0), (-1, -1), 4),
            ("RIGHTPADDING", (0, 0), (-1, -1), 4),
        ]))
        return t

    tier = r.get("tier") or ("pro" if r.get("plan") == "pro" else "basic")
    is_pro = tier == "pro"
    is_free = tier == "free"
    meta = r.get("report_meta", {}) or {}
    subject = r.get("subject", {}) or {}
    controller = r.get("controller", {}) or {}
    sc = r.get("scorecard", {}) or {}
    decision = r.get("decision", {}) or {}
    repay = r.get("repay_estimate", {}) or {}
    lawyer = r.get("lawyer_contact", {}) or {}

    story: list = []
    sec_no = 0

    def sec(title: str, lead: str) -> None:
        nonlocal sec_no
        sec_no += 1
        num = _CN_NUM[sec_no - 1] if sec_no <= 10 else str(sec_no)
        story.append(Paragraph(f"{num}、{_xml(title)}", S_H2))
        story.append(Paragraph(_xml(lead), S_LEAD))

    # ── 报告头 ──
    brand_display = meta.get("brand_display") or meta.get("brand") or "示例律师事务所 · 执行宝"
    story.append(P(brand_display, S_BRAND))
    story.append(P(meta.get("title", "企业执行风险与财产尽调报告"), S_TITLE))
    if meta.get("subtitle"):
        story.append(P(meta["subtitle"], S_META))
    story.append(P(f"报告编号:{meta.get('report_no')} · 报告日期:{meta.get('report_date')} · 服务档位:{r.get('plan_name')}", S_META))
    story.append(P(f"查询主体:{meta.get('subject_name', subject.get('current_name'))}(USCC:{meta.get('credit_code')})", S_META))
    if meta.get("source_note"):
        story.append(P(meta["source_note"], S_META))
    story.append(Spacer(1, 4 * mm))

    # ── 一、企业画像 ──
    if is_free:
        sec("企业基本信息", "这家公司是谁的、还在不在")
        story.append(Tbl(["名称", "登记状态", "法定代表人", "注册资本", "成立日期"],
                         [[subject.get("current_name"), subject.get("status"),
                           subject.get("legal_representative"),
                           subject.get("registered_capital"), subject.get("established")]]))
    else:
        sec("企业画像", "这家公司是谁的、还有没有钱")
        story.append(Tbl(["名称", "登记状态", "法定代表人", "注册资本(认缴)", "实缴资本", "成立日期"],
                         [[subject.get("current_name"), subject.get("status"), subject.get("legal_representative"),
                           subject.get("registered_capital"), subject.get("paid_in_capital"), subject.get("established")]]))
        story.append(P(f"实际控制人:{controller.get('name')}(直接持股 {controller.get('direct_holding')},表决权 {controller.get('voting_rights')})"))
        holders = r.get("shareholders") or []
        if holders:
            story.append(P("股东出资表(追责线索)", S_H3))
            unpaid = {u.get("name"): u for u in (r.get("unpaid_shareholders") or [])}
            rows = []
            for s in holders:
                u = unpaid.get(s.get("name"))
                note = (f"未实缴{u['gap_wan']:g}万元,可追加为被执行人" if u else "—")
                rows.append([s.get("name"), s.get("holding"), s.get("subscribed"), s.get("paid_in"), note])
            story.append(Tbl(["股东", "持股", "认缴", "实缴", "追责线索"], rows))
        invests = r.get("investments") or []
        if invests:
            story.append(P(f"对外投资与关联企业(共 {len(invests)} 家)", S_H3))
            story.append(Tbl(["企业名称", "持股", "认缴", "实缴", "状态", "执行价值"],
                             [[x.get("name"), x.get("holding"), x.get("subscribed"),
                               x.get("paid_in"), x.get("status"), x.get("value_tag")] for x in invests]))

    # ── 二、执行风险全景 ──
    sec("执行风险全景", "这家公司身上背着多少官司、欠多少钱")
    risk_secs = r.get("risk_sections") or []
    story.append(Tbl(["风险类别", "命中条数"],
                     [[s.get("name"), f"{s.get('count', 0)} 条"] for s in risk_secs]))
    if not is_free:
        for s in risk_secs:
            items = s.get("items") or []
            if not items:
                continue
            fields = s.get("fields", [])
            story.append(P(f"{s.get('name')}(共 {len(items)} 条)", S_H3))
            story.append(Tbl(s.get("headers", []),
                             [[it.get(f, "—") for f in fields] for it in items if isinstance(it, dict)]))
    else:
        story.append(P("升级付费版可查看 7 类风险全部明细(案号/法院/金额/状态)。", S_SMALL))

    # ── 三、股东个人穿透(pro) ──
    if is_pro:
        sec("股东个人穿透分析", "老板个人身上有没有案子,能不能追加他个人还钱")
        pierce = r.get("shareholder_pierce")
        if pierce:
            for c in pierce:
                cnt = c.get("counts", {}) or {}
                st_label = {"success": "已检索", "partial": "部分检索成功",
                            "not_queried": "本次未检索(需律师调取)",
                            "failed": "公开通道暂未检索到记录(不等于无风险)"}.get(c.get("pierce_status"), "未查询")
                story.append(P(f"{c.get('name')} · 持股 {c.get('holding')} · 认缴 {c.get('subscribed')} / 实缴 {c.get('paid_in')}", S_H3))
                story.append(P(f"个人公开风险命中:被执行 {cnt.get('exec', 0)} 条 · 失信 {cnt.get('shixin', 0)} 条 · 限高 {cnt.get('limit_high', 0)} 条({st_label})"))
                recs = c.get("records") or []
                if recs:
                    story.append(Tbl(["类型", "案号", "法院", "金额(元)", "状态"],
                                     [[x.get("type"), x.get("case_no"), x.get("court"), x.get("amount"), x.get("status")] for x in recs]))
                gap = c.get("gap_wan")
                if gap:
                    story.append(P(f"追加可行性:认缴未实缴 {gap:g} 万元,可评估追加为被执行人。"))
                story.append(P(f"有没有继续执行必要:{c.get('analysis')}"))
        else:
            story.append(P("股东个人穿透需律师调取。本主体未做股东个人风险快照;股东个人被执行/失信/限高信息需律师通过法院通道或授权接口调取。"))

    # ── 四、财产线索挖掘(pro) ──
    if is_pro:
        sec("财产线索挖掘", "从哪几处能把钱追回来")
        for g in (r.get("asset_clue_groups") or []):
            story.append(P(f"{g.get('group')} — {g.get('desc')}", S_H3))
            story.append(Tbl(["线索", "等级", "类别", "说明", "核查路径"],
                             [[c.get("name"), c.get("rank"), c.get("category"), c.get("note"), c.get("verify_path")]
                              for c in g.get("clues", [])]))

    # ── 五、拒执罪可行性分析(pro) ──
    if is_pro:
        sec("拒执罪可行性分析", "能不能用刑事手段倒逼对方还钱")
        story.append(P("构成要件对照表(刑法第313条)", S_H3))
        story.append(Tbl(["要件", "对照结论", "本案证据项", "待补强"],
                         [[e.get("element"), e.get("status"),
                           "；".join(e.get("evidence", [])) or "—",
                           "；".join(e.get("to_verify", [])) or "—"]
                          for e in (r.get("crime_elements") or [])]))
        story.append(P("罪名矩阵", S_H3))
        story.append(Tbl(["方向", "信号", "命中", "要点"],
                         [[c.get("name"), c.get("signal"), c.get("hits"), c.get("basis")]
                          for c in (r.get("crime_matrix") or [])]))
        story.append(P("本表为法律预评估,不等同于认定构成犯罪;是否移送由律师结合完整证据决定。", S_SMALL))

    # ── 六、类案参考 ──
    refs = r.get("case_refs") or []
    if refs:
        sec("类案参考", "类似的案子法院怎么判、律师怎么帮你打")
        for c in refs:
            story.append(P(c.get("display_title") or c.get("title"), S_H3))
            story.append(P(f"案号:{c.get('case_no') or '(无案号)'} · 法院:{c.get('court')} · 类型:{c.get('case_type')} · 评级:{c.get('rating')} · 判决日期:{c.get('judgment_date') or '—'}", S_META))
            d = c.get("detail") or {}
            if d.get("holding"):
                story.append(P(f"核心情形:{d.get('core_situation', '')[:180]}"))
                story.append(P(f"裁判要旨:{d.get('holding', '')[:180]}"))
                story.append(P(f"律师可借鉴点:{d.get('lawyer_points', '')[:150]}"))
            else:
                story.append(P(f"案情摘要:{c.get('summary', '')}"))
            story.append(Spacer(1, 1.5 * mm))
        story.append(P("类案来自 317 条真实案例库与标杆案例集,仅供参考,正式使用前请核实案号与裁判文书原文。", S_SMALL))

    # ── 七、法条依据(basic/pro) ──
    if not is_free:
        sec("法条依据", "追钱的法律依据,条条可查")
        story.append(Tbl(["法规名称", "条文主旨", "与本案的适用点"],
                         [[s.get("name"), s.get("gist"), s.get("application")]
                          for s in (r.get("legal_statutes") or [])]))
        story.append(P(r.get("statutes_note", "法条由律师团队整理,仅供参考,以官方文本为准。"), S_SMALL))

    # ── 八、结论与策略建议 ──
    if is_free:
        sec("一句话结论", "综合判断:这钱值不值得追")
        story.append(P(f"执行风险评分:{sc.get('total')} 分 · 档位:{sc.get('grade')}", S_H3))
        story.append(P(f"一句话结论({decision.get('level')}):{decision.get('advice')}"))
        first = (r.get("p0_actions") or [""])[0]
        story.append(P(f"建议:{_strip_no(first)}"))
    else:
        sec("结论与策略建议", "综合判断:这钱值不值得追、怎么追")
        story.append(P(f"执行风险评分:{sc.get('total')} 分 · 档位:{sc.get('grade')}", S_H3))
        dims = sc.get("dimensions", [])
        if dims:
            story.append(Tbl(["维度", "得分", "满分", "说明"],
                             [[d.get("name"), d.get("score"), d.get("max"), d.get("comment")] for d in dims]))
        story.append(P(f"决策建议({decision.get('level')}):{decision.get('advice')}"))
        for n in decision.get("rule_notes", []):
            story.append(P(f"· {n}", S_SMALL))
        scenarios = repay.get("scenarios", [])
        if scenarios:
            story.append(P("回款可能性三档预估", S_H3))
            for sp in scenarios:
                story.append(P(f"{sp.get('label')}情形 · 回款可能性:{sp.get('level')}", S_BODY))
                story.append(P(f"{sp.get('basis')} 触发条件:{'、'.join(sp.get('conditions', []))}", S_SMALL))
            if repay.get("rules_note"):
                story.append(P(repay["rules_note"], S_SMALL))
        p0 = r.get("p0_actions", [])
        if p0:
            story.append(P("P0 立即行动(T+0~1月)", S_H3))
            for i, a in enumerate(p0, 1):
                story.append(P(f"{i}. {_strip_no(a)}"))
        roadmap = r.get("roadmap", {}) or {}
        for key in ("t0", "t7", "t30"):
            segd = roadmap.get(key) or {}
            items = segd.get("items") or []
            if items:
                story.append(P(segd.get("label"), S_H3))
                for i, a in enumerate(items, 1):
                    story.append(P(f"{i}. {_strip_no(a)}"))
        if r.get("next_actions"):
            story.append(P("继续执行行动清单(完整)", S_H3))
            for i, a in enumerate(r["next_actions"], 1):
                story.append(P(f"{i}. {_strip_no(a)}"))
        if r.get("case_analysis"):
            story.append(P("案件四维分析", S_H3))
            for x in r["case_analysis"]:
                story.append(P(x.get("title"), S_BODY))
                for para in str(x.get("body", "")).split("\n"):
                    if para.strip():
                        story.append(P(para.strip(), S_SMALL))

    # ── 九、律师服务与免责声明 ──
    sec("律师服务与免责声明", "谁来帮你追钱,以及本报告的边界")
    story.append(P(f"{lawyer.get('name', '示例律师')} 律师 · {lawyer.get('firm', '示例律师事务所')}", S_H3))
    story.append(P(f"电话/微信:{lawyer.get('phone', '13800000000')}(微信号 {lawyer.get('wechat', 'your_wechat_id')})"))
    story.append(P(f"服务边界:{lawyer.get('service_scope', '执行案件 / 拒执罪 / 财产线索分析')}"))
    story.append(Spacer(1, 2 * mm))
    story.append(P("免责声明", S_H3))
    story.append(P(r.get("disclaimer", "")))
    if r.get("statutes_note"):
        story.append(P(r["statutes_note"], S_SMALL))
    story.append(P("数据来源声明:本报告企业事实全部来自企业公开信息快照(见各节信源标注),股东个人数据仅来自公开查询通道真调快照,类案来自 317 条真实案例库与标杆案例集,法条来自律师团队编纂库;不构成正式法律意见,不承诺执行回款。", S_SMALL))
    for x in (r.get("limitations") or []):
        story.append(P(f"· {x}", S_SMALL))

    buf = BytesIO()
    doc = SimpleDocTemplate(
        buf, pagesize=A4,
        leftMargin=15 * mm, rightMargin=15 * mm, topMargin=16 * mm, bottomMargin=16 * mm,
        title=_s(meta.get("title", "执行宝尽调报告")),
        author=brand_display,
    )
    doc.build(story)
    return buf.getvalue()


def pdf_filename(subject_name: str, date_str: Optional[str] = None) -> str:
    """执行宝尽调报告_主体名_日期.pdf(清理文件系统非法字符)"""
    clean = re.sub(r'[\\/:*?"<>|\s]+', "", subject_name or "主体")
    return f"执行宝尽调报告_{clean}_{date_str or datetime.date.today().isoformat()}.pdf"
