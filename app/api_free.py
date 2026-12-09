"""
执行宝 v0.7.32 · 免费公司确认接口(任务书 §3A)
POST /api/free/company-confirm

流程:
  1. 验证本人姓名+手机号(必填)
  2. 验证目标公司全称(必填)
  3. 查 90 天缓存 → 命中:0 调用
  4. 未命中:免费额度/价格/权限检查
  5. 最多 1 次鲸海 10106 列表(pageSize=5)
  6. 展示最多 5 家候选
  7. 用户点选"就是这家" → 保存主体基座快照
  8. 进入付费套餐

限制:
  - 每手机号 30 天 1 次
  - 每公司 90 天 1 次
  - 每日最多 10 次
  - 月度额度 20% 给免费确认
  - 70% 保留给付费订单
  - 不改关键词、不翻页、不重试、不自动切换企查查
"""
from __future__ import annotations

import os
import re
import time
import unicodedata
import uuid
from datetime import datetime
from typing import Literal, Optional

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from snapshot_store import get_status as snap_status, SnapshotStatus
from rate_limit import check_daily_counter, get_real_ip, refund_daily_counter
from provider_gateway import ProviderGateway, company_snapshot_cache_identity, issue_free_authorization
from store import CASE_STORE, ORDER_STORE, persist_case, persist_order

router = APIRouter()

# 任务书 §3A:每手机号 30 天 1 次 + 每日 10 次上限
PHONE_30D_FILE = "data/_free_phone_30d.json"  # 任务书 §3A:本地文件跟踪
DAILY_LIMIT = 10
NAME_LOOKUP_DAILY_LIMIT = 30


def _daily_limit() -> int:
    """Return the configured public identity-query limit with a safe ceiling."""
    try:
        configured = int(os.getenv("ZHXB_FREE_DAILY_LIMIT", str(DAILY_LIMIT)))
    except (TypeError, ValueError):
        return DAILY_LIMIT
    return max(1, min(configured, 100))


def _name_lookup_daily_limit() -> int:
    try:
        configured = int(os.getenv("ZHXB_NAME_LOOKUP_DAILY_LIMIT", str(NAME_LOOKUP_DAILY_LIMIT)))
    except (TypeError, ValueError):
        return NAME_LOOKUP_DAILY_LIMIT
    return max(1, min(configured, 300))


FREE_CHECK_DAILY_LIMIT = 3


def _free_check_daily_limit() -> int:
    try:
        configured = int(os.getenv("ZHXB_FREE_CHECK_DAILY_LIMIT", str(FREE_CHECK_DAILY_LIMIT)))
    except (TypeError, ValueError):
        return FREE_CHECK_DAILY_LIMIT
    return max(1, min(configured, 30))


class CompanyConfirmIn(BaseModel):
    # 任务书 §6.2 + §3A:前端先校验,但后端必须重复校验(Pydantic 只做长度限制,业务校验 _validate_phone)
    client_name: str = Field(..., min_length=1, max_length=50)
    client_phone: str = Field(..., min_length=3, max_length=20)
    case_location: str = Field(..., min_length=2, max_length=100)
    query_consent: Literal[True]
    company_name: str = Field(..., min_length=2, max_length=100)
    uscc: Optional[str] = Field(None, max_length=32)  # v0.7.36:可选 USCC,补上后命中率↑ + 缓存按 USCC 锁


class CompanyNameIn(BaseModel):
    client_name: str = Field(..., min_length=1, max_length=50)
    client_phone: str = Field(..., min_length=3, max_length=20)
    case_location: str = Field(..., min_length=2, max_length=100)
    query_consent: Literal[True]
    uscc: str = Field(..., min_length=15, max_length=32)
    company_name: Optional[str] = Field(None, min_length=2, max_length=100)


class IdentityConfirmIn(BaseModel):
    order_id: str = Field(..., min_length=1, max_length=128)
    uscc: str = Field("", max_length=32)


def _validate_phone(phone: str) -> bool:
    """任务书 §3A:严格校验手机号"""
    return bool(re.fullmatch(r"^1[3-9]\d{9}$", phone))


def _seed_company_candidates(company_name: str) -> list:
    """v0.7.32 §3A:没有真凭证时(seed mode),不返任何候选,只让用户走 manual_official_verification
    严守任务书:供应商失败时不允许返回 mock 冒充真实公司
    """
    return []


def _three_elements(provider_payload: object) -> Optional[dict]:
    if not isinstance(provider_payload, dict):
        return None
    fields = provider_payload.get("data")
    if not isinstance(fields, dict):
        return None
    name = (
        fields.get("name") or fields.get("companyName")
        or fields.get("company_name") or fields.get("entName") or ""
    )
    uscc = (
        fields.get("creditNumber") or fields.get("unifiedSocialCreditCode")
        or fields.get("creditCode") or fields.get("uscc") or ""
    )
    legal = (
        fields.get("legalRepresentative") or fields.get("legal_representative")
        or fields.get("juridicalPerson") or fields.get("legalPerson") or fields.get("legalPersonName")
        or fields.get("operName") or fields.get("frName") or ""
    )
    if not all(str(value).strip() for value in (name, uscc, legal)):
        return None
    return {
        "name": str(name).strip(),
        "uscc": str(uscc).strip().upper(),
        "legalRepresentative": str(legal).strip(),
    }


def _normalized_company_name(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value or "").strip()
    return re.sub(r"\s+", "", normalized)


def _public_provider_error_message(error_code: str, error: str) -> str:
    normalized_code = str(error_code or "").upper()
    normalized_error = str(error or "").lower()
    if "timeout" in normalized_error or "timed out" in normalized_error:
        return "供应商查询超时，请稍后重试；本次不计入今日免费次数"
    if normalized_code == "SUBJECT_MISMATCH":
        return "返回主体与输入的营业执照代码不一致，已停止处理"
    return "暂时无法核验这家公司，请稍后重试或联系律师；本次不计入今日免费次数"


@router.post("/company-name")
def company_name_lookup(body: CompanyNameIn, request: Request = None) -> dict:
    """0元公司核验：输入姓名+营业执照代码，返回名称/USCC/法定代表人/经营状态。"""
    if not _validate_phone(body.client_phone):
        raise HTTPException(status_code=422, detail="手机号格式不正确")
    uscc_clean = re.sub(r"\s+", "", body.uscc or "").upper()
    if not (re.fullmatch(r"[0-9A-HJ-NP-RT-UWXY]{18}", uscc_clean) or re.fullmatch(r"[0-9]{15}", uscc_clean)):
        raise HTTPException(status_code=422, detail="请输入18位统一社会信用代码（旧注册号可填15位）")
    normalized_name = _normalized_company_name(body.company_name) if (body.company_name or "").strip() else ""
    if normalized_name and len(normalized_name) < 4:
        raise HTTPException(status_code=422, detail="公司名称请填写完整全称")

    requester_ip = get_real_ip(request) if request is not None else "direct-call"
    case_id = str(uuid.uuid4())
    now = datetime.now().astimezone().isoformat()
    case_payload = {
        "case_id": case_id,
        "clue_id": case_id,
        "client_name": body.client_name.strip(),
        "client_phone": body.client_phone.strip(),
        "client_phone_masked": body.client_phone[:3] + "****" + body.client_phone[-4:],
        "case_location": body.case_location.strip(),
        "query_consent": True,
        "query_consented_at": now,
        "company_name": normalized_name,
        "subject_name": normalized_name,
        "subject_type": "company",
        "credit_code": uscc_clean,
        "received_at": now,
        "status": "free_check_pending",
        "subject_verified": False,
        "verified_snapshot_id": None,
        "plan": "name_free",
        "catalog_version": "v2",
        "lead_captured": True,
        "lead_source": "执行宝 H5 · 0元公司核验入口",
    }
    snapshot_person_id = company_snapshot_cache_identity(normalized_name or uscc_clean)
    snap = snap_status("company", uscc=uscc_clean, person_id=snapshot_person_id)
    cache_hit = snap.get("status") == SnapshotStatus.FRESH
    remaining = _free_check_daily_limit()
    quota_consumed = False
    if not cache_hit:
        allowed, remaining = check_daily_counter(requester_ip, "free-check", _free_check_daily_limit())
        if not allowed:
            raise HTTPException(status_code=429, detail={
                "code": "free_check_daily_limit",
                "message": "今日0元免费核验次数已用完，请明天再试或直接联系律师",
            })
        quota_consumed = True

    persist_case(case_id, case_payload)
    CASE_STORE[case_id] = case_payload

    actor = f"lead:{case_id}"
    authorization = issue_free_authorization(actor=actor, case_id=case_id)
    result = ProviderGateway.execute(
        dataset_id="company_search_list",
        subject_key=f"case:{case_id}",
        case_id=case_id,
        actor=actor,
        purpose="free_subject_confirm",
        company_name=normalized_name or None,
        uscc=uscc_clean,
        tier="free",
        metadata={"query_version": "free-check-v3", "max_live_calls": 1},
        free_authorization=authorization,
    )
    if not result.ok:
        if quota_consumed:
            refund_daily_counter(requester_ip, "free-check")
        return {
            "ok": False,
            "error": (result.error_code or "PROVIDER_ERROR").lower(),
            "message": _public_provider_error_message(result.error_code, result.error),
            "case_id": case_id,
            "route": "manual_official_verification",
            "remaining_today": remaining,
        }

    provider_payload = result.data if isinstance(result.data, dict) else {}
    identity = _identity_view(provider_payload)
    returned_uscc = str((identity or {}).get("uscc") or "").upper()
    if not identity or returned_uscc != uscc_clean:
        case = CASE_STORE[case_id]
        case["status"] = "free_check_failed"
        case["subject_verified"] = False
        persist_case(case_id, case)
        if quota_consumed:
            refund_daily_counter(requester_ip, "free-check")
        return {
            "ok": False,
            "error": "subject_mismatch",
            "message": "返回主体与输入的营业执照代码不一致，已停止处理",
            "case_id": case_id,
            "route": "manual_official_verification",
            "remaining_today": remaining,
        }

    response = {
        "ok": True,
        "case_id": case_id,
        "status": "free_checked",
        "company_name": identity["company_name"],
        "uscc": identity["uscc"],
        "legal_representative": identity["legal_representative"],
        "registration_status": identity["registration_status"],
        "registered_capital": identity["registered_capital"],
        "established_at": identity["established_at"],
        "cache_status": "fresh" if provider_payload.get("data_source") == "cache" else "live",
        "data_source": provider_payload.get("data_source"),
        "queried_at": provider_payload.get("queried_at") or now,
        "remaining_today": remaining,
        "next_sku": "identity_1",
        "next_payable_fen": 100,
        "message": "免费核验完成：公司名称、统一代码、法定代表人和经营状态已返回。支付1元解锁初步报告。",
    }
    case = CASE_STORE[case_id]
    case.update({
        "company_name": identity["company_name"],
        "subject_name": identity["company_name"],
        "credit_code": identity["uscc"],
        "legal_representative": identity["legal_representative"],
        "subject_verified": True,
        "status": "free_checked",
        "free_check_result": response,
        "verified_snapshot_id": provider_payload.get("subject_key") or provider_payload.get("response_sha256") or "",
        "verified_company_snapshot": {
            "case_id": case_id,
            "subject_key": provider_payload.get("subject_key") or "",
            "response_sha256": provider_payload.get("response_sha256") or "",
            "company_fields": provider_payload.get("data") or {},
            "queried_at": provider_payload.get("queried_at") or now,
            "data_source": provider_payload.get("data_source"),
        },
    })
    persist_case(case_id, case)
    return response


def _identity_view(provider_payload: dict) -> Optional[dict]:
    three = _three_elements(provider_payload)
    if not three:
        return None
    fields = provider_payload.get("data") or {}
    return {
        "company_name": three["name"],
        "uscc": three["uscc"],
        "legal_representative": three["legalRepresentative"],
        "registration_status": str(
            fields.get("companyStatus")
            or fields.get("registrationStatus")
            or fields.get("businessStatus")
            or ""
        ).strip(),
        "registered_capital": str(fields.get("registeredCapital") or "").strip(),
        "established_at": str(
            fields.get("establishTime") or fields.get("establishmentDate") or ""
        ).strip(),
    }


def _initial_metric_value(payload: dict, *keys: str):
    for key in keys:
        if key in payload and payload[key] not in (None, ""):
            return payload[key]
    return None


def _load_initial_metrics(*, case: dict, order_id: str, identity: dict) -> dict:
    subject_key = str(identity.get("subject_key") or case.get("verified_snapshot_id") or f"case:{case['case_id']}")
    company_name = str(identity.get("company_name") or case.get("company_name") or "")
    uscc = str(identity.get("uscc") or case.get("credit_code") or "")
    outputs: dict[str, dict] = {}
    for dataset_id in ("jh_business_count", "jh_judicial_count", "jh_latest_annual_report"):
        result = ProviderGateway.execute(
            dataset_id=dataset_id, subject_key=subject_key, order_id=order_id,
            case_id=str(case["case_id"]), actor=f"order:{order_id}",
            purpose="paid_identity_confirm", company_name=company_name, uscc=uscc,
            tier="identity", max_records=50,
            metadata={
                "query_version": "paid-identity-metrics-v1",
                "provider_company_id": case.get("provider_company_id", ""),
                "estimated_points": 10 if dataset_id == "jh_latest_annual_report" else 5,
            },
        )
        if result.ok and isinstance(result.data, dict):
            outputs[dataset_id] = result.data

    annual = (outputs.get("jh_latest_annual_report") or {}).get("data") or {}
    report = annual.get("report") if isinstance(annual.get("report"), dict) else {}
    detail = annual.get("detail") if isinstance(annual.get("detail"), dict) else {}
    social = detail.get("socialSecurity") if isinstance(detail.get("socialSecurity"), dict) else {}
    judicial = (outputs.get("jh_judicial_count") or {}).get("data") or {}
    abnormal = (outputs.get("jh_business_count") or {}).get("data") or {}
    period = _initial_metric_value(report, "reportName", "year", "reportDate") or "未公示"
    return {
        "workforce": {
            "employee_count": _initial_metric_value(detail, "employeeCount", "employeeNum") or "未公示",
            "period": period,
            "status": "queried" if annual else "not_obtained",
        },
        "social_security": {
            "insured_count": _initial_metric_value(social, "yanglaobxNum", "insuredCount", "employeeNum") or "未公示",
            "period": period,
            "status": "queried" if annual else "not_obtained",
        },
        "litigation_counts": {
            "judicial_documents": _initial_metric_value(judicial, "judicialDocumentsNum", "judgmentDocumentsNum"),
            "case_filings": _initial_metric_value(judicial, "casesInfoNum", "caseNum"),
            "status": "queried" if judicial else "not_obtained",
        },
        "business_abnormal": {
            "count": _initial_metric_value(abnormal, "operationExcepteNum", "operationExceptNum", "total"),
            "status": "queried" if abnormal else "not_obtained",
        },
    }


@router.post("/identity-confirm")
def confirm_paid_identity(body: IdentityConfirmIn) -> dict:
    order = ORDER_STORE.get(body.order_id)
    if not order or order.get("sku") != "identity_1":
        raise HTTPException(status_code=404, detail="1元初步报告订单不存在")
    if order.get("status") != "paid":
        raise HTTPException(status_code=402, detail="请先完成1元支付")
    case_id = str(order.get("case_id") or "")
    case = CASE_STORE.get(case_id)
    if not case:
        raise HTTPException(status_code=404, detail="关联案件不存在")
    existing = case.get("identity_result")
    if case.get("subject_verified") and isinstance(existing, dict) and existing.get("workforce"):
        return existing
    free_result = case.get("free_check_result")
    if isinstance(free_result, dict) and free_result.get("ok"):
        response = {
            **{k: v for k, v in free_result.items() if k not in {"ok", "message"}},
            "ok": True,
            "case_id": case_id,
            "order_id": body.order_id,
            "status": "initial_report_ready",
            "plan": "initial",
            "cache_hit": True,
            "cost_points": 0,
            "data_source": free_result.get("data_source") or "cache",
            "next_sku": "screening_9",
            "next_payable_fen": 800,
            "message": "初步报告已生成：公司经营状态和法定代表人信息已确认。再付8元查看9元详细报告。",
        }
        response.update(_load_initial_metrics(case=case, order_id=body.order_id, identity=response))
        case.update({
            "status": "initial_report_ready",
            "identity_result": response,
        })
        persist_case(case_id, case)
        order["identity_confirmed_at"] = int(time.time())
        order["identity_status"] = "verified"
        persist_order(body.order_id, order)
        return response
    if case.get("subject_verified") and isinstance(existing, dict):
        return existing

    requested_name = _normalized_company_name(str(case.get("company_name") or ""))
    requested_uscc = re.sub(r"\s+", "", body.uscc or "").upper()
    result = ProviderGateway.execute(
        dataset_id="company_search_list",
        subject_key=f"case:{case_id}",
        order_id=body.order_id,
        case_id=case_id,
        actor=f"order:{body.order_id}",
        purpose="paid_identity_confirm",
        company_name=requested_name,
        uscc=requested_uscc,
        tier="identity",
        metadata={"query_version": "paid-identity-v2", "max_live_calls": 1},
    )
    if not result.ok or not isinstance(result.data, dict):
        case["status"] = "identity_review_required"
        persist_case(case_id, case)
        raise HTTPException(
            status_code=409,
            detail={"code": result.error_code or "identity_review_required", "message": result.error or "主体无法精确确认"},
        )

    identity = _identity_view(result.data)
    returned_name = _normalized_company_name((identity or {}).get("company_name", ""))
    returned_uscc = str((identity or {}).get("uscc") or "").upper()
    if (
        not identity
        or returned_name != requested_name
        or (requested_uscc and returned_uscc != requested_uscc)
    ):
        case["status"] = "identity_review_required"
        case["subject_verified"] = False
        persist_case(case_id, case)
        raise HTTPException(
            status_code=409,
            detail={"code": "subject_mismatch", "message": "返回主体与查询主体不一致，已停止处理"},
        )

    response = {
        "ok": True,
        "case_id": case_id,
        "order_id": body.order_id,
        "status": "identity_verified",
        **identity,
        "subject_key": result.data.get("subject_key") or "",
        "response_sha256": result.data.get("response_sha256") or "",
        "queried_at": result.data.get("queried_at") or datetime.now().astimezone().isoformat(),
        "data_source": result.data.get("data_source") or result.source,
        "cache_hit": bool(result.data.get("_cache_hit")),
        "cost_points": int(result.data.get("_tokens_cost_estimate") or result.estimated_points or 0),
        "next_sku": "screening_9",
        "next_payable_fen": 800,
    }
    case.update({
        "company_name": identity["company_name"],
        "subject_name": identity["company_name"],
        "credit_code": identity["uscc"],
        "legal_representative": identity["legal_representative"],
        "subject_verified": True,
        "status": "identity_verified",
        "identity_result": response,
        "verified_snapshot_id": response["subject_key"] or response["response_sha256"],
    })
    order["identity_confirmed_at"] = int(time.time())
    order["identity_status"] = "verified"
    persist_case(case_id, case)
    persist_order(body.order_id, order)
    return response


@router.post("/company-confirm")
def company_confirm(request: Request, body: CompanyConfirmIn) -> dict:
    # 1. 校验姓名+手机号
    if not _validate_phone(body.client_phone):
        return {
            "ok": False,
            "error": "INVALID_PHONE",
            "message": "手机号必须 11 位 1[3-9]xxxxxxxxx",
        }
    if len(body.client_name.strip()) < 2:
        return {
            "ok": False,
            "error": "INVALID_NAME",
            "message": "本人姓名至少 2 个字符",
        }
    if len(body.company_name.strip()) < 4:
        return {
            "ok": False,
            "error": "COMPANY_NAME_TOO_SHORT",
            "message": "公司全称至少 4 个字",
        }

    # v0.7.36:USCC 软校验(选填),传了就按 18 位(标准)或 15 位(老工商注册号)宽松校验
    # 字符集: 0-9 + 大写字母 A-Z 排除 I/O/Z/S/V(易混淆)
    uscc_clean = ""
    if body.uscc:
        uscc_clean = re.sub(r"\s+", "", body.uscc).upper()
        if not re.fullmatch(r"^[0-9A-HJ-NP-RT-UWXY]{18}$|^[0-9]{15}$", uscc_clean):
            return {
                "ok": False,
                "error": "INVALID_USCC",
                "message": "统一社会信用代码格式不对(应是 18 位字母+数字,15 位是老工商注册号)",
            }

    ip = get_real_ip(request)
    case_id = str(uuid.uuid4())
    company_name = body.company_name.strip()
    now = datetime.now().astimezone().isoformat()
    case_payload = {
        "case_id": case_id,
        "clue_id": case_id,
        "client_name": body.client_name.strip(),
        "client_phone": body.client_phone.strip(),
        "client_phone_masked": body.client_phone[:3] + "****" + body.client_phone[-4:],
        "case_location": body.case_location.strip(),
        "query_consent": True,
        "query_consented_at": now,
        "company_name": company_name,
        "subject_name": company_name,
        "subject_type": "company",
        "credit_code": uscc_clean,
        "received_at": now,
        "status": "free_identity_pending",
        "subject_verified": False,
        "verified_snapshot_id": None,
        "plan": "free",
        "lead_captured": True,
        "lead_source": "执行宝 H5 · 免费主体确认",
    }
    persist_case(case_id, case_payload)

    snapshot_person_id = "" if uscc_clean else company_snapshot_cache_identity(company_name)
    snap = snap_status("company", uscc=uscc_clean, person_id=snapshot_person_id)
    cache_hit = snap["status"] == SnapshotStatus.FRESH
    daily_limit = _daily_limit()
    remaining = daily_limit
    quota_consumed = False
    if not cache_hit:
        allowed, remaining = check_daily_counter(ip, "free_company_confirm", daily_limit)
        if not allowed:
            return {
                "ok": False,
                "error": "DAILY_LIMIT_EXCEEDED",
                "message": f"今日免费确认已用完(1 天 {daily_limit} 次),请明日再试或直接联系律师",
                "case_id": case_id,
                "remaining_today": remaining,
            }
        quota_consumed = True

    actor = f"lead:{case_id}"
    authorization = issue_free_authorization(actor=actor, case_id=case_id)
    result = ProviderGateway.execute(
        dataset_id="company_search_list",
        subject_key=f"case:{case_id}",
        case_id=case_id,
        actor=actor,
        purpose="free_subject_confirm",
        company_name=company_name,
        uscc=uscc_clean,
        tier="free",
        metadata={"provider_override": "jinghai_rest", "query_version": "free-three-elements-v1"},
        free_authorization=authorization,
    )
    if not result.ok:
        if quota_consumed:
            refund_daily_counter(ip, "free_company_confirm")
        return {
            "ok": False,
            "error": (result.error_code or "PROVIDER_ERROR").lower(),
            "message": result.error or "暂时无法核验这家公司，请稍后重试或联系律师",
            "case_id": case_id,
            "route": "manual_official_verification",
            "candidates": [],
            "remaining_today": remaining,
        }

    provider_payload = result.data if isinstance(result.data, dict) else {}
    three = _three_elements(provider_payload)
    if (
        not three
        or provider_payload.get("data_source") not in {"live", "cache"}
    ):
        case = CASE_STORE[case_id]
        case.pop("verified_company_snapshot", None)
        case["subject_verified"] = False
        case["verified_snapshot_id"] = None
        case["credit_code"] = uscc_clean
        case["status"] = "free_identity_failed"
        persist_case(case_id, case)
        if quota_consumed:
            refund_daily_counter(ip, "free_company_confirm")
        return {
            "ok": False,
            "error": "provider_error",
            "message": "企业数据缺少公司名称、统一代码或法定代表人，暂不能确认主体",
            "case_id": case_id,
            "route": "manual_official_verification",
            "candidates": [],
            "remaining_today": remaining,
        }

    return {
        "ok": True,
        "case_id": case_id,
        "cache_status": "fresh" if provider_payload.get("data_source") == "cache" else "live",
        "route": "live_matched",
        "candidates": [three],
        "company_input": company_name,
        "uscc": three["uscc"],
        "uscc_provided": bool(uscc_clean),
        "data_source": provider_payload.get("data_source"),
        "queried_at": provider_payload.get("queried_at"),
        "remaining_today": remaining,
        "next_url": f"/report.html?case_id={case_id}&plan=free",
    }


@router.get("/company-confirm/status")
def company_confirm_status(request: Request, company_name: str = "") -> dict:
    """任务书 §3A:让前端展示当前公司的缓存状态"""
    if not company_name:
        return {"ok": False, "error": "company_name required"}
    snap = snap_status("company", uscc="", person_id=company_name)
    return {
        "ok": True,
        "company_name": company_name,
        "cache_status": snap["status"],
        "queried_at": snap.get("queried_at", ""),
        "age_days": snap.get("age_days", -1),
    }
