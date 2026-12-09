"""
执行宝 v0.7.39 · QCC 同意闸门(示例律师 7-24 00:53 严令)
"qcc我也帮你配置好了，但是要经过我同意才能调用"

设计:
- /api/admin/qcc-agree  (POST, X-Admin-Token 鉴权)
  - body: {agreed_by: "示例律师", case_id: "EXEC_xxx", purpose: "查张三财产"}
  - 写 data/_qcc_agreement.json (append-only)
- QCC 调用前(mcp_clients.qcc_get_company_personnel)
  - 检查 data/_qcc_agreement.json 是否有 active agreement
  - 没 agreement → 返 {"ok": False, "error": "QCC_CONSENT_REQUIRED", "message": "需要示例律师书面同意才能调 QCC"}
- 复用 /api/v6/qcc/company/personnel 端点
"""
from __future__ import annotations
import os
import json
import uuid
from datetime import datetime
from pathlib import Path
from runtime_paths import runtime_data_dir
from fastapi import APIRouter, HTTPException, Header
from pydantic import BaseModel, Field
from provider_gateway import ProviderGateway, issue_admin_authorization

router = APIRouter()

DATA_DIR = runtime_data_dir()
AGREEMENT_FILE = DATA_DIR / "_qcc_agreement.json"


class QCCAgreeIn(BaseModel):
    agreed_by: str = Field(..., min_length=2, max_length=50)
    case_id: str = Field(..., min_length=4, max_length=64)
    purpose: str = Field(..., min_length=8, max_length=200)
    duration_hours: int = Field(24, ge=1, le=168)  # 默认 24h 有效


def _load_agreements() -> list:
    if not AGREEMENT_FILE.exists():
        return []
    try:
        return json.loads(AGREEMENT_FILE.read_text(encoding="utf-8"))
    except Exception:
        return []


def _save_agreements(items: list):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    AGREEMENT_FILE.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")


def check_qcc_consent(case_id: str = "") -> dict:
    """QCC 调用前必查 — 示例律师 7-24 00:53 严令"""
    items = _load_agreements()
    now = datetime.now()
    for a in reversed(items):  # 最新优先
        if a.get("case_id") != case_id and case_id:
            continue
        expires = datetime.fromisoformat(a["expires_at"])
        if expires > now and a.get("revoked") is not True:
            return {
                "agreed": True,
                "agreed_by": a.get("agreed_by"),
                "agreed_at": a.get("agreed_at"),
                "purpose": a.get("purpose"),
                "expires_at": a.get("expires_at"),
            }
    return {
        "agreed": False,
        "error": "QCC_CONSENT_REQUIRED",
        "message": "需要示例律师书面同意才能调 QCC。请先调 POST /api/admin/qcc-agree 写同意记录。",
    }


@router.post("/admin/qcc-agree")
def qcc_agree(body: QCCAgreeIn, x_admin_token: str = Header(default="")) -> dict:
    """v0.7.39:写一份 QCC 调用同意记录(示例律师 7-24 00:53 严令)"""
    expected = os.environ.get("ZHXB_ADMIN_TOKEN") or os.environ.get("ADMIN_TOKEN") or "zhxb-admin-2026-demo"
    if x_admin_token != expected:
        raise HTTPException(401, "X-Admin-Token 不正确")
    if not AGREEMENT_FILE.parent.exists():
        AGREEMENT_FILE.parent.mkdir(parents=True, exist_ok=True)

    items = _load_agreements()
    now = datetime.now()
    expires = now.replace(microsecond=0)
    from datetime import timedelta
    expires = expires + timedelta(hours=body.duration_hours)

    agreement_id = f"QCC_AGREE_{now.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8].upper()}"
    record = {
        "agreement_id": agreement_id,
        "agreed_by": body.agreed_by,
        "case_id": body.case_id,
        "purpose": body.purpose,
        "agreed_at": now.isoformat(timespec="seconds"),
        "expires_at": expires.isoformat(timespec="seconds"),
        "duration_hours": body.duration_hours,
        "revoked": False,
    }
    items.append(record)
    _save_agreements(items)
    return {
        "ok": True,
        "agreement_id": agreement_id,
        "agreed_by": body.agreed_by,
        "case_id": body.case_id,
        "purpose": body.purpose,
        "agreed_at": record["agreed_at"],
        "expires_at": record["expires_at"],
        "duration_hours": body.duration_hours,
        "message": f"QCC 同意记录已写入(有效期 {body.duration_hours} 小时),case_id={body.case_id} 范围内可调 QCC",
    }


@router.get("/admin/qcc-agree/check")
def qcc_agree_check(case_id: str = "") -> dict:
    """v0.7.39:检查当前 case_id 是否有 QCC 同意"""
    result = check_qcc_consent(case_id)
    return result


@router.get("/admin/qcc-agree/list")
def qcc_agree_list(x_admin_token: str = Header(default="")) -> dict:
    """v0.7.39:列所有 QCC 同意记录(后台)"""
    expected = os.environ.get("ZHXB_ADMIN_TOKEN") or os.environ.get("ADMIN_TOKEN") or "zhxb-admin-2026-demo"
    if x_admin_token != expected:
        raise HTTPException(401, "X-Admin-Token 不正确")
    items = _load_agreements()
    return {"ok": True, "count": len(items), "agreements": items}


@router.post("/v6/qcc/company/personnel")
def qcc_company_personnel(
    body: dict,
    x_admin_token: str = Header(default=""),
) -> dict:
    """v0.7.39:QCC 公司人员查询(同意闸门)"""
    expected = os.environ.get("ZHXB_ADMIN_TOKEN") or os.environ.get("ADMIN_TOKEN") or "zhxb-admin-2026-demo"
    if x_admin_token != expected:
        raise HTTPException(401, "X-Admin-Token 不正确")
    case_id = body.get("case_id", "")
    consent = check_qcc_consent(case_id)
    if not consent.get("agreed"):
        raise HTTPException(403, consent.get("message", "QCC 同意缺失"))
    company_name = body.get("company_name", "").strip()
    if not company_name or len(company_name) < 4:
        raise HTTPException(400, "company_name 至少 4 个字")
    authorization = issue_admin_authorization(
        actor="admin:supplement",
        purpose="admin_supplement",
        case_id=case_id,
        server_plan="pro",
    )
    gateway_result = ProviderGateway.execute(
        dataset_id="company_detail",
        subject_key=company_name,
        case_id=case_id,
        actor="admin:supplement",
        purpose="admin_supplement",
        company_name=company_name,
        tier="pro",
        metadata={
            "provider_override": "qcc_mcp",
            "query_version": "qcc-personnel:" + str(consent.get("expires_at") or "active"),
        },
        admin_authorization=authorization,
    )
    if not gateway_result.ok:
        raise HTTPException(409, {
            "error": gateway_result.error_code or "PROVIDER_FAILED",
            "message": gateway_result.error or f"QCC 没找到公司:{company_name}",
        })
    return {
        "ok": True,
        "case_id": case_id,
        "consent": consent,
        "data": gateway_result.data,
        "data_source": gateway_result.source or "qcc_mcp",
        "trace": gateway_result.metadata,
    }
