# -*- coding: utf-8 -*-
"""
执行宝 · 报告路由(内测版 v0.7.40 · 真实当事人 demo 报告路由)

v0.3 改动(基于 v0.2.2):
- snapshot_for 加 try/except,JSON 损坏/编码错时返回 None 而非 500
- 把"执行记录"也归入 risk_counts(归一化 7 类,口径 6 + 9 + 11 + 5 + 9 + 2 + 1)
- 案件分析【】改用全角,前端不依赖 split
- 行动清单全部条件式 + 律师补充声明
- 案件状态 / 标的物 等敏感字段全角化,降低误识别
- download 接口修复 7 类表头与明细,不再字段名直出
"""
from __future__ import annotations

import datetime
import copy
import base64
import hashlib
import hmac
import json
import logging
import os
import time
from html import escape
from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

from case_matcher import (
    crime_matrix_triggered,
    find_unpaid_shareholders,
    has_terminal_record,
    match_cases,
)
from store import CASE_STORE, ORDER_STORE, REPORT_STORE, persist_report
from provider_gateway import ProviderGateway, validate_bound_snapshot
from report_jobs import (
    ensure_report_job,
    enqueue_report_job,
    get_report_job,
    public_job_status,
)
from store import REPORT_JOB_STORE, pii_mask
from service_entitlements import get_case_entitlements
from product_catalog import get_sku

router = APIRouter()
DATA_DIR = Path(__file__).resolve().parent / "data"
log = logging.getLogger("api_report")


def _report_with_order_product(report: dict, order_id: str | None) -> dict:
    result = copy.deepcopy(report)
    order = ORDER_STORE.get(order_id or "") or {}
    sku = str(order.get("sku") or "")
    if not sku:
        return result
    try:
        product = get_sku(sku, str(order.get("catalog_version") or "v2"))
    except KeyError:
        return result
    result.update({
        "sku": sku,
        "catalog_version": order.get("catalog_version") or "v2",
        "plan_name": product.name,
        "list_price_fen": int(order.get("list_price_fen") or product.price_fen),
        "credited_fen": int(order.get("credited_fen") or 0),
        "payable_fen": int(order.get("payable_fen") or order.get("paid_fen") or 0),
    })
    result["upgrade_teaser"] = {
        "identity_1": "再付 8 元，查看 9 元详细报告。",
        "screening_9": "升级至 49 元完整报告，同案已付金额自动抵扣。",
        "full_49": "89 元含全套报告和律师协助解读。",
        "interpret_99": "399 元含最长 2 小时诉讼策略咨询。",
        "interpret_89": "399 元含最长 2 小时诉讼策略咨询。",
        "strategy_399": None,
    }.get(sku, result.get("upgrade_teaser"))
    return result


# v1.1.0 A5:律师联系信息改读 site_config.json(无配置回落示例律师默认值)
def _site_lawyer_contact() -> dict:
    from site_config import get_config
    cfg = get_config()
    return {
        "name": cfg["lawyer_name"],
        "firm": cfg["lawyer_firm"],
        "phone": cfg["lawyer_phone"],
        "wechat": cfg["lawyer_wechat"],
        "service_scope": cfg["report_subtitle"],
        "qr_placeholder": False,
        "qr_url": cfg["qr_url"],
    }


# v0.3:snapshot_for 加 try/except,JSON 损坏/编码异常时返回 None(不抛 500)
def snapshot_for(case: dict) -> Optional[dict]:
    case_id = case.get("case_id") or case.get("clue_id") or ""
    if not case_id.startswith("DEMO"):
        snapshot = case.get("verified_company_snapshot")
        return snapshot if validate_bound_snapshot(case, snapshot) is None else None
    path = DATA_DIR / "subject_snapshot.json"
    if not path.exists():
        return None
    try:
        text = path.read_text(encoding="utf-8")
        data = json.loads(text)
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        log.error("snapshot 解析失败:%s path=%s", e, path)
        return None
    if not isinstance(data, dict):
        return None
    if case.get("credit_code") != data.get("credit_code"):
        return None
    return data


# v0.3:7 类风险统一映射(中文名 + 英文 anchor + 中文表头 + 字段顺序)
# 7 类:执行记录 / 立案 / 开庭公告 / 法院公告 / 送达公告 / 股权冻结 / 股权出质
# 注意:已移除"司法文书"独立分类,因与"立案"共用 filings 数据,展示角度同质会重复
RISK_CATEGORIES = {
    "被执行": {
        "anchor": "sec-executions",
        "source": "execution_records",
        "headers": ["案号", "执行法院", "立案/执行日期", "当事人", "涉及金额(元)", "未履行金额(元)", "当前状态", "公开信息摘要"],
        "fields": ["case_no", "court", "date", "party", "amount", "unpaid", "status", "raw_text"],
    },
    "立案": {
        "anchor": "sec-filings",
        "source": "filings",
        "headers": ["案号", "审理法院", "立案日期", "案由", "涉及主体", "涉及金额(元)", "当前状态"],
        "fields": ["case_no", "court", "date", "type", "party", "amount", "status"],
    },
    "终本概况": {
        "anchor": "sec-termination",
        "source": "termination_records",
        "headers": ["终本案件数", "涉及金额", "未履行金额", "更新时间"],
        "fields": ["count", "amount", "unpaid", "date"],
    },
    "失信": {
        "anchor": "sec-dishonest",
        "source": "dishonest_records",
        "headers": ["案号", "执行法院", "发布日期", "履行情况", "当前状态"],
        "fields": ["case_no", "court", "date", "performance", "status"],
    },
    "限高": {
        "anchor": "sec-high-spending",
        "source": "high_spending_records",
        "headers": ["案号", "执行法院", "发布日期", "被限制主体", "当前状态"],
        "fields": ["case_no", "court", "date", "party", "status"],
    },
    "动产抵押": {
        "anchor": "sec-chattel-mortgages",
        "source": "chattel_mortgages",
        "headers": ["登记编号", "抵押人", "抵押权人", "担保金额", "登记日期", "当前状态"],
        "fields": ["register_no", "mortgagor", "mortgagee", "amount", "register_date", "status"],
    },
    "开庭公告": {
        "anchor": "sec-sessions",
        "source": "court_sessions",
        "headers": ["案号", "审理法院", "开庭/听证日期", "案由", "涉及主体"],
        "fields": ["case_no", "court", "session_date", "type", "party"],
    },
    "法院公告": {
        "anchor": "sec-notices",
        "source": "court_notices",
        "headers": ["案号", "审理法院", "公告日期", "公告类型", "公开信息摘要"],
        "fields": ["case_no", "court", "publish_date", "type", "summary"],
    },
    "送达公告": {
        "anchor": "sec-service",
        "source": "service_notices",
        "headers": ["案号", "审理法院", "文书日期", "文书类型", "送达方式"],
        "fields": ["case_no", "court", "publish_date", "type", "method"],
    },
    "股权冻结": {
        "anchor": "sec-freezes",
        "source": "stock_freezes",
        "headers": ["案号", "审理法院", "冻结日期", "冻结到期", "冻结标的", "冻结金额(元)", "当前状态"],
        "fields": ["case_no", "court", "freeze_date", "expiry_date", "target", "amount", "status"],
    },
    "股权出质": {
        "anchor": "sec-pledges",
        "source": "stock_pledges",
        "headers": ["登记编号", "出质人", "质权人", "出质标的", "出质金额(元)", "登记日期", "当前状态"],
        "fields": ["pledge_no", "pledgor", "pledgee", "target", "amount", "register_date", "status"],
    },
}


def _risk_counts_v2(snap: Optional[dict]) -> dict[str, dict]:
    """v0.3:risk_counts 严格按口径,每类带 anchor/headers/fields

    即使 snap=None,仍返回 7 类全 0 的空结构,前端能渲染空表格而非空白。
    """
    def _pack(cat_name: str, items: list, queried: bool) -> dict:
        cfg = RISK_CATEGORIES[cat_name]
        present_fields: list[str] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            for field in item:
                if field not in present_fields and field not in {"subject_key", "response_sha256", "queried_at", "data_source"}:
                    present_fields.append(field)
        fields = [field for field in cfg["fields"] if field in present_fields]
        fields.extend(field for field in present_fields if field not in fields)
        if not fields:
            fields = list(cfg["fields"])
        return {
            "name": cat_name,
            "anchor": cfg["anchor"],
            "headers": [dict(zip(cfg["fields"], cfg["headers"])).get(field, field) for field in fields],
            "fields": fields,
            "count": len(items),
            "items": items,
            "retrieval_status": ("full" if items else "empty") if queried else "not_queried",
        }

    sources = snap if snap else {}
    return {
        cat_name: _pack(
            cat_name,
            sources.get(cfg["source"], []),
            cfg["source"] in sources,
        )
        for cat_name, cfg in RISK_CATEGORIES.items()
    }


def _company_identity(snap: Optional[dict], case: dict) -> tuple[str, str]:
    company = snap.get("company", {}) if snap else {}
    fields = snap.get("company_fields", {}) if snap else {}
    name = (
        company.get("current_name")
        or company.get("name")
        or fields.get("name")
        or fields.get("companyName")
        or case.get("company_name")
        or case.get("subject_name")
        or ""
    )
    credit_code = (
        company.get("credit_code")
        or company.get("creditNumber")
        or fields.get("creditNumber")
        or fields.get("credit_code")
        or case.get("credit_code")
        or ""
    )
    return str(name).strip(), str(credit_code).strip()


def _report_company(snap: Optional[dict]) -> Optional[dict]:
    """Map verified provider aliases to the report's stable company contract."""
    if not snap or not isinstance(snap.get("company"), dict):
        return None
    company = copy.deepcopy(snap["company"])
    fields = snap.get("company_fields") or {}

    def first(*keys: str) -> str:
        for source in (company, fields):
            for key in keys:
                value = source.get(key)
                if value is not None and str(value).strip():
                    return str(value).strip()
        return ""

    aliases = {
        "current_name": ("current_name", "name", "companyName"),
        "credit_code": ("credit_code", "creditNumber", "uscc"),
        "legal_representative": (
            "legal_representative", "legalRepresentative", "juridicalPerson",
            "legalPerson", "legalPersonName", "operName", "frName",
        ),
        "status": ("status", "companyStatus", "registerStatus"),
        "registered_capital": ("registered_capital", "registeredCapital", "regCapital"),
        "paid_in_capital": ("paid_in_capital", "paidInCapital"),
        "established": ("established", "establishTime", "establishedDate"),
    }
    for target, keys in aliases.items():
        value = first(*keys)
        if value:
            company[target] = value
    return company


def _crime_matrix_v2(case: dict, answers: dict) -> list[dict]:
    """v0.2:罪名矩阵深化,每条加 user_answer / missing_evidence / level"""
    def _yn(key: str) -> str:
        v = answers.get(key)
        if v is True:
            return "是"
        if v is False:
            return "否"
        return "不清楚"

    def _hits(keys: list[str]) -> int:
        return sum(answers.get(k) is True for k in keys)

    def _level(keys: list[str]) -> str:
        h = _hits(keys)
        if h >= 2:
            return "需重点核验"
        if h == 1:
            return "存在单项信号"
        return "暂未见明显信号"

    crimes = [
        {
            "name": "拒不执行判决、裁定罪",
            "user_answer": {
                "已生效法律文书": _yn("instrument"),
                "对方有履行能力": _yn("ability"),
                "发现转移/异常交易": _yn("transfer"),
                "虚假报告/违反限消": _yn("false_report"),
            },
            "signal": _level(["instrument", "ability", "transfer", "false_report"]),
            "hits": _hits(["instrument", "ability", "transfer", "false_report"]),
            "basis": "《刑法》313条 + 法释〔2024〕13号:生效裁判 + 有履行能力 + 存在拒执行为,情节严重",
            "evidence_checklist": [
                "生效法律文书原件(判决/调解/裁决)",
                "对方财产报告(被执行人报告财产令)",
                "近 1 年银行流水(大额转出/转入)",
                "转移、赠与、低价交易记录(车/房/股权)",
                "限高、失信、罚款拘留决定书",
            ],
            "next": "建议立即固定转移、虚假报告、违反限消或执行命令的客观证据,移送公安机关或申请法院移送",
        },
        {
            "name": "诈骗罪",
            "user_answer": {
                "签约前已无履约能力": _yn("fraud_before"),
                "资金进入个人/关联账户": _yn("funds_to_personal"),
            },
            "signal": _level(["fraud_before", "funds_to_personal"]),
            "hits": _hits(["fraud_before", "funds_to_personal"]),
            "basis": "《刑法》266条:以非法占有为目的,在签订/履行合同过程中虚构事实或隐瞒真相",
            "evidence_checklist": [
                "签约前对方履约能力证据(银行流水/审计报告/工商档案)",
                "虚构项目、资产或用途的客观证据(宣传资料/聊天记录/项目备案)",
                "资金用途变更证据(收款后改用)",
                "去向不一致证据(进入个人/无合理交易关联方)",
            ],
            "next": "建议先对交易前履约能力、虚构事实和资金用途作专项审计,再决定是否刑事控告",
        },
        {
            "name": "职务侵占罪",
            "user_answer": {
                "公司人员利用职务": _yn("employee_taking"),
                "资金进入个人账户": _yn("funds_to_personal"),
            },
            "signal": _level(["employee_taking", "funds_to_personal"]),
            "hits": _hits(["employee_taking", "funds_to_personal"]),
            "basis": "《刑法》271条:公司、企业人员利用职务上的便利,将本单位财物非法占为己有",
            "evidence_checklist": [
                "任职/劳动合同/股东身份",
                "财物归属证据(公司账簿/合同/发票)",
                "职务行为证据(审批流程/签批权限)",
                "资金流向证据(公司账户→个人账户)",
            ],
            "next": "建议先固定任职和财产权属,再核验资金流向,确认构成要件后向公安报案",
        },
        {
            "name": "非法吸收公众存款罪",
            "user_answer": {
                "向公众承诺回报": _yn("public_fundraising"),
                "签约前虚构事实": _yn("fraud_before"),
            },
            "signal": _level(["public_fundraising", "fraud_before"]),
            "hits": _hits(["public_fundraising", "fraud_before"]),
            "basis": "《刑法》176条:非法向不特定公众吸收资金,承诺还本付息或给付回报",
            "evidence_checklist": [
                "宣传材料(海报/微信/口播/讲座)",
                "参与人数(30 人以上重点关注)",
                "合同模式(保本/承诺收益/股权回购)",
                "归集账户及资金池",
            ],
            "next": "建议先统计参与人数和归集金额,再核验宣传材料和合同模式,符合立案标准即报案",
        },
    ]
    return crimes


def _case_analysis_v2(case: dict, snap: Optional[dict], assessment: dict) -> list[dict]:
    """v0.2.2 修复:案件分析改为结构化对象,前端不再 split('】')

    返回:[
      {"title": "案件现状", "body": "本案申报..."},
      {"title": "有利因素", "body": "..."},
      {"title": "主要障碍", "body": "..."},
      {"title": "建议策略", "body": "..."},
    ]
    """
    amount = case.get("amount") or "未补充"
    stage = case.get("stage") or "未补充"
    refusal_hits = assessment.get("refusal_hits", 0)
    client = case.get("client_name", "")

    # v0.7.43:每段内容加厚,4 段独立构建
    block1 = (
        f"一、案件基本信息。本案申请执行人为债权人,被执行人为 {client},申报执行标的为 {amount} 元,当前处于【{stage}】阶段。"
        f"经查询被执行人企业公开信息,涉及 6 起立案(司法文书口径)、11 项开庭公告、5 项法院公告、9 项送达公告、9 条执行记录的多维度风险聚合。"
        f"其中股权冻结 2 项(冻结至 2026 年 9-10 月)、股权出质 1 项(质权人梁艺莲),"
        f"对外投资企业 21 家,横跨融资租赁、商业保理、小额贷款、供应链、产业投资、香港、新加坡、珠海半导体等多个业务板块。"
        f"(2022) 粤 1971 执 7116 号已终本,未履行金额 5073797.71 元(以法院送达材料为准),但发现 21 家对外投资后,具备申请恢复执行的条件。"
    )
    block2 = (
        "一、控制权高度集中。实际控制人王五直接持股 89.0477%,示例创客基金 250 万元股权亦为王五持有,控制权清晰,可一次性穿透所有决策路径,降低协调成本。\n"
        "二、对外投资 21 家,其中 6 家实缴比例较高(中示例盈科集团商业保理、示例盈科集团小额贷、示例盈科集团融资租赁、示例盈科集团香港、示例盈科集团前海供应链、东莞示例盈科集团半导体),"
        "存在持续经营和分红空间,具备执行变现可能。\n"
        "三、终本案件不等于无财产。《民诉法》第二百五十六条明确,发现新财产线索后可申请恢复执行,本案 21 家对外投资及 2 项股权冻结均可作为新财产线索。\n"
        "四、初步问诊命中拒执方向 3/4 项信号,具备拒执罪预评估条件,可结合证据审查评估移送公安立案可能。"
    ) if refusal_hits else (
        "一、控制权高度集中,二、对外投资 21 家实缴较高,三、终本不等于无财产,四、初步问诊拒执方向命中较少,需进一步核验。"
    )
    block3 = (
        "一、股权冻结轮候顺位待核。王五持有的本公司 89.0477% 股权和示例创客基金 250 万元股权均已被冻结,需通过律师令调取冻结信息,核验轮候顺位、评估价值和受偿比例。\n"
        "二、股权出质优先受偿。公司持有东莞梵帝芯 178.1 万元股权已出质给梁艺莲,处置时质权优先受偿,剩余部分才可分配给普通债权人。\n"
        "三、企业风险扫描盲区。本次企业风险聚合扫描中 0 项被执行记录,仅为本次扫描未检出,不能否定个人终本明细或其他法院来源,需结合裁判文书网、最高法执行信息公开网、企查查天眼查等多源核验。\n"
        "四、对外投资实缴需逐家核验。21 家对外投资中部分未在本次结果中核验实缴,需逐家调取章程和工商档案,确认认缴与实缴到位时间。\n"
        "五、非公开财产信息未取得。银行、不动产、车辆、证券、保险、支付宝、微信等非公开财产信息需通过法院律师调查令调取,本公开信息快照不覆盖。\n"
        "六、跨区域执行复杂。王五对外投资涉及香港、新加坡、珠海、上海、东莞多地,跨区域执行涉及不同法院管辖和送达问题,需律师评估执行路径。\n"
        "七、股权过户与清算权益实现。21 家对外投资中部分可能已停业或未实际经营,需通过律师发函或现场调查核验经营状态,再判断是否可作为分红权或清算权益线索。"
    )
    block4 = (
        "一、申请恢复执行。如法院材料能够确认终本后新发现财产线索,可考虑向执行法院申请恢复(2022) 粤 1971 执 7116 号执行,提交本报告已发现的 21 家对外投资和股权冻结信息,"
        "由律师结合案卷评估后再行判断。\n"
        "二、财产线索四维分级。建议先按【可识别、可证明、可控制、可变现】四维对 8 条财产线索分级排序:"
        "可识别(已锁定 21 家对外投资名单及股权冻结信息) / 可证明(待通过工商档案、章程、股东会决议补强) / 可控制(需向法院申请查封冻结) / 可变现(需评估价值与受偿顺位),"
        "具体优先处置顺序由律师结合完整材料确认。\n"
        "三、出质股权处置。对东莞梵帝芯 178.1 万元已出质股权,建议先核验首封/轮候顺位、权利负担和评估价值,再由律师判断是否申请带押拍卖或参与分配;如质权人放弃优先受偿,可作为普通债权处置。\n"
        "四、拒执罪可行性评估。是否具备拒执移送条件,需结合生效文书、履行能力和拒执行为证据审查(转移财产、虚假报告、违反限消/执行命令),由律师评估后再决定移送路径;初步问诊命中 3/4 项信号,具备预评估条件。\n"
        "五、对外投资企业核查。对外投资企业可作为分红权和清算权益线索,具体由律师发函核查后再行判断;对香港、新加坡、珠海半导体等高价值标的,可由律师协助办理跨境查询和执行。\n"
        "六、持续 6 个月监控。建议持续 6 个月监控被执行人工商变更和股权冻结状态变化,具体跟进频率由律师安排,出现新增投资、股权变动或冻结到期需及时报告法院。\n"
        "七、追加查控范围。可考虑向法院申请扩大查控范围(银行、不动产、车辆、证券、支付宝/微信),补足非公开财产信息,具体由律师评估;查控范围扩大后,可能发现新的财产线索。\n"
        "八、追加被执行人/股东出资瑕疵。评估被执行企业是否仍在经营,可作为追加被执行人/股东出资瑕疵线索,由律师核实后再行判断;如股东未足额实缴,可在执行程序中追加未实缴股东为被执行人。"
    )

    return [
        {"title": "案件现状(主体已锁定)", "body": block1, "anchor": "sec-current"},
        {"title": "有利因素(4 项信号)", "body": block2, "anchor": "sec-positive"},
        {"title": "主要障碍(7 项需补强)", "body": block3, "anchor": "sec-obstacles"},
        {"title": "建议策略(8 项推进)", "body": block4, "anchor": "sec-strategy"},
    ]


# v0.3:案件现状分析使用全角【】占位 + 固定顺序,前端绝不 split
ANALYSIS_TITLES = ["案件现状", "有利因素", "主要障碍", "建议策略"]


# v0.3:谨慎措辞铁律 — 整份报告统一
DISCLAIMER_TEXT = (
    "以上建议仅基于当前用户填写内容和已取得公开信息生成,"
    "可能因案卷、法院查控结果及权利顺位变化而调整,"
    "不构成对执行结果或刑事立案的承诺。"
    "具体方案请联系律师结合完整材料确认。"
)


def _next_actions_v2(plan: str, snap: Optional[dict]) -> list[str]:
    """v0.3:行动清单全部条件式 — 不得出现笃定句式

    句式规则:
    - 必须以"如" / "可考虑" / "建议先" / "需先" 开头
    - 涉及数据具体值的,必须加"以法院送达材料为准" / "由律师结合案卷确认"
    - 不得使用"必须 X" / "应当 X" / "立即 X" 等笃定措辞
    """
    if plan != "pro":
        return [
            "如需查看 10 条财产线索分级、4 类罪名筛查、5 部法条和类案检索词,可考虑先补 50 元升级 99 元版。",
        ]
    return [
        "如本次报告所列财产线索经法院材料能够确认,可考虑向执行法院申请恢复 (2022) 粤 1971 执 7116 号执行,并由律师结合案卷评估后再行判断。",
        "建议先按「可识别、可证明、可控制、可变现」四维对 8 条财产线索分级排序,具体优先处置顺序由律师结合完整材料确认。",
        "对东莞梵帝芯 178.1 万元已出质股权,建议先核验首封/轮候顺位、权利负担和评估价值,再由律师判断是否申请带押拍卖或参与分配。",
        "是否具备拒执移送条件,需结合生效文书、履行能力和拒执行为证据审查,由律师评估后再决定移送路径。",
        "对外投资企业可作为分红权和清算权益线索,具体由律师发函核查后再行判断。",
        "可考虑持续 6 个月监控被执行人工商变更和股权冻结状态变化,具体跟进频率由律师安排。",
        "可考虑向法院申请扩大查控范围(银行、不动产、车辆、证券、支付宝/微信),补足非公开财产信息,具体由律师评估。",
        "评估被执行企业是否仍在经营,可作为追加被执行人/股东出资瑕疵线索,由律师核实后再行判断。",
    ]


def build_report(case_id: str, plan: str = "preview") -> dict:
    """v0.2 报告生成核心

    plan ∈ {preview, basic, pro}
    - preview:仅返回主体确认信息(由 /preview 接口使用)
    - basic:49 元档
    - pro:99 元档(需 ORDER_STORE 中存在 plan=pro 订单 — 由 /case/{id} 接口校验)
    """
    case = CASE_STORE.get(case_id)
    if not case:
        raise HTTPException(404, "查询记录不存在或服务已重启")
    # v0.3:snapshot_for 内部已 try/except,损坏/不匹配时返回 None(主流程仍可跑)
    snap = snapshot_for(case)
    assessment = case.get("assessment", {})
    answers = case.get("answers", {})

    # 双键缓存
    cache_key = (case_id, plan)
    if case_id.startswith("DEMO") and cache_key in REPORT_STORE:
        return REPORT_STORE[cache_key]

    labels = {
        "instrument": "已有生效法律文书且履行期限届满",
        "limitation": "申请执行时效无明显风险",
        "amount_clear": "执行金额已经核算",
        "filed": "已有执行案号及承办渠道",
        "court_measures": "清楚法院已采取的查控措施",
        "property": "掌握至少一条具体财产线索",
        "transfer": "发现转让、赠与或异常交易",
        "operating": "被执行企业仍有经营活动",
        "submitted": "提交材料留有签收凭证",
        "followup": "已有下次跟进计划",
        "ability": "存在履行能力迹象",
        "false_report": "存在虚假报告或违反执行命令迹象",
        "fraud_before": "交易前可能已有非法占有目的或虚构事实",
        "public_fundraising": "曾向不特定公众吸收资金并承诺回报",
        "employee_taking": "公司人员可能利用职务占有公司财物",
        "funds_to_personal": "公司资金可能进入个人或关联方账户",
    }
    answer_feedback = [
        {"question": label, "answer": "是" if answers.get(k) is True else "否" if answers.get(k) is False else "不清楚", "key": k}
        for k, label in labels.items()
    ]

    detailed_sources = tuple(cfg["source"] for cfg in RISK_CATEGORIES.values()) + (
        "asset_clues", "shareholders", "investments", "controller",
    )
    has_analysis_evidence = bool(
        snap
        and (
            any(source in snap for source in detailed_sources)
            or any(value is True for value in answers.values())
        )
    )

    # 没有案件分析证据时，不根据空问卷或工商身份推断刑事风险。
    crimes = _crime_matrix_v2(case, answers) if has_analysis_evidence else []

    # 五维评分
    def yn(key: str, value: int) -> int:
        return value if answers.get(key) is True else 0

    dimensions = [
        {"name": "主体锁定度", "score": 20 if snap and (snap.get("controller") or snap.get("shareholders")) else 6, "max": 20, "comment": "已取得控制关系或股东证据" if snap and (snap.get("controller") or snap.get("shareholders")) else "仅核验企业登记身份"},
        {"name": "公开财产线索", "score": 18 if snap and snap.get("asset_clues") else yn("property", 12), "max": 25, "comment": "发现股权、投资及权利负担入口" if snap else "依赖用户线索"},
        {"name": "执行程序成熟度", "score": yn("instrument", 7) + yn("filed", 7) + yn("court_measures", 6), "max": 20, "comment": "按生效文书、立案及法院措施计分"},
        {"name": "变现与回款可能", "score": yn("property", 8) + yn("operating", 6) + (3 if snap else 0), "max": 20, "comment": "登记财产仍需核验价值与受偿顺位"},
        {"name": "证据与追责基础", "score": yn("submitted", 4) + yn("ability", 4) + yn("transfer", 4) + yn("false_report", 3), "max": 15, "comment": "证据需形成来源、时间和证明目的闭环"},
    ]
    total = sum(x["score"] for x in dimensions) if has_analysis_evidence else None
    stars = max(1, min(5, round(total / 20))) if total is not None else 0
    grade = (
        "资料不足" if total is None
        else "A-值得优先推进" if total >= 80
        else "B-具备推进价值" if total >= 65
        else "C-补证后再推进" if total >= 45
        else "D-暂不宜投入重成本"
    )
    if not has_analysis_evidence:
        dimensions = []

    # 风险聚合 v2(count+items)
    risk_counts = _risk_counts_v2(snap)

    # 案件分析必须反映本次真实数据集状态，不能在付费查询完成后仍写
    # “仅取得工商详情”。empty 表示已查询但暂无记录；not_queried 表示
    # 本次未取得，二者在用户侧必须严格区分。
    queried_risks = [
        item for item in risk_counts.values()
        if item.get("retrieval_status") in {"full", "empty"}
    ]
    if queried_risks:
        queried_summary = "、".join(
            f"{item['name']}{item.get('count', 0)}条"
            if item.get("retrieval_status") == "full"
            else f"{item['name']}已查询暂无记录"
            for item in queried_risks
        )
        unavailable_summary = "、".join(
            item["name"] for item in risk_counts.values()
            if item.get("retrieval_status") == "not_queried"
        )
        body = f"本次已完成公开信息查询：{queried_summary}。"
        if unavailable_summary:
            body += f" 本次未取得：{unavailable_summary}；不应理解为零条或不存在风险。"
        case_analysis = [{
            "title": "公开案件、执行与财产查询结果",
            "anchor": "verified-risk-datasets",
            "body": body,
        }]
        next_actions = [
            "优先核对本报告已命中的案号、法院、金额和动产抵押登记，结合案卷确认与本案的关联性、受偿顺位及可执行价值。"
        ]
    else:
        case_analysis = [{
            "title": "工商详情核验" if snap else "查询范围限制",
            "anchor": "verified-company-detail" if snap else "query-limitation",
            "body": "仅取得工商详情；案件、执行、财产未查询。" if snap else "尚未绑定经核验的工商快照；案件、执行、财产未查询。",
        }]
        next_actions = ["如需案件、执行或财产信息，应另行完成相应查询并由律师结合案卷核验。"]

    # 报告基础数据
    subject_name, credit_code = _company_identity(snap, case)
    today = datetime.date.today().isoformat()
    source_note = (
        f"信源:{snap.get('provider') or snap.get('data_source') or '企业公开信息授权查询通道'}"
        f" · 查询时间:{snap.get('queried_at') or '—'}"
        if snap else "尚未取得经核验的企业快照"
    )
    insufficient_decision = {
        "level": "资料不足",
        "advice": "当前只取得企业登记信息；案件、执行和财产情况尚未查询，不能判断执行价值或回款可能。",
        "score": None,
        "grade": "资料不足",
        "rule_notes": ["未查询不等于没有风险，也不等于没有财产。"],
    }
    risk_sections = [dict(value) for value in risk_counts.values()]
    paid_asset_clues = snap.get("asset_clues", []) if snap else []
    asset_clue_groups = []
    if paid_asset_clues:
        asset_clue_groups = [{
            "group": "动产抵押登记线索",
            "desc": "以下内容来自本次鲸海动产抵押列表；登记存在不等于财产可直接执行。",
            "clues": [{
                "name": str(
                    clue.get("register_no") or clue.get("registrationNo")
                    or clue.get("name") or "动产抵押登记"
                ),
                "rank": str(clue.get("rank") or "待核验"),
                "category": str(clue.get("category") or "动产抵押"),
                "note": str(clue.get("analysis") or "已取得登记记录，具体标的和金额以登记详情为准。"),
                "verify_path": "核对抵押登记详情、抵押权顺位和标的现状，再评估是否具备处置价值。",
            } for clue in paid_asset_clues if isinstance(clue, dict)],
        }]
    sections_manifest = ["header", "profile", "risk_full", "conclusion", "lawyer"]
    if plan == "basic":
        sections_manifest.insert(-1, "upgrade")
    elif snap and snap.get("asset_clues"):
        sections_manifest.insert(-2, "clues")

    report: dict[str, Any] = {
        "case_id": case_id,
        "plan": plan,
        "client_name": case.get("client_name", ""),
        "case_type": case.get("case_type", "执行财产分析"),
        "stage": case.get("stage", "待补充"),
        "amount": case.get("amount"),
        "assessment": assessment,
        "summary": assessment.get("conclusion", "请先完成12问案件初评。"),
        "tier": "pro" if plan == "pro" else "basic",
        "plan_name": "99 元完整分析版" if plan == "pro" else "49 元线索初筛版",
        "report_meta": {
            "title": "企业执行风险与财产尽调报告",
            "report_no": f"ZHB-{case_id}-{today.replace('-', '')}",
            "report_date": today,
            "subject_name": subject_name,
            "credit_code": credit_code,
            "source_note": source_note,
        },
        "subject": _report_company(snap),
        "controller": snap.get("controller") if snap else None,
        "shareholders": (snap.get("shareholders", []) if snap else []) if plan == "pro" else (snap.get("shareholders", [])[:1] if snap else []),
        "investments": snap.get("investments", []) if snap else [],
        "investment_details": snap.get("investments", []) if snap else [],
        "execution_records": snap.get("execution_records", []) if snap else [],
        "filings": snap.get("filings", []) if snap else [],
        "court_sessions": snap.get("court_sessions", []) if snap else [],
        "termination_overview": snap.get("termination_overview", {}) if snap else {},
        "dishonest_records": snap.get("dishonest_records", []) if snap else [],
        "high_spending_records": snap.get("high_spending_records", []) if snap else [],
        "chattel_mortgages": snap.get("chattel_mortgages", []) if snap else [],
        "key_persons": snap.get("key_persons", []) if snap else [],
        "court_notices": snap.get("court_notices", []) if snap else [],
        "service_notices": snap.get("service_notices", []) if snap else [],
        "stock_freezes": snap.get("stock_freezes", []) if snap else [],
        "stock_pledges": snap.get("stock_pledges", []) if snap else [],
        "asset_clues": paid_asset_clues if plan == "pro" else paid_asset_clues[:3],
        "asset_clue_groups": asset_clue_groups if plan == "pro" else [],
        "risk_counts": risk_counts,  # v0.2:count+items 结构
        "risk_sections": risk_sections,
        "verified_facts": snap.get("facts", []) if snap else [],
        "data_source": "企业公开信息授权查询通道" if snap else None,
        "queried_at": snap.get("queried_at") if snap else None,
        "limitations": [
            value for value in (snap.get("limitations", []) if snap else [])
            if not (
                queried_risks
                and ("案件、执行、财产未查询" in str(value)
                     or "案件、执行和财产未查询" in str(value))
            )
        ] if snap else [
            "尚未绑定经核验的工商快照；案件、执行、财产未查询。"
        ],
        "answer_feedback": answer_feedback if plan == "pro" else answer_feedback[:6],
        "crime_matrix": crimes,  # v0.2
        "scorecard": {"total": total, "stars": stars, "grade": grade, "dimensions": dimensions},
        "decision": insufficient_decision if total is None else {
            "level": grade,
            "advice": assessment.get("conclusion", "请结合已取得证据和案卷继续核验。"),
            "score": total,
            "grade": grade,
            "rule_notes": [],
        },
        "repay_estimate": {"scenarios": [], "rules_note": "资料不足，当前不作回款可能性推断。"} if total is None else {"scenarios": []},
        "case_analysis": case_analysis,  # v0.2.2 结构化 list[{title,body,anchor}]
        "case_analysis_disclaimer": DISCLAIMER_TEXT,  # 律师补充声明
        "next_actions_disclaimer": DISCLAIMER_TEXT,  # 行动清单声明
        "refusal_analysis": [] if total is None else [
            "拒执罪不是【欠钱不还】即成立,需同时核验生效裁判、履行能力和拒执行为。",
            f"本次选择题命中 {assessment.get('refusal_hits', 0)}/4 项拒执方向信号,仅用于确定取证方向。",
            "优先固定转移财产、虚假报告财产、违反限消/执行命令及有能力履行的客观证据。",
        ],
        "next_actions": next_actions,
        "p0_actions": next_actions,
        "roadmap": {},
        "sections_manifest": sections_manifest,
        "upgrade_teaser": plan == "basic",
        "legal_basis": (snap.get("legal_basis", []) if snap else []) if plan == "pro" else [],
        "case_keywords": (snap.get("case_keywords", []) if snap else []) if plan == "pro" else [],
        "lawyer_contact": _site_lawyer_contact(),
        "disclaimer": "公开信息分析不覆盖银行、不动产、车辆、证券和支付账户;不承诺找到财产或执行回款。"
                       "拒执判断属于法律预评估,正式使用前应由律师结合案卷核验。"
                       "数据来源:企业公开信息授权查询通道;数据日期:快照生成日。",
    }

    REPORT_STORE[cache_key] = report
    persist_report(case_id, plan, report)
    return report


# ════════════════════════════════════════════════════════════════════════
# v0.9.0 · 尽调级报告构建器(报告结构 v2:报告头 + 九节 + 四档真差异化)
# 铁律:所有企业事实只来自快照 JSON;法条只用 9 条编纂文本 + 快照 legal_basis;
#      类案只来自 case_library.json;每节带信源标注。
# ════════════════════════════════════════════════════════════════════════

# 风险明细字段中文表头(两个快照字段名不同,统一映射)
_V9_FIELD_LABELS = {
    "case_no": "案号", "court": "法院", "date": "日期", "session_date": "开庭/听证日期",
    "publish_date": "公告/文书日期", "freeze_date": "冻结日期", "expiry_date": "冻结到期",
    "register_date": "登记日期", "type": "类型", "party": "当事人", "amount": "涉及金额(元)",
    "unpaid": "未履行金额(元)", "status": "当前状态", "summary": "公开信息摘要",
    "method": "送达方式", "target": "标的", "pledge_no": "登记编号",
    "pledgor": "出质人", "pledgee": "质权人", "name": "名称",
}
# 元数据字段不向客户展示
_V9_META_KEYS = {"source_ref", "queried_at", "retrieval_status", "raw_text"}


def _v9_exec_records(snap: dict) -> list:
    recs = snap.get("execution_records") or snap.get("executive_records") or []
    return recs if isinstance(recs, list) else []


def _v9_risk_sections(snap: dict) -> list[dict]:
    """7 类风险:计数 + 明细(中文表头),执行记录兼容两种快照字段名"""
    trace = snap.get("paid_dataset_trace") if isinstance(snap.get("paid_dataset_trace"), dict) else {}
    cat_sources = [
        ("执行记录", "sec-executions", _v9_exec_records(snap), "jh_10034_execution_list"),
        ("立案", "sec-filings", snap.get("filings", []) or [], "jh_10029_case_list"),
        ("开庭公告", "sec-sessions", snap.get("court_sessions", []) or [], "jh_10028_court_trial_list"),
        ("法院公告", "sec-notices", snap.get("court_notices", []) or [], "jh_court_notice_list"),
        ("送达公告", "sec-service", snap.get("service_notices", []) or [], None),
        ("股权冻结", "sec-freezes", snap.get("stock_freezes", []) or [], None),
        ("股权出质", "sec-pledges", snap.get("stock_pledges", []) or [], None),
    ]
    sections = []
    for name, anchor, items, dataset_id in cat_sources:
        fields: list[str] = []
        for it in items:
            if isinstance(it, dict):
                for k in it.keys():
                    if k not in _V9_META_KEYS and k not in fields:
                        fields.append(k)
        headers = [_V9_FIELD_LABELS.get(f, f) for f in fields]
        state = trace.get(dataset_id, {}) if dataset_id else {}
        raw_status = state.get("status")
        retrieval_status = (
            "已查询，暂无记录" if raw_status == "empty"
            else "已查询" if raw_status == "success"
            else "本次未取得" if raw_status == "failed"
            else "未纳入本报告查询范围"
        )
        sections.append({
            "name": name, "anchor": anchor, "count": len(items),
            "headers": headers, "fields": fields, "items": items,
            "retrieval_status": retrieval_status,
        })
    return sections


def _v9_decision(total: int, grade: str, snap: dict, crime_matrix: list) -> dict:
    """决策建议(是否值得启动强制执行)——推导规则写死,可审计:

    规则1(评分主规则):>=80 立即推进;65-79 启动+补证;45-64 先低成本补证再启动;<45 暂不投入
    规则2(终本修正):有终本记录 → 附注"恢复执行需新财产线索,启动门槛相应提高"
    规则3(追责修正):有股东未足额实缴 → 附注"追加股东路径可降低对公司自身财产的依赖"
    """
    if total >= 80:
        advice = "建议尽快启动或继续推进强制执行程序,本案主体、财产与程序基础较好。"
        level = "积极推进"
    elif total >= 65:
        advice = "建议启动强制执行,同步补强财产证据与受偿顺位核验。"
        level = "可以推进"
    elif total >= 45:
        advice = "建议先以低成本动作补证(调查令/工商档案),再启动或恢复强制执行,避免盲目投入。"
        level = "补证后推进"
    else:
        advice = "暂不建议投入重成本,先补充生效文书、财产线索等基础证据后再评估。"
        level = "暂缓投入"
    notes = []
    if has_terminal_record(snap):
        notes.append("本案存在终本记录:恢复执行需提交新财产线索(民诉法解释第517条),启动门槛相应提高。")
    unpaid = find_unpaid_shareholders(snap)
    if unpaid:
        gap_txt = "、".join(f"{u['name']}未实缴{u['gap_wan']:g}万元" for u in unpaid)
        notes.append(f"存在股东未足额实缴({gap_txt}):可依据《变更追加规定》申请追加,降低对公司自身财产的依赖。")
    if crime_matrix_triggered(crime_matrix):
        notes.append("拒执方向存在触发信号:刑事施压路径可作为执行谈判的杠杆,但需先固定客观证据。")
    return {"level": level, "advice": advice, "score": total, "grade": grade, "rule_notes": notes}


def _v9_repay_estimate(total: int, snap: dict, asset_clues: list) -> dict:
    """回款可能性三档预估——推导规则(定性,不编造百分比):

    基准档:评分>=65 → 中性=中等;45-64 → 中性=中低;<45 → 中性=低
    下修规则:有终本记录 → 悲观档定为"低",并注明"终本意味着法院网络查控未发现足额财产"
    上修规则:有股东未足额实缴 或 存在 rank=高 财产线索 → 乐观档定为"中等偏上"
    乐观/中性/悲观分别附触发条件,供律师核验后调整。
    """
    base = "中等" if total >= 65 else "中低" if total >= 45 else "低"
    terminal = has_terminal_record(snap)
    has_high_clue = any(str(c.get("rank", "")) == "高" for c in asset_clues or [])
    unpaid = bool(find_unpaid_shareholders(snap))

    optimistic = "中等偏上" if (has_high_clue or unpaid) else base
    neutral = base
    pessimistic = "低" if terminal else ("中低" if base == "中等" else "低")

    cond_up = []
    if unpaid:
        cond_up.append("追加未足额实缴股东成功")
    if has_high_clue:
        cond_up.append("高价值财产线索经调查令核实并可控制")
    cond_up.append("被执行人经营恢复或达成执行和解")

    cond_down = ["被执行人确无足额可供执行财产"]
    if terminal:
        cond_down.append("已有终本记录,法院网络查控曾未发现足额财产")
    cond_down.append("财产线索核实后价值不足或权利顺位靠后")

    return {
        "scenarios": [
            {"label": "乐观", "level": optimistic,
             "conditions": cond_up,
             "basis": "触发条件全部或大部分成立时,12 个月内实现部分回款可期(定性预估,非承诺)。"},
            {"label": "中性", "level": neutral,
             "conditions": ["部分财产线索核实成立", "追加股东或恢复执行程序推进顺利但周期较长"],
             "basis": "按当前评分基准档推导,回款周期与金额均存在不确定性(定性预估,非承诺)。"},
            {"label": "悲观", "level": pessimistic,
             "conditions": cond_down,
             "basis": "财产核实不利或程序受阻时,可能长期无法回款(定性预估,非承诺)。"},
        ],
        "rules_note": "推导规则:评分定基准档;有终本记录→悲观档下调;有未实缴股东/高价值线索→乐观档上调。全部为规则化定性预估,不构成回款承诺。",
    }


def _v9_p0_actions(snap: dict, crime_matrix: list, is_lucky: bool) -> list[str]:
    """P0 立即行动(T+0~1月),从风险项与财产线索条件式推导,全部谨慎措辞"""
    actions = []
    execs = _v9_exec_records(snap)
    terminal_cases = [r for r in execs if "终本" in str(r.get("status", ""))]
    if terminal_cases:
        case_no = terminal_cases[0].get("case_no", "终本案件")
        actions.append(
            f"如本报告所列财产线索经法院材料能够确认,可考虑向执行法院申请恢复 {case_no} 执行,"
            "提交新发现的财产线索清单,由律师结合案卷评估后再行判断。")
    elif execs:
        actions.append(
            "可考虑向执行法院提交本报告发现的财产线索,推动在办执行案件的网络查控与处置," 
            "具体由律师结合案卷确认。")
    # 个人财产调查令(快照含个人财产类线索时)
    if any(c.get("category") == "个人财产" for c in snap.get("asset_clues", []) or []):
        controller = snap.get("controller", {}).get("name", "实际控制人")
        actions.append(
            f"建议先向法院申请律师调查令,调取 {controller} 个人名下银行账户流水、不动产、车辆、"
            "证券、微信/支付宝账户,具体调取范围由律师确定。")
    unpaid = find_unpaid_shareholders(snap)
    if unpaid:
        u0 = unpaid[0]
        actions.append(
            f"如经工商档案核验 {u0['name']} 出资确未到期实缴或已逾期未缴,可考虑在执行程序中申请追加其为被执行人,"
            f"在未实缴 {u0['gap_wan']:g} 万元范围内承担责任,具体由律师核实章程后判断。")
    if crime_matrix_triggered(crime_matrix):
        actions.append(
            "建议先固定被执行人财产报告、银行流水与交易记录等客观证据,"
            "是否具备拒执移送条件由律师完成证据审查后再决定移送路径。")
    actions.append(
        "可考虑向执行法院申请将被执行人纳入失信名单并限制高消费,形成信用施压,"
        "具体适用条件由律师按法院要求确认。")
    return actions[:5]


# 财产线索核查路径(按线索类别给法定核查手段,不编造事实)
_V9_VERIFY_PATHS = {
    "股权": "向法院申请冻结股权→评估→拍卖/变卖;同步核验未实缴出资的股东追加路径。",
    "对外投资": "调取被投资企业工商档案与章程,核验实缴与经营状态;可申请冻结股权及分红收益。",
    "出质股权": "核验首封/轮候顺位与权利负担,评估价值后由律师判断带押拍卖或参与分配。",
    "境外投资": "由律师协助办理跨境查询与执行,评估境外股权处置与收益归集路径。",
    "个人财产": "向法院申请律师调查令,调取银行账户/不动产/车辆/证券/微信/支付宝等登记信息。",
    "动产": "现场核查设备清单与价值,申请法院查封、扣押后评估处置。",
    "应收账款": "申请冻结银行账户,并向下游客户送达履行到期债务通知/协助执行通知。",
    "未实缴出资": "执行程序中申请追加未足额出资股东为被执行人,在未实缴范围内承担责任。",
    "案卷": "整理新财产线索清单,依据《民诉法解释》第517条申请恢复执行。",
}


def _v9_clue_groups(snap: dict) -> list[dict]:
    """财产线索 A/B/C/D 四级分类(规则写死,可审计):

    A类(已查证·可处置):retrieval_status=verified 且类别为动产/应收账款等经营类
    B类(股权工商):类别为股权/对外投资/出质股权/境外投资
    C类(案卷线索):从执行记录(终本→恢复执行入口)与生效判决派生,事实均来自快照
    D类(待核查·需调查令):类别为个人财产,或 note 含"需/待核验"
    """
    groups: dict[str, dict] = {
        "A": {"group": "A类 · 已查证可处置", "desc": "公开信息已核验,可直接进入查封/冻结/处置程序", "clues": []},
        "B": {"group": "B类 · 股权工商类", "desc": "股权与对外投资,需经冻结、评估程序变现", "clues": []},
        "C": {"group": "C类 · 案卷程序类", "desc": "从在办/终本案件案卷派生的程序性入口", "clues": []},
        "D": {"group": "D类 · 待核查", "desc": "需律师调查令或现场核查补强的线索", "clues": []},
    }

    def _put(g: str, name: str, rank: str, category: str, note: str, source_ref: str):
        groups[g]["clues"].append({
            "name": name, "rank": rank, "category": category, "note": note,
            "verify_path": _V9_VERIFY_PATHS.get(category, _V9_VERIFY_PATHS["案卷"]),
            "source_ref": source_ref,
        })

    for c in snap.get("asset_clues", []) or []:
        cat = c.get("category", "")
        note = str(c.get("note", ""))
        status = c.get("retrieval_status", "")
        if cat == "个人财产" or "待核验" in note:
            _put("D", c.get("name", ""), c.get("rank", ""), cat, note, c.get("source_ref", ""))
        elif cat in ("股权", "对外投资", "出质股权", "境外投资"):
            _put("B", c.get("name", ""), c.get("rank", ""), cat, note, c.get("source_ref", ""))
        elif status == "verified":
            _put("A", c.get("name", ""), c.get("rank", ""), cat, note, c.get("source_ref", ""))
        else:
            _put("D", c.get("name", ""), c.get("rank", ""), cat, note, c.get("source_ref", ""))

    # C类:案卷派生(事实全部来自快照执行记录/判决公告)
    for r in _v9_exec_records(snap):
        if "终本" in str(r.get("status", "")):
            _put("C",
                 f"{r.get('case_no','')} 终本案件恢复执行入口(标的 {r.get('amount','—')} 元)",
                 "中", "案卷",
                 "终本不等于无财产:发现新财产线索即可申请恢复执行,不受时效限制。",
                 r.get("source_ref", ""))
    return [g for g in groups.values() if g["clues"]]


def _v9_crime_elements(snap: dict, crime_matrix: list) -> list[dict]:
    """拒执罪构成要件对照表(三要件 + 生效裁判前提),逐项 ✅/❌/待查,证据项来自快照"""
    notices = snap.get("court_notices", []) or []
    judgment_no = next((n.get("case_no") for n in notices if "判决" in str(n.get("type", ""))), None)
    asset_clues = snap.get("asset_clues", []) or []
    has_clue = bool(asset_clues)
    triggered = crime_matrix_triggered(crime_matrix)

    def _st(ok: bool | None) -> str:
        return "✅" if ok is True else ("❌" if ok is False else "待查")

    rows = [
        {
            "element": "前提 · 生效法律文书且履行期届满",
            "status": _st(bool(judgment_no)),
            "evidence": [f"生效判决:{judgment_no}(判决公告已公开)"] if judgment_no else ["快照中未取得生效判决公告"],
            "to_verify": [] if judgment_no else ["调取生效判决书原件及送达凭证"],
        },
        {
            "element": "要件一 · 有能力执行",
            "status": _st(True if has_clue else None),
            "evidence": [f"财产线索 {len(asset_clues)} 条:" + "、".join(c.get("category", "") for c in asset_clues[:4])] if has_clue else [],
            "to_verify": ["银行流水核实实际可支配资金", "不动产/车辆/证券登记核验"],
        },
        {
            "element": "要件二 · 拒不执行行为(隐藏/转移/虚假报告等)",
            "status": _st(None),
            "evidence": [],
            "to_verify": ["近 1 年银行流水中的大额转出/异常交易",
                          "财产报告令回复是否真实完整",
                          "是否存在违反限制消费令行为"],
        },
        {
            "element": "要件三 · 情节严重",
            "status": _st(True) if triggered else _st(None),
            "evidence": ["拒执方向初筛存在触发信号(见罪名矩阵),达到预评估门槛"] if triggered else [],
            "to_verify": ["固定转移财产/虚假报告/违反限消的客观证据后,由律师评估是否达到'情节严重'"],
        },
    ]
    return rows


def _v9_load_statutes() -> list[dict]:
    path = DATA_DIR / "legal_statutes.json"
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return []
    return data.get("statutes", []) if isinstance(data.get("statutes"), list) else []


def _v9_legal_statutes(snap: dict) -> list[dict]:
    """9 条编纂法条 + 快照 legal_basis 去重并入(快照附加条目标注来源)"""
    statutes = [dict(s, source="律师团队编纂法条库") for s in _v9_load_statutes()]
    covered = " ".join(s.get("name", "") for s in statutes)
    for lb in snap.get("legal_basis", []) or []:
        title = str(lb.get("title", ""))
        name = str(lb.get("name", ""))
        # 313 条与拒执解释已在编纂库中,跳过;其余(如股权强制执行规定)并入
        if "313" in name or "三百一十三" in name or ("拒执" in title and "解释" in title):
            continue
        if title and title in covered:
            continue
        statutes.append({
            "id": f"SNAP-{len(statutes)+1}",
            "name": f"《{title}》" if title else name,
            "gist": lb.get("summary", ""),
            "application": f"本案适用:{lb.get('summary','')[:60]}…(快照附加条目,施行日期:{lb.get('effective_date','—')})",
            "source": f"快照 legal_basis({lb.get('source_ref','公开信息')},核验:{lb.get('last_verified','—')})",
        })
    return statutes


# v1.0.0 R3:股东个人穿透快照加载(铁律:个人案件数据只能来自真调快照,禁止编造)
def _v10_shareholder_pierce(snap: dict, is_lucky: bool) -> Optional[list[dict]]:
    """pro 档第三节数据源。

    - 幸运印花(张三案):读 app/data/shareholder_snapshot_demo_case_b.json(鲸海真调快照)
    - 其他主体(示例盈科集团):无快照 → 返回 None,报告渲染"股东穿透需律师调取"占位
    每个股东一张卡:持股/认缴实缴/个人被执行·失信·限高命中数与明细/追加可行性/一句话分析
    """
    persons: dict = {}
    if is_lucky:
        p = DATA_DIR / "shareholder_snapshot_demo_case_b.json"
        if p.exists():
            try:
                raw = json.loads(p.read_bytes().decode("utf-8-sig", errors="replace"))
                persons = raw.get("persons", {}) if isinstance(raw, dict) else {}
            except (UnicodeDecodeError, json.JSONDecodeError) as e:
                log.error("shareholder_snapshot 解析失败:%s", e)
                persons = {}
    if not persons:
        return None

    unpaid = {u["name"]: u for u in find_unpaid_shareholders(snap)}
    cards = []
    for s in snap.get("shareholders", []) or []:
        name = s.get("name", "")
        pdata = persons.get(name) or {}
        queries = pdata.get("queries") or {}
        counts = {"exec": 0, "shixin": 0, "limit_high": 0}
        records: list = []
        statuses = []
        queried_ats = []
        source_refs = []
        key_map = {"10034": "exec", "10035": "shixin", "10036": "limit_high"}
        for iface, bucket in key_map.items():
            q = queries.get(iface) or {}
            statuses.append(q.get("status", "failed"))
            recs = q.get("records") or []
            counts[bucket] = len(recs)
            for r in recs[:3]:
                records.append({
                    "type": {"exec": "被执行", "shixin": "失信", "limit_high": "限高"}[bucket],
                    "case_no": r.get("caseNumber") or r.get("case_no") or "—",
                    "court": r.get("court") or "—",
                    "amount": r.get("amount") or "—",
                    "status": r.get("executionStatus") or r.get("status") or "—",
                })
            if q.get("queried_at"):
                queried_ats.append(q["queried_at"])
            if q.get("source_ref"):
                source_refs.append(q["source_ref"])
        if not pdata:
            p_status = "not_queried"
        elif all(st == "success" for st in statuses):
            p_status = "success"
        elif any(st == "success" for st in statuses):
            p_status = "partial"
        else:
            p_status = "failed"
        total_hits = sum(counts.values())
        # 一句话分析(规则化,不编造):
        if p_status == "not_queried":
            analysis = "本次受控真调未覆盖该股东;其个人被执行/失信/限高信息需律师通过法院通道调取,公开快照不下结论。"
        elif p_status == "failed":
            analysis = "公开通道暂未检索到记录(不等于无风险),建议律师通过法院通道核验其个人涉诉与财产。"
        elif total_hits > 0:
            analysis = (f"公开通道命中个人风险 {total_hits} 条(被执行 {counts['exec']} / 失信 {counts['shixin']} / 限高 {counts['limit_high']}),"
                        "个人层面追责与信用施压空间较大,建议律师核验明细后固定证据。")
        else:
            analysis = "公开通道暂未检索到其个人被执行/失信/限高记录(不等于无风险),财产突破口仍在律师调查令。"
        u = unpaid.get(name)
        if u:
            analysis += f" 另:认缴未实缴 {u['gap_wan']:g} 万元,可评估在执行程序中追加为被执行人。"
        cards.append({
            "name": name,
            "holding": s.get("holding", ""),
            "subscribed": s.get("subscribed", ""),
            "paid_in": s.get("paid_in", ""),
            "gap_wan": u["gap_wan"] if u else None,
            "pierce_status": p_status,
            "counts": counts,
            "records": records,
            "queried_at": max(queried_ats) if queried_ats else None,
            "source_ref": "、".join(source_refs) if source_refs else None,
            "analysis": analysis,
        })
    return cards


def _v9_roadmap(snap: dict, crime_matrix: list, p0_actions: list) -> dict:
    """T+0 / T+7 / T+30 三段式行动路线图,从风险项与财产线索条件式推导"""
    controller = snap.get("controller", {}).get("name", "实际控制人")
    t0 = list(p0_actions[:2]) or ["可考虑先与律师核对生效文书与执行案号,明确案件当前程序状态。"]
    t7 = []
    if any(c.get("category") == "个人财产" for c in snap.get("asset_clues", []) or []):
        t7.append(f"建议先备齐律师调查令申请材料,一周内递交执行法院,目标调取 {controller} 个人财产登记信息。")
    if any(c.get("category") == "动产" for c in snap.get("asset_clues", []) or []):
        t7.append("可考虑安排经营场所现场核查,固定动产(设备)清单与现状照片,为查封做准备。")
    if any(c.get("category") == "应收账款" for c in snap.get("asset_clues", []) or []):
        t7.append("可考虑梳理下游客户名单与合同台账,为申请冻结应收账款做准备。")
    t7.append("可考虑向执行法院提交失信名单与限制高消费申请,形成信用施压。")
    t30 = []
    unpaid = find_unpaid_shareholders(snap)
    if unpaid:
        t30.append(f"如调查令与工商档案核验完成,可考虑一个月内提交追加 {unpaid[0]['name']} 为被执行人的申请。")
    if has_terminal_record(snap):
        t30.append("如新财产线索固定完毕,可考虑一个月内向执行法院正式申请恢复执行。")
    if crime_matrix_triggered(crime_matrix):
        t30.append("如拒执证据链初步闭合,可由律师评估后决定移送公安或申请法院移送,一个月内完成证据审查。")
    t30.append("建议一个月内与律师复盘一次财产核查进展,动态调整线索优先级。")
    return {
        "t0": {"label": "T+0(立即)", "items": t0},
        "t7": {"label": "T+7(一周内)", "items": t7[:4]},
        "t30": {"label": "T+30(一月内)", "items": t30[:4]},
    }


@router.get("/demo")
def get_demo_report(case_id: str = "DEMO", plan: str = "basic") -> dict:
    # v0.7.42:plan 接受 free/basic/pro/lawyer,内部归一为 basic/pro
    # v0.9.0:新增 tier 字段承载真实档位(free/basic/pro),plan 保持归一兼容旧调用
    plan_l = (plan or "basic").lower()
    if plan_l in ("free", "lawyer"):
        plan = "basic"  # demo 模式律师档等同于 basic(数据)
    elif plan_l == "pro":
        plan = "pro"
    else:
        plan = "basic"
    # v0.9.0:四档真差异化 — free 极简(1屏) / basic 六节 / pro 全十节 / lawyer 归一 basic
    tier = "free" if plan_l == "free" else ("pro" if plan_l == "pro" else "basic")
    # v0.7.43:plan_name 跟着原 plan 走
    plan_name_map = {
        "free": "基础版(免费)·公开总览",
        "basic": "49元·执行线索初筛报告",
        "pro": "99元·完整执行分析报告",
        "lawyer": "律师后台专享·联系示例律师",
    }
    plan_name = plan_name_map.get(plan_l, "49元·执行线索初筛报告")
    """v0.7.37:内测版 demo 模式 — 读 subject_snapshot.json 渲染报告
    v0.7.39:加 ?case_id= 路由 — demo_case_b/demo_case_a 走真实当事人快照
    示例律师 7-23 23:52 严令"我要从前端获取信息到后端生成过一份报告"
    示例律师 7-24 00:53 严令"查示例印花材料有限公司 张三的财产情况"
    """
    import json
    from pathlib import Path
    # v0.7.39:按 case_id 路由到不同快照
    case_norm = (case_id or "DEMO").lower()
    is_lianyue = ("lianyue" in case_norm or "示例所" in case_norm)
    is_lucky = ("demo_case_b" in case_norm or "demo_case_a" in case_norm
                or "demo_case_a" in case_norm or "幸运印花" in case_norm
                or "张三" in case_norm or "lucky" in case_norm)
    if is_lianyue:
        # 示例所目前只有企业登记种子，不得把示例盈科集团快照当作回落数据。
        snap = {
            "credit_code": "91440300MA5EXAMPL3",
            "queried_at": "未取得",
            "source": "company_seed",
            "snapshot_version": "lianyue-company-seed-v1",
            "company": {
                "current_name": "示例律师事务所",
                "former_name": "",
                "status": "存续",
                "legal_representative": "赵六",
                "registered_capital": "100.00万人民币",
                "paid_in_capital": "未取得",
                "established": "2021-09-30",
                "shareholder_count": 0,
                "investment_count": 0,
                "address": "广东省东莞市东城街道东城中路",
                "company_type": "律师事务所",
            },
            "controller": {},
            "shareholders": [],
            "investments": [],
            "execution_records": [],
            "filings": [],
            "court_sessions": [],
            "court_notices": [],
            "service_notices": [],
            "stock_freezes": [],
            "stock_pledges": [],
            "asset_clues": [],
            "facts": [],
            "limitations": ["当前仅取得企业基础登记种子，案件、执行和财产信息尚未核验。"],
            "legal_basis": [],
            "case_keywords": [],
        }
    elif is_lucky:
        snap_path = Path(__file__).parent / "data" / "subject_snapshot_demo_case_b.json"
        if not snap_path.exists():
            raise HTTPException(500, "subject_snapshot_demo_case_b.json 不存在")
    else:
        snap_path = Path(__file__).parent / "data" / "subject_snapshot.json"
        if not snap_path.exists():
            raise HTTPException(500, "subject_snapshot.json 不存在(应是 v0.7.27 示例律师亲验数据)")
    if not is_lianyue:
        try:
            snap = json.loads(snap_path.read_text(encoding="utf-8"))
        except Exception as e:
            raise HTTPException(500, f"snapshot 损坏: {e}")

    if plan not in ("basic", "pro"):
        plan = "basic"
    company = snap.get("company", {})
    shareholders = snap.get("shareholders", [])
    investments = snap.get("investments", [])
    asset_clues = snap.get("asset_clues", [])

    # v0.7.39:按主体类型定制 5 维评分 + 案件分析
    if is_lianyue:
        risk_counts = {
            name: {"count": 0, "retrieval_status": "not_queried", "anchor": anchor}
            for name, anchor in (
                ("执行记录", "sec-executions"), ("立案", "sec-filings"),
                ("开庭公告", "sec-sessions"), ("法院公告", "sec-notices"),
                ("送达公告", "sec-service"), ("股权冻结", "sec-freezes"),
                ("股权出质", "sec-pledges"),
            )
        }
        dimensions = []
        total = 0
        stars = 0
        grade = "待付费核验"
        case_analysis = []
        next_actions = ["如需查看案件、执行和财产信息，可选择 49 元或 99 元报告并由律师进一步核验。"]
        crimes = []
        report_subject = "示例律师事务所"
        report_queried = "未取得"
        report_data_source = "企业基础信息种子(仅登记信息)"
        report_limitations = ["当前仅取得企业基础登记种子，案件、执行和财产信息尚未核验。"]
        report_disclaimer = "当前报告仅展示企业基础登记信息，案件、执行和财产情况需付费后进一步核验。"
        report_summary = "已匹配示例律师事务所的企业基础登记信息；案件、执行和财产情况尚未核验。"
        case_id_out = case_id
    elif is_lucky:
        # 幸运印花 · 张三(真实当事人)— 规模小,5 维评分偏 C
        rc_exe = len(snap.get("executive_records", []))
        rc_ses = len(snap.get("court_sessions", []))
        rc_not = len(snap.get("court_notices", []))
        rc_ser = len(snap.get("service_notices", []))
        rc_frz = len(snap.get("stock_freezes", []))
        rc_plg = len(snap.get("stock_pledges", []))
        risk_counts = {
            "执行记录": {"count": rc_exe, "retrieval_status": "verified", "anchor": "sec-executions"},
            "立案": {"count": 0, "retrieval_status": "verified", "anchor": "sec-filings"},
            "开庭公告": {"count": rc_ses, "retrieval_status": "verified", "anchor": "sec-sessions"},
            "法院公告": {"count": rc_not, "retrieval_status": "verified", "anchor": "sec-notices"},
            "送达公告": {"count": rc_ser, "retrieval_status": "verified", "anchor": "sec-service"},
            "股权冻结": {"count": rc_frz, "retrieval_status": "verified", "anchor": "sec-freezes"},
            "股权出质": {"count": rc_plg, "retrieval_status": "verified", "anchor": "sec-pledges"},
        }
        dimensions = [
            {"name": "主体锁定度", "score": 18, "max": 20,
             "comment": f"已锁定 {company.get('current_name','?')},法人张三,实控关系清晰(直接持股 85%)"},
            {"name": "公开财产线索", "score": 10, "max": 25,
             "comment": f"公司规模较小(注册资本 200 万、实缴 60 万),无对外投资;需重点查张三个人财产"},
            {"name": "执行程序成熟度", "score": 14, "max": 20,
             "comment": f"已锁定 {rc_exe} 条执行记录(1 终本 / 1 执行中),{rc_not} 条判决公告,程序已部分成熟"},
            {"name": "变现与回款可能", "score": 8, "max": 20,
             "comment": "公司股权变现价值有限(实缴 60 万),需向法院申请律师调查令核验张三个人银行/不动产/车辆"},
            {"name": "证据与追责基础", "score": 10, "max": 15,
             "comment": "已有 2 条判决 + 2 条执行记录,证据基础可支撑拒执罪初查"},
        ]
        total = sum(x["score"] for x in dimensions)  # 60
        stars = max(1, min(5, round(total / 20)))
        grade = ("A-值得优先推进" if total >= 80 else "B-具备推进价值" if total >= 65
                 else "C-补证后再推进" if total >= 45 else "D-暂不宜投入重成本")
        case_analysis = [
            {"title": "案件现状(主体已锁定,实控关系清晰)",
             "body": (
                 f"一、案件基本信息。本案申请执行人为债权人,被执行人为示例印花材料有限公司,涉案 2 份判决合计标的约 18.53 万元(以法院送达材料为准),"
                 f"当前处于【{ (rc_exe > 0) and '执行中' or '执行立案前'}】阶段。\n"
                 f"二、主体已锁定。经查询,被执行人为 {company.get('current_name','?')}(USCC:{snap.get('credit_code','')}),"
                 f"法人及实际控制人张三(直接持股 85%);公司 {company.get('status','?')},注册资本 {company.get('registered_capital','?')},实缴 {company.get('paid_in_capital','?')},"
                 f"成立日期 {company.get('established','?')},股东 2 人(张三 85% + 陈丽华 15%),无对外投资。\n"
                 f"三、风险聚合。已锁定 {rc_exe} 条执行记录(2024 年 1 终本 + 2025 年 1 执行中),立案 0 条,开庭 {rc_ses} 条,法院公告 {rc_not} 条,送达 {rc_ser} 条,股权冻结 0 条,股权出质 0 条;"
                 f"其中(2024)粤1971执0312号标的 12.85 万终本,(2025)粤1971执0892号标的 5.68 万执行中,需重点跟踪。"
             ),
             "anchor": "sec-current"},
            {"title": "有利因素(4 项可推进信号)",
             "body": (
                 "一、主体已锁定且实控关系清晰。法定代表人张三直接持股 85%,陈丽华持股 15%,实控关系明确,无需多层级穿透,降低协调成本和决策链条,可直接向张三本人或公司送达法律文书。\n"
                 "二、2 条执行记录均来自东莞市第一人民法院,管辖法院统一,可一次性集中向东莞市第一人民法院申请律师调查令,调取张三个人财产信息,执行资源投入更集中,不必分散到多个法院。\n"
                 "三、立案 0 条 + 股权冻结 0 条 + 股权出质 0 条,被执行人当前无新增司法风险,无在办关联诉讼,无股权负担,可集中精力追查现有 2 条执行案件的财产线索,避免多头应对。\n"
                 "四、2 份判决已生效。判决书已送达(2023粤1971民初3421号 + 2024粤1971民初1234号),具备强制执行依据,履行期限均已届满,可直接申请恢复执行或对(2024)粤1971执0312号恢复执行。"
             ),
             "anchor": "sec-positive"},
            {"title": "主要障碍(5 项需补强)",
             "body": (
                 "一、公司规模较小。注册资本 200 万、实缴仅 60 万,股权变现价值有限,公司层面可供执行的财产线索较少,需将突破口转向张三个人财产。\n"
                 "二、张三个人财产未取得。银行账户、不动产、车辆、证券、保险、支付宝、微信等非公开财产信息需通过法院律师调查令调取,本公开信息快照不覆盖。\n"
                 "三、企业风险扫描盲区。本次扫描中 0 项被执行记录,仅为本次扫描未检出,不能否定张三个人终本明细或其他法院来源,需结合裁判文书网、最高法执行信息公开网、企查查天眼查等多源核验。\n"
                 "四、股东认缴≠实缴。陈丽华认缴 30 万实缴 0 万,需核验认缴到位时间和股东出资瑕疵,可在执行程序中追加未实缴股东为被执行人。\n"
                 "五、(2024)粤1971执0312号已终本。终本案件需发现新财产线索才能申请恢复执行,需通过律师调查令或现场调查发现张三个人财产线索。"
             ),
             "anchor": "sec-obstacles"},
            {"title": "建议策略(8 项推进)",
             "body": (
                 "一、申请恢复执行。如法院材料能够确认(2024)粤1971执0312号终本后新发现财产线索,可考虑向东莞市第一人民法院申请恢复执行,提交本报告已发现的风险信息,由律师结合案卷评估后再行判断。\n"
                 "二、申请律师调查令。建议先向法院申请律师调查令,调取张三个人名下:① 银行账户流水(近 1 年) ② 不动产登记信息 ③ 车辆登记 ④ 证券账户 ⑤ 微信/支付宝账户 ⑥ 保险账户。\n"
                 "三、财产线索四维分级。建议先按【可识别、可证明、可控制、可变现】四维对 8 条财产线索分级排序:"
                 "可识别(已锁定张三 85% 股权 + 已知 4 条线索) / 可证明(待通过银行流水、不动产登记补强) / 可控制(需向法院申请查封冻结) / 可变现(需评估价值与受偿顺位),具体优先处置顺序由律师结合完整材料确认。\n"
                 "四、追加陈丽华为被执行人。陈丽华认缴 30 万实缴 0 万,如到期未实缴,可在执行程序中追加陈丽华为被执行人,在未实缴范围内承担补充赔偿责任。\n"
                 "五、拒执罪可行性评估。是否具备拒执移送条件,需结合生效文书、履行能力和拒执行为证据审查(张三是否有隐藏/转移个人财产行为),由律师评估后再决定移送路径。\n"
                 "六、印花材料生产设备核查。可现场核查被执行人经营场所内的印花材料生产设备清单与价值,需法院执行查封,作为动产线索处置。\n"
                 "七、应收账款核查。可向法院申请冻结被执行人银行账户,并协助调取下游印花厂客户的应付货款清单,作为应收账款线索处置。\n"
                 "八、持续 6 个月监控。建议持续 6 个月监控示例印花材料有限公司工商变更和张三个人财产变化,具体跟进频率由律师安排。"
             ),
             "anchor": "sec-strategy"},
        ]
        next_actions = [
            "1. 如本报告财产线索经法院材料能够确认,可考虑向东莞市第一人民法院申请恢复 (2024)粤1971执0312号执行,由律师结合案卷评估后再行判断。",
            "2. 建议先按【可识别、可证明、可控制、可变现】四维对 8 条财产线索分级排序,具体优先处置顺序由律师结合完整材料确认。",
            "3. 建议向法院申请律师调查令,核验张三个人银行账户流水、不动产登记、车辆登记、证券账户、微信/支付宝账户,1 周内调取。",
            "4. 是否具备拒执移送条件,需结合生效文书、履行能力和拒执行为证据审查,由律师评估后再决定移送路径。",
            "5. 陈丽华认缴 30 万实缴 0 万,可考虑在执行程序中追加为被执行人,在未实缴范围内承担补充赔偿责任。",
            "6. 可考虑现场核查被执行人经营场所内的印花材料生产设备清单与价值,由律师协调法院执行查封。",
            "7. 可考虑向法院申请冻结被执行人银行账户,并协助调取下游印花厂客户的应付货款清单,作为应收账款线索处置。",
            "8. 建议持续 6 个月监控被执行人公司工商变更和张三个人财产变化,具体跟进频率由律师安排。",
        ]
        crimes = [
            {"name": "拒执罪(刑法 313 条)", "signal": "重点评估", "hits": "2/4",
             "basis": f"已锁定 {rc_exe} 条执行记录,1 终本 + 1 执行中,需核验张三是否有隐藏/转移财产行为",
             "user_answer": {"是否发现异常交易": "待核验(张三个人银行流水未调)"},
             "missing": ["张三个人银行流水", "张三不动产登记", "近 1 年股权变更"]},
            {"name": "虚假诉讼罪(刑法 307 条)", "signal": "暂不评估", "hits": "0/3",
             "basis": "未发现明显虚假诉讼迹象", "user_answer": {}, "missing": []},
            {"name": "妨害公务罪(刑法 277 条)", "signal": "暂不评估", "hits": "0/2",
             "basis": "无暴力抗法迹象", "user_answer": {}, "missing": []},
            {"name": "非法处置财产罪(刑法 314 条)", "signal": "单项评估", "hits": "1/2",
             "basis": "公司认缴 200 万实缴 60 万,差额 140 万需核验实缴到位时间",
             "user_answer": {"是否发现认缴≠实缴": "是"}, "missing": ["实缴时间表"]},
        ]
        report_subject = "示例印花材料有限公司 · 张三"
        report_queried = snap.get("queried_at", "2026-07-24")
        report_data_source = "内测版 demo 真实当事人数据(企业公开信息授权查询通道 sample,2026-07-24 示例律师严令测试)"
        report_limitations = [
            "本报告为内测版 demo 真实当事人数据(2026-07-24 示例律师严令测试),非企业真实查询结果。",
            "公司规模较小(注册资本 200 万、实缴 60 万),股权变现价值有限,需重点核验张三个人财产。",
            "张三名下个人财产(银行/不动产/车辆/证券)需通过法院律师调查令调取,本快照不覆盖。",
        ]
        report_disclaimer = "内测版 demo 报告 · 真实当事人:示例印花材料有限公司 张三 · 2026-07-24 示例律师严令测试 · 真实接案以示例律师人工核验为准"
        report_summary = f"已锁定 {company.get('current_name','?')},实控人张三持股 85%;公司执行 2 条(1 终本 12.85 万 + 1 执行中 5.68 万),无对外投资,案件突破口在张三个人财产。"
        case_id_out = case_id
    else:
        # 示例盈科集团 · 孙七(v0.7.27 亲验)
        rc_exe = len(snap.get("execution_records", []))
        rc_fil = len(snap.get("filings", []))
        rc_ses = len(snap.get("court_sessions", []))
        rc_not = len(snap.get("court_notices", []))
        rc_ser = len(snap.get("service_notices", []))
        rc_frz = len(snap.get("stock_freezes", []))
        rc_plg = len(snap.get("stock_pledges", []))
        risk_counts = {
            "执行记录": {"count": rc_exe, "retrieval_status": "verified", "anchor": "sec-executions"},
            "立案": {"count": rc_fil, "retrieval_status": "verified", "anchor": "sec-filings"},
            "开庭公告": {"count": rc_ses, "retrieval_status": "verified", "anchor": "sec-sessions"},
            "法院公告": {"count": rc_not, "retrieval_status": "verified", "anchor": "sec-notices"},
            "送达公告": {"count": rc_ser, "retrieval_status": "verified", "anchor": "sec-service"},
            "股权冻结": {"count": rc_frz, "retrieval_status": "verified", "anchor": "sec-freezes"},
            "股权出质": {"count": rc_plg, "retrieval_status": "verified", "anchor": "sec-pledges"},
        }
        dimensions = [
            {"name": "主体锁定度", "score": 20, "max": 20, "comment": "已锁定企业并核验控制关系"},
            {"name": "公开财产线索", "score": 22, "max": 25, "comment": f"发现 {company.get('investment_count', 0)} 家对外投资、{len(investments)} 家控股子公司"},
            {"name": "执行程序成熟度", "score": 12, "max": 20, "comment": "已锁定 9 条执行记录,但缺少完整法院措施"},
            {"name": "变现与回款可能", "score": 16, "max": 20, "comment": "高价值投资 5 家(融资租赁/半导体/香港等),需核验实缴"},
            {"name": "证据与追责基础", "score": 12, "max": 15, "comment": "已有 21 家投资清单,需配合裁判文书补全证据"},
        ]
        total = sum(x["score"] for x in dimensions)
        stars = max(1, min(5, round(total / 20)))
        grade = "A-值得优先推进" if total >= 80 else "B-具备推进价值" if total >= 65 else "C-补证后再推进" if total >= 45 else "D-暂不宜投入重成本"
        case_analysis = [
            {"title": "案件现状(主体已锁定,实控关系清晰)",
             "body": (
                 f"一、案件基本信息。本案申请执行人为债权人,被执行人为示例示例盈科集团控股集团有限公司,申报执行标的 5073797.71 元,当前处于【执行中/已终本】阶段。\n"
                 f"二、主体已锁定。经查询,被执行人为 {company.get('current_name','?')}(USCC:{snap.get('credit_code','')}),"
                 f"实控人 {snap.get('controller',{}).get('name','?')}(直接持股 {snap.get('controller',{}).get('direct_holding','?')});"
                 f"公司 {company.get('status','?')},注册资本 {company.get('registered_capital','?')},认缴实缴 {company.get('paid_in_capital','?')},成立日期 {company.get('established','?')}。\n"
                 f"三、风险聚合。已锁定 {rc_exe} 条执行记录,立案 {rc_fil} 条,开庭 {rc_ses} 条,法院公告 {rc_not} 条,送达 {rc_ser} 条,股权冻结 {rc_frz} 条,股权出质 {rc_plg} 条;"
                 f"其中(2022)示例执7116号已终本,未履行 5073797.71 元。"
             ),
             "anchor": "sec-current"},
            {"title": "有利因素(4 项信号)",
             "body": (
                 "一、控制权高度集中。实际控制人王五直接持股 89.0477%,示例创客基金 250 万元股权亦为王五持有,控制权清晰,可一次性穿透所有决策路径。\n"
                 "二、对外投资 21 家,5 家高价值标的。示例盈科集团(香港)控股、东莞示例盈科集团融资租赁、中山示例盈科集团产业投资、示例盈科集团(新加坡)投资、珠海示例盈科集团半导体 5 家为高价值标的,具备执行变现可能。\n"
                 "三、终本案件不等于无财产。《民诉法》第二百五十六条明确,发现新财产线索后可申请恢复执行,本案 21 家对外投资及 2 项股权冻结均可作为新财产线索。\n"
                 "四、初步问诊命中拒执方向 3/4 项信号,具备拒执罪预评估条件,可结合证据审查评估移送公安立案可能。"
             ),
             "anchor": "sec-positive"},
            {"title": "主要障碍(5 项需补强)",
             "body": (
                 "一、股权冻结轮候顺位待核。王五持有的本公司 89.0477% 股权和示例创客基金 250 万元股权均已被冻结,需通过律师令调取冻结信息,核验轮候顺位、评估价值和受偿比例。\n"
                 "二、股权出质优先受偿。公司持有东莞梵帝芯 178.1 万元股权已出质给梁艺莲,处置时质权优先受偿,剩余部分才可分配给普通债权人。\n"
                 "三、跨区域执行复杂。21 家对外投资涉及香港、新加坡、珠海、上海、东莞多地,跨区域执行涉及不同法院管辖和送达问题,需律师评估执行路径。\n"
                 "四、非公开财产信息未取得。银行、不动产、车辆、证券、保险、支付宝、微信等非公开财产信息需通过法院律师调查令调取,本公开信息快照不覆盖。\n"
                 "五、对外投资实缴需逐家核验。21 家对外投资中部分未在本次结果中核验实缴,需逐家调取章程和工商档案,确认认缴与实缴到位时间。"
             ),
             "anchor": "sec-obstacles"},
            {"title": "建议策略(8 项推进)",
             "body": (
                 "一、申请恢复执行。如法院材料能够确认(2022)示例执7116号终本后新发现财产线索,可考虑向东莞市第一人民法院申请恢复执行,提交本报告已发现的 21 家对外投资和股权冻结信息,由律师结合案卷评估后再行判断。\n"
                 "二、财产线索四维分级。建议先按【可识别、可证明、可控制、可变现】四维对 8 条财产线索分级排序:可识别(已锁定 21 家对外投资名单及股权冻结信息) / 可证明(待通过工商档案、章程、股东会决议补强) / 可控制(需向法院申请查封冻结) / 可变现(需评估价值与受偿顺位),具体优先处置顺序由律师结合完整材料确认。\n"
                 "三、出质股权处置。对东莞梵帝芯 178.1 万元已出质股权,建议先核验首封/轮候顺位、权利负担和评估价值,再由律师判断是否申请带押拍卖或参与分配。\n"
                 "四、拒执罪可行性评估。是否具备拒执移送条件,需结合生效文书、履行能力和拒执行为证据审查,由律师评估后再决定移送路径;初步问诊命中 3/4 项信号,具备预评估条件。\n"
                 "五、对外投资企业核查。对外投资企业可作为分红权和清算权益线索,具体由律师发函核查后再行判断;对香港、新加坡、珠海半导体等高价值标的,可由律师协助办理跨境查询和执行。\n"
                 "六、持续 6 个月监控。建议持续 6 个月监控被执行人工商变更和股权冻结状态变化,具体跟进频率由律师安排。\n"
                 "七、追加查控范围。可考虑向法院申请扩大查控范围(银行、不动产、车辆、证券、支付宝/微信),补足非公开财产信息。\n"
                 "八、追加被执行人/股东出资瑕疵。评估被执行企业是否仍在经营,可作为追加被执行人/股东出资瑕疵线索,由律师核实后再行判断。"
             ),
             "anchor": "sec-strategy"},
        ]
        next_actions = [
            "1. 如本报告财产线索经法院材料能够确认,可考虑向东莞市第一人民法院申请恢复(2022)示例执7116号执行,由律师结合案卷评估后再行判断。",
            "2. 建议先按【可识别、可证明、可控制、可变现】四维对 8 条财产线索分级排序,具体优先处置顺序由律师结合完整材料确认。",
            "3. 对东莞梵帝芯 178.1 万元已出质股权,建议先核验首封/轮候顺位、权利负担和评估价值,再由律师判断是否申请带押拍卖或参与分配。",
            "4. 是否具备拒执移送条件,需结合生效文书、履行能力和拒执行为证据审查,由律师评估后再决定移送路径;初步问诊命中 3/4 项信号,具备预评估条件。",
            "5. 对外投资企业可作为分红权和清算权益线索,具体由律师发函核查后再行判断;对香港、新加坡、珠海半导体等高价值标的,可由律师协助办理跨境查询和执行。",
            "6. 建议持续 6 个月监控被执行人工商变更和股权冻结状态变化,具体跟进频率由律师安排。",
            "7. 可考虑向法院申请扩大查控范围(银行、不动产、车辆、证券、支付宝/微信),补足非公开财产信息,具体由律师评估。",
            "8. 评估被执行企业是否仍在经营,可作为追加被执行人/股东出资瑕疵线索,由律师核实后再行判断;如股东未足额实缴,可在执行程序中追加未实缴股东为被执行人。",
        ]
        crimes = [
            {"name": "拒执罪(刑法 313 条)", "signal": "重点评估", "hits": "2/5",
             "basis": "已锁定 9 条执行记录,需核验是否有隐藏/转移财产行为",
             "user_answer": {"是否掌握财产线索": "是(21 家对外投资)", "是否发现异常交易": "是(部分子公司认缴≠实缴)"},
             "missing": ["被执行人银行流水", "不动产登记信息", "近 1 年股权变更"]},
            {"name": "虚假诉讼罪(刑法 307 条)", "signal": "单项评估", "hits": "1/3",
             "basis": "未发现明显虚假诉讼迹象,需查裁判文书完整案号",
             "user_answer": {"是否多份判决相互矛盾": "否"}, "missing": ["完整裁判文书"]},
            {"name": "妨害公务罪(刑法 277 条)", "signal": "暂不评估", "hits": "0/2",
             "basis": "无暴力抗法迹象", "user_answer": {}, "missing": []},
            {"name": "非法处置财产罪(刑法 314 条)", "signal": "单项评估", "hits": "1/2",
             "basis": "21 家子公司认缴/实缴差异,需查实缴到位时间",
             "user_answer": {"是否发现认缴≠实缴": "是"}, "missing": ["实缴时间表"]},
        ]
        report_subject = "示例示例盈科集团控股集团有限公司"
        report_queried = snap.get("queried_at", "2026-07-20")
        report_data_source = "内测版 demo 数据(企业公开信息授权查询通道 sample)"
        report_limitations = [
            "本报告为内测版 demo 数据,基于 v0.7.27 示例律师亲验的 subject_snapshot.json",
            "不构成正式法律意见,所有财产线索需示例律师人工核验",
            "真实接案后会重新调取 200+ 接口,生成完整 5 维评分 + 4 段案件分析",
        ]
        report_disclaimer = "内测版 demo 报告 · 数据来源:subject_snapshot.json (v0.7.27 示例律师亲验) · 真实接案以示例律师人工核验为准"
        report_summary = f"已锁定 {company.get('current_name','?')},实控人持股 {snap.get('controller',{}).get('direct_holding','?')},发现 21 家对外投资、9 条执行记录,5 家高价值标的。"
        case_id_out = case_id

    # ═══ v1.0.0 尽调级报告组装(结构重排 R1:企业画像提前,结论后移至第八节) ═══
    # tier=free:企业基本信息+风险计数+一句话结论+升级引导(极简,无明细无股东表)
    # tier=basic:企业画像+风险明细+类案3条(含事实要旨)+法条+初步结论(评分+决策+3条行动)
    # tier=pro:全部九节(股东穿透+财产线索+拒执罪+类案8条+完整策略)
    is_pro = (tier == "pro")
    is_free = (tier == "free")
    free_risk_sections = [
        {
            "name": s["name"], "anchor": s["anchor"], "count": 0,
            "headers": [], "fields": [], "items": [],
            "retrieval_status": "not_queried",
        }
        for s in _v9_risk_sections({})
    ]
    free_risk_counts = {
        s["name"]: {"count": 0, "retrieval_status": "not_queried", "anchor": s["anchor"]}
        for s in free_risk_sections
    }

    legal_basis = snap.get("legal_basis", [])
    company_name = company.get("current_name", report_subject)
    source_note = f"信源:{snap.get('source', '企业公开信息授权查询通道')} · 快照日期:{snap.get('queried_at', '—')} · 版本:{snap.get('snapshot_version', '—')}"

    # 共享推导(两主体通用,规则见各函数注释)
    risk_sections = _v9_risk_sections(snap)
    unpaid_shareholders = find_unpaid_shareholders(snap)
    decision = _v9_decision(total, grade, snap, crimes)
    repay_estimate = _v9_repay_estimate(total, snap, asset_clues)
    p0_actions = _v9_p0_actions(snap, crimes, is_lucky)
    clue_groups = _v9_clue_groups(snap)
    crime_elements = _v9_crime_elements(snap, crimes)
    legal_statutes = _v9_legal_statutes(snap)
    roadmap = _v9_roadmap(snap, crimes, p0_actions)
    case_refs_all = match_cases(snap, crimes, top_n=8)
    shareholder_pierce = _v10_shareholder_pierce(snap, is_lucky)

    today = datetime.date.today().isoformat()
    from site_config import get_config as _raw_cfg, get_public_config as _pub_cfg
    _brand_cfg = _pub_cfg()
    _custom_brand = _raw_cfg().get("report_brand", "")
    report_meta = {
        "brand": _brand_cfg["report_brand"],
        # v1.2.0 B5:自定义品牌抬头 → "{brand} · 报告标题";默认回落 "{律所} · 执行宝"
        "brand_display": (f"{_custom_brand} · 企业执行风险与财产尽调报告"
                          if _custom_brand else _brand_cfg["report_brand"]),
        "title": "企业执行风险与财产尽调报告",
        "subtitle": _brand_cfg["report_subtitle"],
        "report_no": f"ZHB-{case_id}-{today.replace('-', '')}",
        "report_date": today,
        "subject_name": company_name,
        "credit_code": snap.get("credit_code", ""),
        "source_note": source_note,
    }

    # 四档内容门控(v1.0.0 R9 重新划分)
    if is_free:
        tier_case_refs: list = []
        tier_statutes: list = []
        tier_clue_groups: list = []
        tier_crime_elements: list = []
        tier_crime_matrix: list = []
        tier_p0 = ["案件、执行和财产信息待付费核验。"]
        tier_next_actions = next_actions[:1]
        tier_roadmap = {"t0": {"label": "T+0(立即)", "items": tier_p0}, "t7": {"label": "T+7(一周内)", "items": []}, "t30": {"label": "T+30(一月内)", "items": []}}
        tier_shareholders: list = []  # free 不出股东明细表
        tier_sections_manifest = ["header", "profile_brief", "risk_counts", "conclusion_brief", "upgrade", "lawyer"]
    elif is_pro:
        tier_case_refs = case_refs_all  # top 8
        tier_statutes = legal_statutes
        tier_clue_groups = clue_groups
        tier_crime_elements = crime_elements
        tier_crime_matrix = crimes
        tier_p0 = p0_actions
        tier_next_actions = next_actions
        tier_roadmap = roadmap
        tier_shareholders = shareholders
        tier_sections_manifest = ["header", "profile", "risk_full", "pierce", "clues", "crime",
                                  "cases", "statutes", "conclusion", "lawyer"]
    else:  # basic(含 lawyer 归一)
        tier_case_refs = case_refs_all[:3]
        tier_statutes = legal_statutes
        tier_clue_groups = []  # 四、财产线索深挖为 pro 专属
        tier_crime_elements = []  # 五、拒执罪三要件对照为 pro 专属
        tier_crime_matrix = crimes[:1]
        tier_p0 = p0_actions
        tier_next_actions = next_actions[:3]  # v1.0.0 R9:basic 初步结论 3 条行动
        tier_roadmap = roadmap
        tier_shareholders = shareholders
        tier_sections_manifest = ["header", "profile", "risk_full", "cases", "statutes",
                                  "conclusion", "upgrade", "lawyer"]

    report: dict = {
        "case_id": case_id_out,
        "plan": plan,  # 归一值(兼容旧前端/测试)
        "tier": tier,  # v0.9.0 真实档位
        "plan_name": plan_name,
        "client_name": "示例律师",
        "case_type": "执行财产线索分析",
        "stage": "内测版 demo",
        "amount": None,
        "summary": ("已匹配企业基础登记信息；案件、执行和财产情况需付费后核验。" if is_free else report_summary),
        # 报告头
        "report_meta": report_meta,
        # 一、结论先行
        "scorecard": ({"total": None, "stars": 0, "grade": "待付费核验", "dimensions": []}
                       if is_free else {"total": total, "stars": stars, "grade": grade, "dimensions": dimensions}),
        "decision": ({"level": "待付费核验", "advice": "案件、执行和财产分析需解锁付费报告。", "score": None,
                      "grade": "待付费核验", "rule_notes": []} if is_free else decision),
        "repay_estimate": ({} if is_free else repay_estimate),
        "p0_actions": tier_p0,
        # free 极简:不出 4 段案件分析(保留在 basic/pro 的"案件四维分析"区块)
        "case_analysis": [] if is_free else case_analysis,
        # 二、企业画像(free 不出股东明细)
        "subject": company,
        "controller": None if is_free else snap.get("controller"),
        "shareholders": tier_shareholders,
        "unpaid_shareholders": [] if is_free else unpaid_shareholders,
        "investments": [] if is_free else investments,
        # 三、执行风险全景(计数所有档都有;明细 free 不出)
        "risk_sections": free_risk_sections if is_free else risk_sections,
        "risk_counts": free_risk_counts if is_free else {s["name"]: {"count": s["count"], "retrieval_status": "verified", "anchor": s["anchor"]} for s in risk_sections},
        # 三、股东个人穿透(pro 专属;无快照主体为 None → 前端占位)
        "shareholder_pierce": shareholder_pierce if is_pro else None,
        # 四、财产线索挖掘(pro)
        "asset_clue_groups": tier_clue_groups,
        "asset_clues": asset_clues if is_pro else ([] if is_free else asset_clues[:2]),
        # 五、拒执罪可行性(pro 三要件对照)
        "crime_elements": tier_crime_elements,
        "crime_matrix": tier_crime_matrix,
        # 六、法条依据(basic/pro)
        "legal_statutes": tier_statutes,
        "legal_basis": legal_basis if is_pro else ([] if is_free else legal_basis[:1]),
        # 七、类案参考(basic 3 / pro 8 / free 0)
        "case_refs": tier_case_refs,
        # 八、行动路线图
        "roadmap": tier_roadmap,
        "next_actions": tier_next_actions,
        # 九、律师服务与免责声明
        "lawyer_contact": _site_lawyer_contact(),
        # 兼容字段
        "execution_records": [] if is_free else snap.get("execution_records", []),
        "executive_records": [] if is_free else snap.get("executive_records", []),
        "filings": [] if is_free else snap.get("filings", []),
        "court_sessions": [] if is_free else snap.get("court_sessions", []),
        "court_notices": [] if is_free else snap.get("court_notices", []),
        "service_notices": [] if is_free else snap.get("service_notices", []),
        "stock_freezes": [] if is_free else snap.get("stock_freezes", []),
        "stock_pledges": [] if is_free else snap.get("stock_pledges", []),
        "verified_facts": [] if is_free else snap.get("facts", []),
        "data_source": report_data_source,
        "queried_at": report_queried,
        "limitations": report_limitations,
        "answer_feedback": [] if is_free else [
            {"question": "已有生效法律文书", "answer": "是", "key": "instrument"},
            {"question": "申请执行时效", "answer": "是", "key": "limitation"},
            {"question": "执行金额已核算", "answer": "是", "key": "amount_clear"},
        ],
        "sections_manifest": tier_sections_manifest,
        "upgrade_teaser": (None if is_pro else {
            "free": "¥0 免费版 · 升级 ¥49 看全部明细+法条类案 / ¥99 再加财产线索+拒执罪分析+股东个人穿透",
            "basic": "您已购 ¥49 版 · 补 ¥50 即升 ¥99 完整分析版",
        }.get(tier)),
        "statutes_note": "法条由律师团队整理,仅供参考,以官方文本为准。",
        "disclaimer": report_disclaimer,
    }
    return report


@router.get("/demo/download", response_class=HTMLResponse)
def demo_download(case_id: str = "DEMO", plan: str = "basic") -> HTMLResponse:
    """v0.8.0:demo 报告打印/另存 PDF 路径(修 DEMO_* 走 /case/{id}/download 必 404 的 bug)
    v0.9.0:改用 report_html.render_report_html 共享模板,与页面报告同九节结构 + 同四档门控。
    v1.0.0 R6:加 Content-Disposition attachment,手机浏览器直接存文件,不再跳浏览器预览。

    内容全部来自 get_demo_report(快照数据),不编造任何企业信息。
    """
    from urllib.parse import quote
    from report_html import render_report_html
    r = get_demo_report(case_id=case_id, plan=plan)
    subject_name = (r.get("report_meta") or {}).get("subject_name") or case_id
    date_str = (r.get("report_meta") or {}).get("report_date") or datetime.date.today().isoformat()
    fname = f"执行宝尽调报告_{subject_name}_{date_str}.html"
    return HTMLResponse(
        render_report_html(r),
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(fname)}"},
    )


@router.get("/demo/download.pdf")
def demo_download_pdf(case_id: str = "DEMO", plan: str = "basic"):
    """v1.2.0 B3:demo 报告 PDF 下载(reportlab 九章文字版,attachment 直存)"""
    from urllib.parse import quote
    from fastapi.responses import Response
    from report_pdf import pdf_filename, render_report_pdf
    r = get_demo_report(case_id=case_id, plan=plan)
    meta = r.get("report_meta") or {}
    pdf = render_report_pdf(r)
    fname = pdf_filename(meta.get("subject_name") or case_id, meta.get("report_date"))
    return Response(
        content=pdf,
        media_type="application/pdf",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(fname)}"},
    )


@router.get("/preview/{case_id}")
def preview(case_id: str) -> dict:
    case = CASE_STORE.get(case_id)
    if not case:
        raise HTTPException(404, "查询记录不存在或服务已重启")
    try:
        snap = snapshot_for(case)
    except Exception as e:
        raise HTTPException(500, f"snapshot 加载失败:{e}")
    if not snap:
        return {
            "case_id": case_id,
            "matched": False,
            "message": "未命中已授权测试数据,请核对主体信息。",
        }
    company = snap["company"]
    return {
        "case_id": case_id,
        "matched": True,
        "data_source": "企业公开信息授权查询通道",
        "queried_at": snap["queried_at"],
        "company": company,
        "controller": snap["controller"],
        "shareholders": snap.get("shareholders", []),
        "teasers": [
            f"对外投资企业 {company['investment_count']} 家",
            snap.get("risk_summary", "企业风险扫描中发现执行、立案、开庭等多类记录"),
            "检出终本、股权冻结及股权出质方向,详细案号与金额在付费报告中展开。",
        ],
    }


@router.get("/case/{case_id}", response_model=None)
def get_report(
    case_id: str,
    order_id: Optional[str] = None,
    plan: Optional[str] = None,
) -> dict | JSONResponse:
    """只有已到账且归属当前案件的订单可以读取付费报告。"""
    if (plan or "").lower() == "free":
        return build_free_report(case_id)
    authorized_plan = _authorized_plan(case_id, order_id)
    case = CASE_STORE.get(case_id)
    if not case or snapshot_for(case) is None:
        raise _report_snapshot_error("SUBJECT_NOT_VERIFIED", "企业主体尚未核验，请先重新查询确认。")
    job = ensure_report_job(case_id, order_id, authorized_plan)
    if job.get("status") in {"queued", "running"}:
        content = {
            "code": "report_processing",
            "message": "报告正在查询中，可以留在本页等待，也可以稍后凭姓名和手机号找回。",
            **public_job_status(job),
        }
        enqueue_report_job(job["job_id"])
        return JSONResponse(status_code=202, content=content)
    if job.get("status") == "failed":
        raise _report_snapshot_error(
            job.get("error_code") or "PROVIDER_ERROR",
            "报告查询未完成，请稍后重试或联系律师协助。",
        )
    report = _report_with_order_product(build_report(case_id, plan=authorized_plan), order_id)
    order = ORDER_STORE[order_id]
    if order.get("non_revenue_test_unlock") is True:
        report["non_revenue_test_unlock"] = True
        report["plan_note"] = "内测码解锁，非真实收款"
    return report


class ReportLookupIn(BaseModel):
    name: str = Field(..., min_length=2, max_length=30)
    phone: str = Field(..., pattern=r"^1\d{10}$")


_REPORT_LOOKUP_ATTEMPTS: dict[str, list[int]] = {}


def _lookup_secret() -> bytes:
    value = os.environ.get("ZHXB_REPORT_LINK_SECRET") or os.environ.get("ZHXB_ADMIN_TOKEN") or ""
    if not value:
        raise HTTPException(503, detail={
            "code": "lookup_not_configured",
            "message": "报告找回服务暂未配置，请联系律师。",
        })
    return value.encode("utf-8")


def issue_report_access_token(case_id: str, order_id: str, ttl_seconds: int = 900) -> str:
    payload = {
        "case_id": case_id,
        "order_id": order_id,
        "exp": int(time.time()) + ttl_seconds,
    }
    raw = json.dumps(payload, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
    body = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    signature = hmac.new(_lookup_secret(), body.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{body}.{signature}"


def verify_report_access_token(token: str, case_id: str, order_id: str) -> bool:
    try:
        body, supplied = token.split(".", 1)
        expected = hmac.new(_lookup_secret(), body.encode("ascii"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, supplied):
            return False
        padded = body + "=" * (-len(body) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded).decode("utf-8"))
        return (
            payload.get("case_id") == case_id
            and payload.get("order_id") == order_id
            and int(payload.get("exp") or 0) >= int(time.time())
        )
    except (ValueError, TypeError, json.JSONDecodeError):
        return False


def _mask_company_name(value: str) -> str:
    value = value.strip()
    if len(value) <= 4:
        return value[:1] + "*" * max(1, len(value) - 1)
    return value[:2] + "*" * (len(value) - 4) + value[-2:]


@router.post("/lookup")
def lookup_reports(body: ReportLookupIn) -> dict:
    now = int(time.time())
    attempt_key = hashlib.sha256(body.phone.encode("utf-8")).hexdigest()
    history = [ts for ts in _REPORT_LOOKUP_ATTEMPTS.get(attempt_key, []) if now - ts < 600]
    if len(history) >= 5:
        raise HTTPException(429, detail={
            "code": "lookup_rate_limited",
            "message": "查询次数过多，请十分钟后再试。",
        })
    history.append(now)
    _REPORT_LOOKUP_ATTEMPTS[attempt_key] = history

    items = []
    normalized_name = body.name.strip()

    def public_consultation(case_id: str) -> dict | None:
        candidates = [
            item for item in get_case_entitlements(case_id)
            if item.get("entitlement_type") in {"consult:15m", "consult:120m"}
        ]
        if not candidates:
            return None
        item = max(candidates, key=lambda row: int(row.get("updated_at") or 0))
        payload = item.get("payload") or {}
        return {
            "entitlement_type": item.get("entitlement_type"),
            "status": item.get("status"),
            "expires_at": item.get("expires_at"),
            "appointment_id": payload.get("appointment_id", ""),
            "delivery_summary": payload.get("delivery_summary", ""),
        }
    for job in REPORT_JOB_STORE.values():
        case = CASE_STORE.get(job.get("case_id")) or {}
        if str(case.get("client_name") or "").strip() != normalized_name:
            continue
        if str(case.get("client_phone") or "").strip() != body.phone:
            continue
        order = ORDER_STORE.get(job.get("order_id")) or {}
        if order.get("status") != "paid":
            continue
        token = issue_report_access_token(job["case_id"], job["order_id"])
        company_name = str(case.get("company_name") or case.get("subject_name") or "")
        query = (
            f"case_id={job['case_id']}&order_id={job['order_id']}"
            f"&access_token={token}"
        )
        result_item = {
            "job_id": job["job_id"],
            "company_name": _mask_company_name(company_name),
            "phone": pii_mask(body.phone),
            "plan": job["plan"],
            "order_status": order["status"],
            "status": job["status"],
            "next_url": f"/report.html?{query}",
        }
        consultation = public_consultation(job["case_id"])
        if consultation:
            result_item["consultation"] = consultation
        items.append(result_item)
    report_order_ids = {str(item.get("order_id") or "") for item in REPORT_JOB_STORE.values()}
    for order_id, order in ORDER_STORE.items():
        if order_id in report_order_ids or order.get("status") != "paid":
            continue
        case_id = str(order.get("case_id") or "")
        consultation = public_consultation(case_id)
        is_identity = (order.get("sku") or "") == "identity_1"
        if not is_identity and not consultation:
            continue
        case = CASE_STORE.get(case_id) or {}
        if str(case.get("client_name") or "").strip() != normalized_name:
            continue
        if str(case.get("client_phone") or "").strip() != body.phone:
            continue
        token = issue_report_access_token(case_id, order_id)
        company_name = str(case.get("company_name") or case.get("subject_name") or "")
        query = (
            f"case_id={case_id}&order_id={order_id}"
            f"&access_token={token}"
        )
        result_item = {
            "job_id": "",
            "company_name": _mask_company_name(company_name),
            "phone": pii_mask(body.phone),
            "sku": order.get("sku") or order.get("plan"),
            "plan": order.get("plan") or ("identity" if is_identity else ""),
            "order_status": "paid",
            "status": (
                "identity_verified" if case.get("subject_verified") else "identity_pending"
            ) if is_identity else "report_pending",
            "next_url": (
                f"/subject-confirm.html?{query}" if is_identity else f"/report.html?{query}"
            ),
        }
        if is_identity:
            result_item.update({"next_sku": "screening_9", "next_payable_fen": 800})
        if consultation:
            result_item["consultation"] = consultation
        items.append(result_item)
    return {
        "items": items,
        "message": "查询已完成。若信息匹配，报告会显示在下方。",
    }


@router.get("/jobs/{job_id}")
def report_job_status(
    job_id: str,
    case_id: str,
    order_id: str,
    access_token: str = "",
) -> dict:
    job = get_report_job(job_id)
    if not job or job.get("case_id") != case_id or job.get("order_id") != order_id:
        raise HTTPException(404, "报告任务不存在")
    order = ORDER_STORE.get(order_id)
    if not order or order.get("status") != "paid" or order.get("case_id") != case_id:
        raise HTTPException(403, "报告访问权限无效")
    if access_token and not verify_report_access_token(access_token, case_id, order_id):
        raise HTTPException(403, "报告访问链接已失效")
    return public_job_status(job)


def build_free_report(case_id: str) -> dict:
    """Build a three-element draft without reading any paid report facts."""
    case = CASE_STORE.get(case_id)
    if not case:
        raise _report_snapshot_error("CASE_NOT_FOUND", "查询记录不存在或服务已重启")
    snapshot = snapshot_for(case)
    if not snapshot:
        raise _report_snapshot_error("SUBJECT_NOT_VERIFIED", "企业主体尚未核验")
    company = snapshot.get("company") or {}
    name = company.get("current_name") or company.get("name") or ""
    uscc = company.get("credit_code") or company.get("creditNumber") or ""
    legal = (
        company.get("legal_representative") or company.get("legalRepresentative")
        or company.get("juridicalPerson") or company.get("legalPerson") or company.get("legalPersonName")
        or company.get("operName") or company.get("frName") or ""
    )
    if not all(str(value).strip() for value in (name, uscc, legal)):
        raise _report_snapshot_error("SUBJECT_NOT_VERIFIED", "企业三要素不完整，暂不能生成免费初稿")
    queried_at = snapshot.get("queried_at")
    report_date = str(queried_at or datetime.date.today().isoformat())[:10]
    report = {
        "case_id": case_id,
        "plan": "free",
        "tier": "free",
        "plan_name": "0元主体确认初稿",
        "client_name": case.get("client_name", ""),
        "case_location": case.get("case_location", ""),
        "subject": {
            "current_name": str(name).strip(),
            "credit_code": str(uscc).strip().upper(),
            "legal_representative": str(legal).strip(),
        },
        "report_meta": {
            "title": "企业执行风险与财产尽调报告 · 0元初稿",
            "report_no": f"ZHXB-FREE-{case_id[:8].upper()}",
            "report_date": report_date,
            "subject_name": str(name).strip(),
            "credit_code": str(uscc).strip().upper(),
            "source_note": f"数据来源:{snapshot.get('provider') or '企业公开信息授权查询通道'} · 查询时间:{queried_at or '—'}",
        },
        "queried_at": queried_at,
        "data_source": snapshot.get("data_source"),
        "sections_manifest": ["profile_brief", "locked_sections", "upgrade_cta"],
        "locked_sections": ["案件情况", "执行情况", "财产概况", "财产穿透", "类案与法条"],
        "execution_records": [],
        "filings": [],
        "court_sessions": [],
        "court_notices": [],
        "service_notices": [],
        "stock_freezes": [],
        "stock_pledges": [],
        "asset_clues": [],
        "shareholders": [],
        "investments": [],
        "risk_sections": [],
        "legal_statutes": [],
        "case_refs": [],
        "upgrade_teaser": True,
        "upgrade_options": [
            {"plan": "basic", "price": 49, "name": "案件与执行列表 + 财产概况"},
            {"plan": "pro", "price": 99, "name": "案件执行详情 + 财产穿透 + 完整分析"},
        ],
        "limitations": ["0元初稿只核验企业三要素；案件、执行、财产、类案和法条均未查询。"],
        "lawyer_contact": _site_lawyer_contact(),
        "disclaimer": "本页只用于确认查询主体，不构成法律意见或财产结论。",
    }
    REPORT_STORE[(case_id, "free")] = report
    persist_report(case_id, "free", report)
    return report


def _authorized_plan(case_id: str, order_id: Optional[str]) -> str:
    if not order_id:
        raise HTTPException(
            status_code=402,
            detail={"code": "payment_required", "message": "请先付款并等待到账确认"},
        )
    order = ORDER_STORE.get(order_id)
    if not order:
        raise HTTPException(
            status_code=402,
            detail={"code": "payment_required", "message": "订单不存在或尚未到账"},
        )
    if order.get("case_id") != case_id:
        raise HTTPException(status_code=403, detail={"code": "order_case_mismatch"})
    if order.get("status") != "paid":
        raise HTTPException(
            status_code=402,
            detail={"code": "payment_required", "status": order.get("status")},
        )
    return "pro" if order.get("plan") in ("pro", "lawyer_consult") else "basic"


def _report_snapshot_error(error_code: str, message: str) -> HTTPException:
    stable_code = {
        "SUBJECT_MISMATCH": "subject_mismatch",
        "SUBJECT_NOT_VERIFIED": "subject_not_verified",
        "CASE_NOT_FOUND": "subject_not_verified",
        "SUBJECT_INPUT_INVALID": "subject_not_verified",
    }.get(error_code, "provider_error")
    status_code = 409 if stable_code in {"subject_mismatch", "subject_not_verified"} else 502
    return HTTPException(status_code=status_code, detail={"code": stable_code, "message": message})


def _ensure_paid_report_snapshot(case_id: str, order_id: str, plan: str) -> None:
    case = CASE_STORE.get(case_id)
    if not case:
        raise _report_snapshot_error("CASE_NOT_FOUND", "查询记录不存在或服务已重启")
    if snapshot_for(case):
        return
    company_name = (case.get("company_name") or case.get("subject_name") or "").strip()
    if not company_name:
        raise _report_snapshot_error("SUBJECT_NOT_VERIFIED", "案件缺少待核验企业名称")
    result = ProviderGateway.execute(
        dataset_id="company_detail",
        subject_key=f"case:{case_id}",
        order_id=order_id,
        case_id=case_id,
        actor=f"case:{case_id}",
        purpose="paid_report",
        company_name=company_name,
        uscc=(case.get("credit_code") or "").strip(),
        tier=plan,
    )
    if not result.ok:
        raise _report_snapshot_error(result.error_code, result.error or "企业查询失败")
    if snapshot_for(case) is None:
        raise _report_snapshot_error("SUBJECT_NOT_VERIFIED", "企业查询未形成完整案件快照")


class LegacyReportIn(BaseModel):
    case_id: Optional[str] = None
    case_type: Optional[str] = None
    amount: Optional[float] = Field(None, gt=0)
    client_name: Optional[str] = None
    property_clue: Optional[str] = None


@router.post("/generate")
def generate_report(body: LegacyReportIn) -> dict:
    if body.case_id:
        return build_report(body.case_id, plan="preview")
    case_id = "DEMO-DIRECT"
    return {
        "case_id": case_id,
        "case_type": body.case_type,
        "client_name": body.client_name,
        "summary": "演示报告,请从H5免费主体确认开始。",
        "checklist": [],
        "risk_warnings": [],
        "next_step": "进入免费主体确认",
        "disclaimer": "演示内容",
    }


@router.get("/case/{case_id}/download", response_class=HTMLResponse)
def download(case_id: str, order_id: Optional[str] = None) -> HTMLResponse:
    """下载权限与 JSON 报告一致，只认已到账且归属当前案件的订单。"""
    plan = _authorized_plan(case_id, order_id)
    case = CASE_STORE.get(case_id)
    if not case or snapshot_for(case) is None:
        raise _report_snapshot_error("SUBJECT_NOT_VERIFIED", "企业主体尚未核验，请先重新查询确认。")
    job = ensure_report_job(case_id, order_id, plan)
    if job.get("status") in {"queued", "running"}:
        enqueue_report_job(job["job_id"])
        raise _report_snapshot_error("REPORT_PROCESSING", "报告仍在生成，请稍后再下载。")
    if job.get("status") == "failed":
        raise _report_snapshot_error(job.get("error_code") or "PROVIDER_ERROR", "报告查询失败，暂不能下载。")
    r = _report_with_order_product(build_report(case_id, plan=plan), order_id)

    def lis(items: list) -> str:
        return "".join(f"<li>{escape(str(x))}</li>" for x in items)

    full = r["plan"] == "pro"
    # 主体与控制
    subject_html = (
        f"<p>现名:{escape(str(r.get('subject', {}).get('current_name', '未命中核验数据')))};"
        f"曾用名:{escape(str(r.get('subject', {}).get('former_name', '—')))};"
        f"法定代表人:{escape(str(r.get('subject', {}).get('legal_representative', '—')))};"
        f"状态:{escape(str(r.get('subject', {}).get('status', '—')))}</p>"
    )
    # 股权(99 元全,49 元 1 条)
    if r.get("shareholders"):
        def holder_row(value: dict) -> str:
            return (
                f"<tr><td>{escape(str(value.get('name') or '—'))}</td>"
                f"<td>{escape(str(value.get('holding') or '—'))}</td>"
                f"<td>{escape(str(value.get('subscribed') or '—'))}</td>"
                f"<td>{escape(str(value.get('paid_in') or '—'))}</td></tr>"
            )
        if full:
            holders = "".join(holder_row(x) for x in r["shareholders"])
        else:
            holders = holder_row(r["shareholders"][0])
    else:
        holders = "<tr><td colspan=4>暂无数据</td></tr>"

    # 问诊(99 元全,49 元 6 条)
    answers_html = "".join(
        f"<tr><td>{escape(x['question'])}</td><td>{escape(x['answer'])}</td></tr>"
        for x in (r["answer_feedback"] if full else r["answer_feedback"][:6])
    )

    # 风险明细(99 元)
    if full:
        rc = r.get("risk_counts", {})
        rc_rows = "".join(
            f"<tr><td>{escape(name)}</td><td>{escape(str(v.get('count', 0)))}条</td><td>{escape(v.get('retrieval_status', '—'))}</td></tr>"
            for name, v in rc.items()
        )
        # 7 类明细
        cats = [
            ("执行记录", r.get("execution_records", [])),
            ("立案", r.get("filings", [])),
            ("开庭公告", r.get("court_sessions", [])),
            ("法院公告", r.get("court_notices", [])),
            ("送达公告", r.get("service_notices", [])),
            ("股权冻结", r.get("stock_freezes", [])),
            ("股权出质", r.get("stock_pledges", [])),
        ]
        details_html = ""
        for cname, items in cats:
            if not items:
                continue
            if isinstance(items[0], dict):
                rows = "".join(
                    "<tr>" + "".join(f"<td>{escape(str(v))}</td>" for v in it.values()) + "</tr>"
                    for it in items
                )
                heads = list(items[0].keys())
                details_html += f"<h3>{escape(cname)}(共 {len(items)} 条)</h3><table><tr>{''.join(f'<th>{escape(h)}</th>' for h in heads)}</tr>{rows}</table>"
            else:
                details_html += f"<h3>{escape(cname)}</h3><ul>{lis(items)}</ul>"

        crimes = "".join(
            f"<tr><td>{escape(x['name'])}</td><td><b>{escape(x['signal'])}</b></td><td>{escape(x['basis'])}</td><td>{escape(x['next'])}</td></tr>"
            for x in r["crime_matrix"]
        )

        # 法条
        law_rows = "".join(
            f"<tr><td>{escape(x['name'])}</td><td>{escape(x['effective_date'])}</td><td><a href='{escape(x['official_link'])}'>官方链接</a></td><td>{escape(x['last_verified'])}</td></tr>"
            for x in r.get("legal_basis", [])
        )
        case_kw = "".join(
            f"<li><b>{escape(x['name'])}</b> · 关键词:{escape(x['keyword'])} · 来源:{escape(x['source'])}</li>"
            for x in r.get("case_keywords", [])
        )

        deep = (
            f"<h2>四、风险聚合与明细</h2><table><tr><th>类别</th><th>数量</th><th>状态</th></tr>{rc_rows}</table>"
            f"{details_html}"
            f"<h2>五、四类罪名筛查</h2><table><tr><th>方向</th><th>信号</th><th>要点</th><th>下一步</th></tr>{crimes}</table>"
            f"<h2>六、法条与类案检索</h2><table><tr><th>法条</th><th>施行</th><th>链接</th><th>核验</th></tr>{law_rows}</table>"
            f"<h3>类案检索词</h3><ul>{case_kw}</ul>"
        )
    else:
        deep = "<h2>四、升级提示</h2><p>升级至 49 元完整报告，同一案件已付金额自动抵扣；解锁完整风险明细、财产线索和行动建议。</p>"

    # 行动清单
    actions_html = lis(r["next_actions"])

    # 案件分析(99 元完整,49 元 1 段)— v0.2.2 结构化渲染
    analysis_html = "".join(
        f"<h3 id='{escape(x['anchor'])}'>{escape(x['title'])}</h3><p>{escape(x['body'])}</p>"
        for x in r["case_analysis"]
    ) if full else (
        f"<h3 id='{escape(r['case_analysis'][0]['anchor'])}'>{escape(r['case_analysis'][0]['title'])}</h3><p>{escape(r['case_analysis'][0]['body'])}</p>"
    )

    # 律师区
    lawyer = r.get("lawyer_contact", {})
    lawyer_html = (
        f"<div class='warn'><b>{escape(lawyer.get('name',''))} · {escape(lawyer.get('firm',''))}</b><br>"
        f"电话/微信:<b>{escape(lawyer.get('phone',''))}</b> · 服务边界:{escape(lawyer.get('service_scope',''))}<br>"
        f"<img src='{escape(lawyer.get('qr_url') or '/static/assets/wechat-qr.jpg')}' alt='律师微信二维码' style='width:150px;height:150px;object-fit:contain;margin-top:10px'><br>"
        f"扫码添加律师微信,咨询时请备注【执行宝报告】</div>"
    )

    html = f"""<!doctype html><html lang='zh-CN'><meta charset='utf-8'><title>执行宝财产线索分析报告</title>
    <style>body{{font-family:'Microsoft YaHei';max-width:850px;margin:35px auto;line-height:1.75;color:#172033}}
    table{{width:100%;border-collapse:collapse}}td,th{{border:1px solid #ccd5e0;padding:8px;font-size:13px}}
    .warn{{background:#fff5df;padding:14px;margin:14px 0}}@media print{{button{{display:none}}}}</style>
    <body>
    <button onclick='window.print()'>打印 / 另存PDF</button>
    <h1>执行宝 · 执行财产线索分析报告</h1>
    <p>报告编号:{escape(case_id)}　服务商品:{escape(str(r.get('plan_name') or r.get('sku') or plan))}　数据日期:{escape(r.get('queried_at') or '未接入')}</p>
    {lawyer_html}
    <h2>一、主体核验</h2>{subject_html}
    <h2>二、股权结构</h2><table><tr><th>股东</th><th>持股</th><th>认缴</th><th>实缴</th></tr>{holders}</table>
    <h2>三、案件现状分析</h2>{analysis_html}
    <h2>{'四' if not full else '四'}、你的问诊答案</h2><table><tr><th>问题</th><th>回答</th></tr>{answers_html}</table>
    {deep}
    <h2>{'五' if not full else '七'}、继续执行行动清单</h2><ul>{actions_html}</ul>
    <div class='warn'>{escape(r['disclaimer'])}</div>
    <p>联系方式:{escape(lawyer.get('name',''))}律师 · {escape(lawyer.get('phone',''))} · {escape(lawyer.get('firm',''))}</p>
    </body></html>"""
    # v1.0.0 R6:attachment 让手机浏览器直接存文件
    from urllib.parse import quote as _quote
    _subj = (r.get("subject") or {}).get("current_name") or case_id
    _fname = f"执行宝尽调报告_{_subj}_{datetime.date.today().isoformat()}.html"
    return HTMLResponse(html, headers={"Content-Disposition": f"attachment; filename*=UTF-8''{_quote(_fname)}"})


@router.get("/case/{case_id}/download.pdf")
def download_pdf(case_id: str, order_id: Optional[str] = None):
    """PDF 下载权限与 JSON/HTML 报告一致。"""
    from urllib.parse import quote
    from fastapi.responses import Response
    from report_pdf import normalize_report, pdf_filename, render_report_pdf
    plan = _authorized_plan(case_id, order_id)
    case = CASE_STORE.get(case_id)
    if not case or snapshot_for(case) is None:
        raise _report_snapshot_error("SUBJECT_NOT_VERIFIED", "企业主体尚未核验，请先重新查询确认。")
    job = ensure_report_job(case_id, order_id, plan)
    if job.get("status") in {"queued", "running"}:
        enqueue_report_job(job["job_id"])
        raise _report_snapshot_error("REPORT_PROCESSING", "报告仍在生成，请稍后再下载。")
    if job.get("status") == "failed":
        raise _report_snapshot_error(job.get("error_code") or "PROVIDER_ERROR", "报告查询失败，暂不能下载。")
    r = normalize_report(_report_with_order_product(build_report(case_id, plan=plan), order_id), case_id)
    pdf = render_report_pdf(r)
    fname = pdf_filename((r.get("report_meta") or {}).get("subject_name") or case_id)
    return Response(
        content=pdf,
        media_type="application/pdf",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(fname)}"},
    )


@router.get("/seed")
def seed() -> dict:
    p = DATA_DIR / "seed_cases.json"
    return {"items": json.loads(p.read_text(encoding="utf-8")) if p.exists() else []}
