# -*- coding: utf-8 -*-
"""v1.0.0 报告打印模板(服务端渲染) — demo download / case download 共用

v1.0.0 结构重排(R1,用户严令"策略建议放后面,先放企业信息"):
报告头 → 一、企业画像 → 二、执行风险全景 → 三、股东个人穿透(pro)
→ 四、财产线索挖掘(pro) → 五、拒执罪可行性分析(pro) → 六、类案参考
→ 七、法条依据 → 八、结论与策略建议 → 九、律师服务与免责声明
每节顶部一行"大字导语"(加粗 16px+,金色左边框),一句人话说清这一节说明什么。

R2:next_actions 条目自带编号与模板 <ol> 重复 → 渲染前剥掉条目前置编号。
R4:类案卡片式 — 核心情形/裁判要旨/律师可借鉴点;无详情标注信源。
R9 四档门控:free 极简 / basic 五节 / pro 九节,长度递增。
"""
from __future__ import annotations

import re
from html import escape as _esc
from typing import Any

_CN_NUM = "一二三四五六七八九十"


def esc(x: Any) -> str:
    return _esc(str(x if x is not None else "—"))


def _strip_no(x: Any) -> str:
    """R2:剥掉条目前置编号 '1. ' / '2、',避免与 <ol> 编号叠加成 '1. 1.'"""
    return re.sub(r"^\s*\d+\s*[.、．]\s*", "", str(x if x is not None else ""))


def _lis(items: list) -> str:
    return "".join(f"<li>{esc(_strip_no(x))}</li>" for x in items)


def _table(headers: list, rows: list[list]) -> str:
    head = "".join(f"<th>{esc(h)}</th>" for h in headers)
    body = "".join("<tr>" + "".join(f"<td>{esc(c)}</td>" for c in r) + "</tr>" for r in rows)
    return f"<table><tr>{head}</tr>{body or '<tr><td colspan=9>暂无数据</td></tr>'}</table>"


def _sec(title: str, lead: str, inner: str, num: int) -> str:
    """节容器:序号 + 标题 + 大字导语"""
    return f"""
    <h2><span class="sec-no">{_CN_NUM[num-1]}</span>{esc(title)}</h2>
    <div class="sec-lead">{esc(lead)}</div>
    {inner}"""


def render_report_html(r: dict) -> str:
    """按报告 JSON(与 /api/report/demo 同结构)渲染完整打印页"""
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

    # ── 报告头 ──
    header_html = f"""
    <div class="letterhead">
      <div class="brand">{esc(meta.get('brand_display') or meta.get('brand', '示例律师事务所 · 执行宝'))}</div>
      <h1>{esc(meta.get('title', '企业执行风险与财产尽调报告'))}</h1>
      {('<div class="meta-line">' + esc(meta.get('subtitle')) + '</div>') if meta.get('subtitle') else ''}
      <div class="meta-line">报告编号:{esc(meta.get('report_no'))} · 报告日期:{esc(meta.get('report_date'))} · 服务档位:{esc(r.get('plan_name'))}</div>
      <div class="meta-line">查询主体:<b>{esc(meta.get('subject_name', subject.get('current_name')))}</b>(USCC:{esc(meta.get('credit_code'))})</div>
      <div class="meta-line src">{esc(meta.get('source_note'))}</div>
    </div>"""

    sections: list[tuple[str, str, str]] = []  # (标题, 导语, 内容)

    # ── 企业画像(free 极简版) ──
    if is_free:
        brief = _table(["名称", "登记状态", "法定代表人", "注册资本", "成立日期"],
                       [[subject.get("current_name"), subject.get("status"),
                         subject.get("legal_representative"),
                         subject.get("registered_capital"), subject.get("established")]])
        sections.append(("企业基本信息", "这家公司是谁的、还在不在", brief))
    else:
        holder_rows = []
        unpaid = {u.get("name"): u for u in (r.get("unpaid_shareholders") or [])}
        for s in (r.get("shareholders") or []):
            u = unpaid.get(s.get("name"))
            note = (f"认缴{esc(s.get('subscribed'))}实缴{esc(s.get('paid_in'))} → 未实缴{u['gap_wan']:g}万元,可申请追加为被执行人"
                    if u else "—")
            holder_rows.append([s.get("name"), s.get("holding"), s.get("subscribed"), s.get("paid_in"), note])
        invest_rows = [[x.get("name"), x.get("holding"), x.get("subscribed"), x.get("paid_in"), x.get("status"), x.get("value_tag")]
                       for x in (r.get("investments") or [])]
        inner = (
            _table(['名称', '登记状态', '法定代表人', '注册资本(认缴)', '实缴资本', '成立日期'],
                   [[subject.get('current_name'), subject.get('status'), subject.get('legal_representative'),
                     subject.get('registered_capital'), subject.get('paid_in_capital'), subject.get('established')]])
            + f"<p>实际控制人:<b>{esc(controller.get('name'))}</b>(直接持股 {esc(controller.get('direct_holding'))},表决权 {esc(controller.get('voting_rights'))})</p>"
            + "<h3>股东出资表(追责线索)</h3>"
            + _table(['股东', '持股', '认缴', '实缴', '追责线索'], holder_rows)
            + (('<h3>对外投资与关联企业(共 %d 家)</h3>' % len(invest_rows)
                + _table(['企业名称', '持股', '认缴', '实缴', '状态', '执行价值'], invest_rows))
               if invest_rows else '<p class="muted">对外投资:无(快照口径)</p>')
            + f"<p class='muted'>{esc(meta.get('source_note'))}</p>")
        sections.append(("企业画像", "这家公司是谁的、还有没有钱", inner))

    # ── 执行风险全景 ──
    risk_secs = r.get("risk_sections") or []
    cards = "".join(
        f"<div class='risk-card{' hit' if s.get('count') else ''}'><div class='rc-num'>{esc(s.get('count', 0))}</div><div class='rc-name'>{esc(s.get('name'))}</div></div>"
        for s in risk_secs)
    detail_html = ""
    if not is_free:
        for s in risk_secs:
            items = s.get("items") or []
            if not items:
                continue
            rows = [[it.get(f, "—") for f in s.get("fields", [])] for it in items if isinstance(it, dict)]
            detail_html += f"<h3 id='{esc(s.get('anchor'))}'>{esc(s.get('name'))}(共 {len(items)} 条)</h3>{_table(s.get('headers', []), rows)}"
    risk_inner = (f"<div class='risk-cards'>{cards}</div>" + detail_html
                  + ('' if not is_free else '<p class="muted">升级付费版可查看 7 类风险全部明细(案号/法院/金额/状态)。</p>')
                  + f"<p class='muted'>每条记录均带 source_ref 快照凭证编号;{esc(meta.get('source_note'))}</p>")
    sections.append(("执行风险全景", "这家公司身上背着多少官司、欠多少钱", risk_inner))

    # ── 股东个人穿透(pro) ──
    if is_pro:
        pierce = r.get("shareholder_pierce")
        if pierce:
            cards_html = ""
            for c in pierce:
                cnt = c.get("counts", {}) or {}
                st_label = {"success": "✅ 已检索", "partial": "⚠️ 部分检索成功", "not_queried": "本次未检索(需律师调取)", "failed": "公开通道暂未检索到记录(不等于无风险)"}.get(c.get("pierce_status"), "未查询")
                rec_rows = [[x.get("type"), x.get("case_no"), x.get("court"), x.get("amount"), x.get("status")]
                            for x in (c.get("records") or [])]
                gap = c.get("gap_wan")
                gap_html = (f"<p><b>追加可行性:</b>认缴未实缴 <b class='gap-num'>{gap:g}</b> 万元,可评估在执行程序中追加为被执行人,在未实缴范围内承担责任。</p>"
                            if gap else "<p><b>追加可行性:</b>认缴已足额实缴,追加路径暂不具备。</p>")
                cards_html += f"""
      <div class="pierce-card">
        <div class="pc-head"><b>{esc(c.get('name'))}</b> · 持股 {esc(c.get('holding'))} · 认缴 {esc(c.get('subscribed'))} / 实缴 {esc(c.get('paid_in'))}</div>
        <p>个人公开风险命中:被执行 <b>{cnt.get('exec', 0)}</b> 条 · 失信 <b>{cnt.get('shixin', 0)}</b> 条 · 限高 <b>{cnt.get('limit_high', 0)}</b> 条({esc(st_label)})</p>
        {(_table(['类型', '案号', '法院', '金额(元)', '状态'], rec_rows)) if rec_rows else ''}
        {gap_html}
        <p><b>有没有继续执行必要:</b>{esc(c.get('analysis'))}</p>
        <p class="muted">查询时间:{esc(c.get('queried_at') or '—')} · 信源:{esc(c.get('source_ref') or '公开查询通道快照')}</p>
      </div>"""
            pierce_inner = cards_html + "<p class='muted'>个人案件数据仅来自公开查询通道真调快照;查不到不等于无风险,最终以律师法院通道核验为准。</p>"
        else:
            pierce_inner = "<div class='block'><b>股东个人穿透需律师调取。</b>本主体未做股东个人风险快照;股东个人被执行/失信/限高信息需律师通过法院通道或授权接口调取。</div>"
        sections.append(("股东个人穿透分析", "老板个人身上有没有案子,能不能追加他个人还钱", pierce_inner))

    # ── 财产线索挖掘(pro) ──
    if is_pro:
        groups_html = ""
        for g in (r.get("asset_clue_groups") or []):
            rows = [[c.get("name"), c.get("rank"), c.get("category"), c.get("note"), c.get("verify_path")]
                    for c in g.get("clues", [])]
            groups_html += f"<h3>{esc(g.get('group'))}</h3><p class='muted'>{esc(g.get('desc'))}</p>{_table(['线索', '等级', '类别', '说明', '核查路径'], rows)}"
        sections.append(("财产线索挖掘", "从哪几处能把钱追回来",
                         groups_html + f"<p class='muted'>线索分级与核查路径为规则化推导;{esc(meta.get('source_note'))}</p>"))

    # ── 拒执罪可行性分析(pro) ──
    if is_pro:
        el_rows = [[e.get("element"), e.get("status"),
                    "；".join(e.get("evidence", [])) or "—",
                    "；".join(e.get("to_verify", [])) or "—"]
                   for e in (r.get("crime_elements") or [])]
        matrix_rows = [[c.get("name"), c.get("signal"), c.get("hits"), c.get("basis")]
                       for c in (r.get("crime_matrix") or [])]
        crime_inner = ("<h3>构成要件对照表(刑法第313条)</h3>"
                       + _table(['要件', '对照结论', '本案证据项', '待补强'], el_rows)
                       + "<h3>罪名矩阵</h3>"
                       + _table(['方向', '信号', '命中', '要点'], matrix_rows)
                       + "<p class='muted'>本表为法律预评估,不等同于认定构成犯罪;是否移送由律师结合完整证据决定。</p>")
        sections.append(("拒执罪可行性分析", "能不能用刑事手段倒逼对方还钱", crime_inner))

    # ── 类案参考(basic 3 / pro 8) ──
    refs = r.get("case_refs") or []
    if refs:
        ref_cards = ""
        for c in refs:
            head = (f"<div class='ct'>{esc(c.get('display_title') or c.get('title'))}</div>"
                    f"<div class='cm'>案号:{esc(c.get('case_no') or '(无案号)')} · 法院:{esc(c.get('court'))} · 类型:{esc(c.get('case_type'))}"
                    f" · 评级:{esc(c.get('rating'))} · 判决日期:{esc(c.get('judgment_date') or '—')}</div>")
            d = c.get("detail") or {}
            if d.get("holding"):
                body = (f"<p><b>核心情形:</b>{esc(d.get('core_situation', '')[:180])}</p>"
                        f"<p><b>裁判要旨:</b>{esc(d.get('holding', '')[:180])}</p>"
                        f"<p><b>律师可借鉴点:</b>{esc(d.get('lawyer_points', '')[:150])}</p>"
                        f"<p class='muted'>信源:{esc(d.get('source', '标杆案例集'))}</p>")
            else:
                body = (f"<p><b>案情摘要:</b>{esc(c.get('summary', ''))}</p>"
                        "<p class='muted'>信源:案例库标题摘要;全文可经元典/裁判文书网按标题检索。</p>")
            ref_cards += f"<div class='case-item'>{head}{body}</div>"
        cases_inner = (ref_cards
                       + "<p class='muted'>匹配规则:同省份+3 / 终本同类+2 / 拒执罪+2 / 追加当事人+2 / 最高法评级+1 / 标杆案例集全文详情+2。类案来自 317 条真实案例库与标杆案例集,仅供参考,正式使用前请核实案号与裁判文书原文。</p>")
        sections.append(("类案参考", "类似的案子法院怎么判、律师怎么帮你打", cases_inner))

    # ── 法条依据(basic/pro) ──
    if not is_free:
        st_rows = [[s.get("name"), s.get("gist"), s.get("application")] for s in (r.get("legal_statutes") or [])]
        statutes_inner = (_table(['法规名称', '条文主旨', '与本案的适用点'], st_rows)
                          + f"<p class='muted'>{esc(r.get('statutes_note', '法条由律师团队整理,仅供参考,以官方文本为准。'))}</p>")
        sections.append(("法条依据", "追钱的法律依据,条条可查", statutes_inner))

    # ── 结论与策略建议 ──
    if is_free:
        first_action = (r.get("p0_actions") or [""])[0]
        conclusion_inner = (
            f"<div class='score-line'>执行风险评分:<b class='score-big'>{esc(sc.get('total'))} 分</b> · 档位:<b>{esc(sc.get('grade'))}</b></div>"
            f"<div class='decision'><b>一句话结论({esc(decision.get('level'))}):</b>{esc(decision.get('advice'))}</div>"
            f"<p class='muted'>建议:{esc(_strip_no(first_action))}</p>")
        sections.append(("一句话结论", "综合判断:这钱值不值得追", conclusion_inner))
    else:
        dims = _table(["维度", "得分", "满分", "说明"],
                      [[d.get("name"), d.get("score"), d.get("max"), d.get("comment")] for d in sc.get("dimensions", [])])
        repay_rows = "".join(
            f"<div class='repay-item'><b>{esc(s.get('label'))}情形 · 回款可能性:{esc(s.get('level'))}</b>"
            f"<p>{esc(s.get('basis'))}</p><p class='muted'>触发条件:{esc('、'.join(s.get('conditions', [])))}</p></div>"
            for s in repay.get("scenarios", []))
        analysis_html = "".join(
            f"<div class='block'><h3>{esc(x.get('title'))}</h3><p style='white-space:pre-line'>{esc(x.get('body'))}</p></div>"
            for x in (r.get("case_analysis") or []))
        roadmap = r.get("roadmap", {}) or {}
        roadmap_html = ""
        for key in ("t0", "t7", "t30"):
            seg = roadmap.get(key) or {}
            items = seg.get("items") or []
            if items:
                roadmap_html += f"<h3>{esc(seg.get('label'))}</h3><ol>{_lis(items)}</ol>"
        full_actions = ""
        if r.get("next_actions"):
            full_actions = f"<h3>继续执行行动清单(完整)</h3><ol>{_lis(r.get('next_actions'))}</ol>"
        conclusion_inner = (
            f"<div class='score-line'>执行风险评分:<b class='score-big'>{esc(sc.get('total'))} 分</b> · 档位:<b>{esc(sc.get('grade'))}</b></div>"
            + dims
            + f"<div class='decision'><b>决策建议({esc(decision.get('level'))}):</b>{esc(decision.get('advice'))}</div>"
            + "".join(f"<p class='muted'>· {esc(n)}</p>" for n in decision.get("rule_notes", []))
            + f"<h3>回款可能性三档预估</h3>{repay_rows}<p class='muted'>{esc(repay.get('rules_note', ''))}</p>"
            + f"<h3>P0 立即行动(T+0~1月)</h3><ol>{_lis(r.get('p0_actions', []))}</ol>"
            + f"<h3>行动路线图(T+0 / T+7 / T+30)</h3>{roadmap_html}{full_actions}"
            + f"<h3>案件四维分析</h3>{analysis_html}")
        sections.append(("结论与策略建议", "综合判断:这钱值不值得追、怎么追", conclusion_inner))

    # ── 升级引导(free/basic) ──
    upgrade_html = ""
    if r.get("upgrade_teaser"):
        upgrade_html = f"""
    <div class="upgrade-box"><b>升级解锁完整报告</b><p>{esc(r.get('upgrade_teaser'))}</p></div>"""

    # ── 律师服务与免责声明 ──
    limitations_html = "".join(f"<li>{esc(x)}</li>" for x in (r.get("limitations") or []))
    lawyer_inner = f"""
    <div class="lawyer-card">
      <b>{esc(lawyer.get('name', '示例律师'))} 律师</b> · {esc(lawyer.get('firm', '示例律师事务所'))}<br>
      电话/微信:<b>{esc(lawyer.get('phone', '13800000000'))}</b>(微信号 {esc(lawyer.get('wechat', 'your_wechat_id'))})<br>
      服务边界:{esc(lawyer.get('service_scope', '执行案件 / 拒执罪 / 财产线索分析'))} · 预约入口:报告页「预约律师线上解读」<br>
      <img src="{esc(lawyer.get('qr_url') or '/static/assets/wechat-qr.jpg')}" alt="律师微信二维码" style="width:120px;height:120px;object-fit:contain;margin-top:8px;background:#fff;border-radius:6px">
    </div>
    <div class="warnbox"><b>免责声明</b>
      <p>{esc(r.get('disclaimer', ''))}</p>
      <p>{esc(r.get('statutes_note', ''))}</p>
      <p>数据来源声明:本报告企业事实全部来自企业公开信息快照(见各节信源标注),股东个人数据仅来自公开查询通道真调快照,类案来自 317 条真实案例库与标杆案例集,法条来自律师团队编纂库;不构成正式法律意见,不承诺执行回款。</p>
      <ul>{limitations_html}</ul>
    </div>"""
    sections.append(("律师服务与免责声明", "谁来帮你追钱,以及本报告的边界", lawyer_inner))

    body = header_html + "".join(
        _sec(title, lead, inner, i + 1) for i, (title, lead, inner) in enumerate(sections[:9])
    )
    # 升级引导插在结论后、律师服务前
    # (sections 已按序拼接,upgrade 单独插在倒数第一节前)
    if upgrade_html:
        parts = body.rsplit('<h2><span class="sec-no">', 1)
        if len(parts) == 2:
            body = parts[0] + upgrade_html + '<h2><span class="sec-no">' + parts[1]
        else:
            body += upgrade_html

    return f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{esc(meta.get('title', '执行宝尽调报告'))} · {esc(meta.get('subject_name', ''))}</title>
<style>
*{{box-sizing:border-box}}
body{{font-family:"Microsoft YaHei","PingFang SC",serif;max-width:880px;margin:32px auto;padding:0 16px;line-height:1.75;color:#1a2332;font-size:14px}}
.letterhead{{border-bottom:3px double #b8933a;padding-bottom:14px;margin-bottom:18px}}
.brand{{color:#0b2f5b;font-weight:700;letter-spacing:1px;font-size:15px}}
h1{{color:#0b2f5b;font-size:24px;margin:8px 0}}
h2{{color:#0b2f5b;font-size:19px;border-left:5px solid #b8933a;padding-left:10px;margin-top:26px}}
h3{{color:#123a6b;font-size:15px;margin:14px 0 6px}}
.sec-no{{display:inline-block;background:#0b2f5b;color:#f3d98b;border-radius:4px;padding:1px 9px;margin-right:8px;font-size:15px}}
.sec-lead{{font-size:16px;font-weight:800;color:#123a6b;background:#f2f6fb;border-left:6px solid #b8933a;padding:9px 14px;margin:10px 0 12px;border-radius:0 6px 6px 0}}
.meta-line{{font-size:13px;color:#42536a}}
.meta-line.src{{color:#8a6d2f}}
table{{width:100%;border-collapse:collapse;margin:8px 0;font-size:12.5px}}
th{{background:#0b2f5b;color:#fff;padding:7px;border:1px solid #0b2f5b;text-align:left}}
td{{padding:7px;border:1px solid #c8d2de}}
tr:nth-child(even) td{{background:#f4f7fb}}
.score-line{{font-size:16px;margin:10px 0}}
.score-big{{color:#b8933a;font-size:22px}}
.decision{{background:#eef4fb;border-left:4px solid #0b2f5b;padding:10px 14px;margin:10px 0}}
.repay-item{{background:#faf7ee;border-left:3px solid #b8933a;padding:8px 12px;margin:8px 0}}
.repay-item p{{margin:4px 0}}
.risk-cards{{display:flex;flex-wrap:wrap;gap:8px;margin:10px 0}}
.risk-card{{border:1px solid #c8d2de;border-radius:8px;padding:10px 14px;text-align:center;min-width:88px;background:#f8fafc}}
.risk-card.hit{{border-color:#b8933a;background:#fdf6e3}}
.rc-num{{font-size:22px;font-weight:800;color:#0b2f5b}}
.rc-name{{font-size:12px;color:#42536a}}
.block{{background:#f7fafc;border-left:3px solid #0b2f5b;padding:10px 14px;margin:10px 0}}
.pierce-card{{border:1px solid #dbe3ee;border-top:4px solid #b8933a;border-radius:8px;padding:14px 16px;margin:12px 0;background:#fbfcfe}}
.pierce-card .pc-head{{font-size:15px;color:#0b2f5b;margin-bottom:6px}}
.gap-num{{color:#b45309;font-size:16px}}
.case-item{{background:#f8fafc;border-left:3px solid #b8933a;padding:11px 14px;margin:10px 0;border-radius:0 8px 8px 0;font-size:13px}}
.case-item .ct{{font-weight:700;color:#0b2f5b;font-size:14px}}
.case-item .cm{{font-size:11.5px;color:#637486;margin:3px 0 6px}}
.case-item p{{margin:5px 0}}
.lawyer-card{{background:#0b2f5b;color:#fff;padding:14px 18px;border-radius:8px;line-height:2}}
.lawyer-card b{{color:#f3d98b}}
.warnbox{{background:#fff5df;padding:14px;margin:14px 0;border:1px solid #e8d9b0;font-size:13px}}
.upgrade-box{{border:2px dashed #b8933a;background:#fdf9ec;padding:14px 18px;margin:16px 0;border-radius:8px}}
.muted{{font-size:12px;color:#637486}}
@media(max-width:480px){{body{{margin:14px auto;font-size:13px;line-height:1.65}}table{{display:block;overflow-x:auto;font-size:12px}}h1{{font-size:20px}}.sec-lead{{font-size:15px}}}}
@media print{{.noprint{{display:none}}body{{margin:0}}}}
</style></head><body>
<button class="noprint" onclick="window.print()" style="padding:10px 22px;background:#0b2f5b;color:#fff;border:none;border-radius:6px;font-size:14px;cursor:pointer">打印 / 另存PDF</button>
{body}
</body></html>"""
