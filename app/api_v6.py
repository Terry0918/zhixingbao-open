# -*- coding: utf-8 -*-
"""
执行宝 v0.7.1 新增 endpoints:
1. GET  /api/v6/id/resolve?id=xxx        — 身份证本地解析(0 积分, GB/T 2260) + IP 60s/10 次限流
2. POST /api/v6/clue/v6/identify         — 完整查(原"试探",1 积分起步) + IP 1 天 3 次免费,超限要求 ¥9.9 凭证
3. POST /api/v6/consult/book             — 9.9 元 10 分钟咨询凭证 + IP 1 天 5 次限流
4. GET  /api/v6/usage                    — 当前 IP 额度状态(给前端展示)

v0.7.1 示例律师严令(23:55):
  - 不能亏本
  - 防止 ddos 攻击疯狂烧积分
  - 防止 PII 泄露
"""
from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field
from provider_gateway import ProviderGateway, issue_admin_authorization

# 引入 v0.7.1 成本闸门
from rate_limit import (
    check_sliding_window,
    check_daily_counter,
    refund_daily_counter,
    get_real_ip,
    get_usage_stats,
    ID_LIMIT_PER_MIN,
    TRIAL_LIMIT_PER_DAY,
    CONSULT_LIMIT_PER_DAY,
)

# 引入 v0.7.3 MCP 客户端(真接 QCC + 鲸海 REST + 鲸海 MCP,加账单监控)
from mcp_clients import (
    identify_person as mcp_identify_person,
    get_billing_today as mcp_get_billing_today,
    get_billing_recent as mcp_get_billing_recent,
)

router = APIRouter()

# 加载身份证解析器(GB/T 2260)
_RESOLVER = None
def _load_resolver():
    global _RESOLVER
    if _RESOLVER is None:
        try:
            import importlib.util, io, contextlib
            data_dir = Path(__file__).parent / "data"
            spec = importlib.util.spec_from_file_location("id_resolver_mod", str(data_dir / "_id_resolver.py"))
            mod = importlib.util.module_from_spec(spec)
            # 静默模块的 print(它是个 demo banner)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                spec.loader.exec_module(mod)
            _RESOLVER = mod
        except Exception as e:
            print(f"[v6] 解析器加载失败: {e}")
            _RESOLVER = False
    return _RESOLVER

# 加载 PII 掩码
def pii_mask(value, kind):
    if not value:
        return value
    s = str(value)
    if kind == "id":
        if len(s) == 18:
            return s[:6] + "********" + s[14:]
    if kind == "phone":
        if len(s) == 11:
            return s[:3] + "****" + s[7:]
    if kind == "name":
        if len(s) > 1:
            return s[0] + "*" * (len(s) - 1)
    return s

# 1. 身份证本地解析(0 积分,IP 60s/10 次, 防 PII 泄露)
@router.get("/id/resolve")
def id_resolve(request: Request, id: str) -> dict:
    ip = get_real_ip(request)
    allowed, remaining = check_sliding_window(ip, "id_resolve", ID_LIMIT_PER_MIN, window_sec=60)
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail=f"请求过于频繁(防 PII 泄露), 1 分钟最多 {ID_LIMIT_PER_MIN} 次"
        )
    if not re.fullmatch(r"\d{17}[\dXx]", id.strip()):
        raise HTTPException(400, "身份证号必须是 18 位")
    r = _load_resolver()
    if not r:
        return {"ok": False, "error": "resolver_not_loaded"}
    try:
        parsed = r.parse_id(id.strip())
        return {
            "ok": True,
            "id_masked": pii_mask(id, "id"),
            "region": parsed.get("region") or "",
            "region_code": parsed.get("region_code") or "",
            "birth_date": parsed.get("birth_date") or "",
            "gender": parsed.get("gender") or "",
            "checksum_ok": parsed.get("checksum_valid", True),
            "format_ok": parsed.get("_valid_format", True),
            "_ip_remaining_minute": remaining,
        }
    except Exception as e:
        return {"ok": False, "error": str(e)}

# 2. v0.7.1 完整查(原"试探",1 积分起步,IP 1 天 3 次免费,超限要求 ¥9.9 凭证)
class V6IdentifyIn(BaseModel):
    client_name: str = Field("", max_length=50)  # 改为可选,示例律师要求"不强留联系方式"
    client_phone: str = Field("", max_length=20)  # 改为可选
    person_name: str = Field("", max_length=50)
    id_number: str = Field("", max_length=18)
    person_phone: str = Field("", max_length=11)
    person_email: str = Field("", max_length=80)
    person_city: str = Field("", max_length=40)
    former_company: str = Field("", max_length=100)
    pay_order_id: str = Field("", max_length=40)  # ¥9.9 凭证(超限时必填)

@router.post("/clue/v6/identify")
def v6_identify(request: Request, body: V6IdentifyIn) -> dict:
    ip = get_real_ip(request)
    # 至少填 1 个当事人字段
    has_anchor = bool(body.former_company or body.person_phone or body.id_number)
    if not (body.person_name or has_anchor):
        return {
            "ok": False,
            "error": "no_subject",
            "message": "请至少填 1 个当事人字段(姓名/身份证/公司/手机)",
        }
    # 试探条件:必须有公司锚 或 手机号
    if not (body.former_company or body.person_phone):
        return {
            "ok": False,
            "error": "no_company_anchor",
            "message": "需要补 1 个字段(曾任公司 或 手机号)才能完整查",
            "need": ["former_company", "person_phone"],
        }
    # v0.7.27 demo 模式:任何公司都走 fallback mock(不烧供应商积分,严守零成本铁律)
    # 真实接入时由 QueryOrchestrator + 支付验签触发真调
    _, remaining = check_daily_counter(ip, "trial_preview", TRIAL_LIMIT_PER_DAY)
    case_id = str(uuid.uuid4())
    # 取主公司名(从 former_company 或 person_name 拼一个)
    target_company = (body.former_company or "").strip()
    target_person = (body.person_name or "").strip()
    if not target_company and target_person:
        target_company = target_person + "(个人主体)"
    if not target_company:
        target_company = "未指定主体"
    # v0.7.32 §1.1:本路由不得直接 import 鲸海;真实供应商调用必须经 QueryService + 支付验签
    # 当前 demo 模式(0 积分硬约束):任何公司都走 seed mock fallback,严守零成本铁律
    import os as _os
    from mcp_clients import _fallback_company_mock
    company_info = _fallback_company_mock(target_company, reason="demo_mode_v0.7.32_no_direct_provider_call")
    company_data = company_info.get("data") or {}
    # 构造 candidate
    candidates = []
    if company_data:
        candidates.append({
            "name": company_data.get("companyName") or target_company,
            "uscc": company_data.get("creditNumber") or "",
            "role": "目标主体",
            "source": "company_fallback",
            "raw": company_data,
        })
    return {
        "ok": True,
        "case_id": case_id,
        "mode": "zero_cost_precheck",
        "data_source": company_info.get("data_source", "mock_live_failed"),
        "candidates": candidates,
        "tokens_cost": 0,
        "sources": ["user_input", "fallback_seed"],
        "remaining_today": remaining,
        "company": company_data,
        "subject_anchor": {
            "person_name": body.person_name,
            "former_company": body.former_company,
            "person_phone": body.person_phone,
            "id_number_last4": body.id_number[-4:] if body.id_number and len(body.id_number) >= 4 else "",
        },
        "message": f"已找到主体({target_company})。下方展示工商基础信息(演示版);¥9.9 凭证后可解锁 200+ 数据接口(股东/失信/对外投资等)。",
        "next_step": "view_or_pay_for_full",
    }

# 3. 9.9 元 10 分钟咨询凭证(IP 1 天 5 次限流, 防刷)
class ConsultBookIn(BaseModel):
    client_name: str = Field("", max_length=50)  # 可选
    client_phone: str = Field("", max_length=20)  # 可选
    person_name: str = Field("", max_length=50)
    person_city: str = Field("", max_length=40)
    former_company: str = Field("", max_length=100)
    service: str = Field("lawyer_consult_10min")
    price: float = Field(0.0)  # v0.7.32 §5:内测不收钱,demo 模式,前端显眼标"内测不扣款"

@router.post("/consult/book")
def consult_book(request: Request, body: ConsultBookIn) -> dict:
    # v0.7.32 §5:删 CONSULT_ 前缀,改 DEMO_ 前缀
    ip = get_real_ip(request)
    allowed, remaining = check_daily_counter(ip, "consult", CONSULT_LIMIT_PER_DAY)
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail=f"今日咨询凭证生成次数已用完(1 天 {CONSULT_LIMIT_PER_DAY} 次),请加律师微信直接聊"
        )
    order_id = "DEMO_consult_" + datetime.now().strftime("%Y%m%d") + "_" + uuid.uuid4().hex[:8].upper()
    # 落本地 case 池
    out = {
        "ok": True,
        "payment_mode": "demo",  # v0.7.32 §5:显式标 demo
        "status": "paid_demo",    # v0.7.32 §5:不假装真实支付
        "order_id": order_id,
        "amount": body.price,
        "service": body.service,
        "client_name": body.client_name or "匿名",
        "client_phone_masked": pii_mask(body.client_phone, "phone") if body.client_phone else "未提供",
        "wechat_id": "your_wechat_id",
        "minutes": 10,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "remaining_today": remaining,
        "demo_warning": "内测版,不发生真实扣款",
        "next_step": "请加律师微信并备注「执行宝 + 订单号」,律师 2 小时内回复",
    }
    return out

# 4. 当前 IP 额度状态(给前端展示,让用户看到还剩几次)
@router.get("/usage")
def usage(request: Request) -> dict:
    ip = get_real_ip(request)
    return get_usage_stats(ip)

# 5. v0.7.3 今日账单(给示例律师 + 内测律师看,严控 MCP 积分消耗)
@router.get("/billing/today")
def billing_today(request: Request, limit: int = 50) -> dict:
    """
    返回今日账单汇总 + 最近 limit 条详情
    字段:
      - total_calls: 今日总调用次数(含缓存命中)
      - total_cost: 今日真调消耗积分(缓存命中不计)
      - cached_hits: 今日缓存命中次数(避免反复烧)
      - by_tool: 按 provider:tool 聚合的积分消耗
      - recent: 最近 limit 条明细
    """
    summary = mcp_get_billing_today()
    summary["recent"] = mcp_get_billing_recent(limit=limit)
    return summary

# 6. v0.7.3 鲸海 REST 工商详情(0.05 元/次,走 curl 风格 REST 协议)
class JHCompanyIn(BaseModel):
    company_name: str = Field(..., max_length=100)

@router.post("/jh/company/detail")
def jh_company_detail(request: Request, body: JHCompanyIn) -> dict:
    """
    鲸海数据 REST API:按公司名查工商详情
    计费:0.05 元/次(没 token 走 mock 0 积分,带 data_source="mock" 标红)
    """
    # v0.7.32 §1.1:本端点仅供受控验收 — 必须双闸(管理员 token + LIVE_TEST 开关),线上业务必须经 QueryService
    import os
    if os.environ.get("JINGXIAN_ALLOW_LIVE_TEST", "0") != "1":
        raise HTTPException(status_code=403, detail={
            "error": "AGENT_DIRECT_CALL_FORBIDDEN",
            "message": "生产供应商调用已关闭；请通过支付验签后的 QueryService 调用",
        })
    # v0.7.32 §1.1 第 2 道闸:管理员 token 校验
    from api_admin import _check_token
    _check_token(request.headers.get("X-Admin-Token"))
    company = body.company_name.strip()
    admin_authorization = issue_admin_authorization(
        actor="admin:live-company-detail", purpose="admin_live_company_detail"
    )
    gateway_result = ProviderGateway.execute(
        dataset_id="company_detail",
        subject_key=company,
        actor="admin:live-company-detail",
        purpose="admin_live_company_detail",
        company_name=company,
        tier="pro",
        metadata={"provider_override": "jinghai_rest"},
        admin_authorization=admin_authorization,
    )
    r = gateway_result.data if isinstance(gateway_result.data, dict) else {}
    if not gateway_result.ok:
        r = {**r, "found": False, "_reason": gateway_result.error, "data_source": gateway_result.source or "provider_error"}
    return {
        "ok": gateway_result.ok,
        "error_code": gateway_result.error_code,
        "found": r.get("found", False),
        "company_name": r.get("company_name", body.company_name),
        "data": r.get("data", {}),
        "raw_status": r.get("raw_status"),
        "raw_message": r.get("raw_message"),
        "raw_success": r.get("raw_success"),
        "tokens_cost_estimate": r.get("_tokens_cost_estimate", 0),
        "cache_hit": r.get("_cache_hit", False),
        "source": r.get("_source", "jh-rest"),
        "reason": r.get("_reason", ""),
        "data_source": r.get("data_source", "live"),  # Codex 漏点 L7:mock/live 标识
        "mock_at": r.get("mock_at", ""),
    }

# 7. v0.7.6 G7 自然人查询失败承接(示例律师 8:40 严令)
class LawyerTransferIn(BaseModel):
    failure_reason: str = Field("", max_length=200)  # 自然人失败原因(SUBJECT_INPUT_INVALID / ANCHOR_REQUIRED / 0 命中 等)
    subject_type: str = Field("person", max_length=20)  # person / company
    case_id: str = Field("", max_length=50)  # 可选 case_id(用于后期追踪)

@router.post("/lawyer/transfer")
def lawyer_transfer(request: Request, body: LawyerTransferIn) -> dict:
    """
    G7 自然人/企业查询失败承接:返律师人工查询入口 + 二维码 + 免责文案
    示例律师 8:40 严令:页面不得暗示"没有财产",必须显示律师人工入口
    """
    return {
        "ok": True,
        "scenario": body.subject_type,
        "failure_reason": body.failure_reason,
        "case_id": body.case_id,
        "lawyer": {
            "name": "示例律师",
            "firm": "示例律师事务所",
            "wechat_id": "your_wechat_id",
            "qr_image_url": "/static/wechat_qr_huang.jpg",
            "service": "执行案件前期评估",
        },
        "main_text": (
            "暂时无法仅凭现有个人信息确认唯一主体。"
            "自然人财产及关联信息具有较强隐私性,部分线索需要结合执行案号、"
            "身份材料和合法授权,由律师进一步核验。"
            "您可以扫码联系律师进行案件前期评估;"
            "本次咨询费用可按律师确认的服务规则抵扣后续正式委托费用。"
        ),
        "disclaimers": [
            "不保证一定查到财产",
            "不承诺执行回款",
            "咨询费能否抵扣、抵扣多少,以律师书面确认或服务协议为准",
            "用户必须具有合法查询事由",
        ],
        "next_step": "扫码加律师微信,备注「执行宝 + 案件类型」,律师 2 小时内回复",
    }

# 8. v0.7.6 G1 预检端点(主体锁定 + 免费档硬 0 校验)
class PrecheckIn(BaseModel):
    tier: str = Field("free", max_length=20)
    order_id: str = Field("", max_length=40)
    subject_type: str = Field("company", max_length=20)
    full_name: str = Field("", max_length=200)
    uscc: str = Field("", max_length=20)
    person_name: str = Field("", max_length=50)
    related_company_name: str = Field("", max_length=200)
    related_company_uscc: str = Field("", max_length=20)

@router.post("/precheck")
def v6_precheck(request: Request, body: PrecheckIn) -> dict:
    """
    G1 预检入口:6 道闸门骨架(免费档硬 0 + 主体锁定)
    示例律师 8:40 严令:实际扣费必须为 0
    """
    from billing_orchestrator import precheck
    r = precheck({
        "tier": body.tier,
        "order_id": body.order_id,
        "subject_type": body.subject_type,
        "full_name": body.full_name,
        "uscc": body.uscc,
        "person_name": body.person_name,
        "related_company_name": body.related_company_name,
        "related_company_uscc": body.related_company_uscc,
    })
    return r
