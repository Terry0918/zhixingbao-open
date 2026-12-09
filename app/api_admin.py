# -*- coding: utf-8 -*-
"""
执行宝 · 律师管理后台 API(v0.3 · 生产化可部署)

- /api/admin/login:邮箱 + 密码换取 admin token(演示版:固定 ADMIN_TOKEN)
- /api/admin/stats:总览统计(案件 / 订单 / 报告 / 预约 / 升级 / 律师数)
- /api/admin/cases:案件列表(分页)
- /api/admin/orders:订单列表
- /api/admin/reports:报告列表(双键 case_id+plan)
- /api/admin/consultations:预约列表
- /api/admin/upgrades:升级记录
- /api/admin/beta-lawyers:内测律师列表 / 启停 / 补全
- /api/admin/audit:操作审计(简单日志,落 SQLite)

铁律:
- 所有 admin 接口校验 X-Admin-Token
- 案件 / 订单的 PII(id_card / phone)返回前调用 pii_mask
- 越权防护:订单与案件跨归属时单独标注
"""
from __future__ import annotations

import os
import time
import uuid
from typing import Optional

from fastapi import APIRouter, Header, HTTPException, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field
from provider_gateway import ProviderGateway, issue_admin_authorization
from runtime_paths import runtime_path

from store import (
    BETA_LAWYER_STORE,
    CASE_STORE,
    CONSULT_STORE,
    ORDER_STORE,
    REPORT_STORE,
    SERVICE_ENTITLEMENT_STORE,
    UPGRADE_STORE,
    persist_lawyer,
    persist_order,
    pii_mask,
)
from service_entitlements import EntitlementTransitionError, transition_entitlement

router = APIRouter()


@router.post("/beta-codes")
def create_beta_code_admin(body: dict, x_admin_token: Optional[str] = Header(None)) -> dict:
    _check_token(x_admin_token)
    from api_pay import BetaCodeCreateIn, generate_beta_code
    return generate_beta_code(BetaCodeCreateIn(**body), x_admin_token=x_admin_token or "")


@router.get("/beta-codes")
def list_beta_codes_admin(x_admin_token: Optional[str] = Header(None)) -> dict:
    _check_token(x_admin_token)
    from api_pay import list_beta_codes
    return list_beta_codes(x_admin_token=x_admin_token or "")


@router.post("/beta-codes/revoke")
def revoke_beta_code_admin(body: dict, x_admin_token: Optional[str] = Header(None)) -> dict:
    _check_token(x_admin_token)
    from api_pay import BetaCodeRevokeIn, revoke_beta_code
    return revoke_beta_code(BetaCodeRevokeIn(**body), x_admin_token=x_admin_token or "")


class ApiLedgerAdjustmentIn(BaseModel):
    original_ledger_id: str = Field(..., min_length=5, max_length=80)
    actual_points: Optional[float] = None
    actual_cny: Optional[float] = None
    reason: str = Field(..., min_length=3, max_length=300)
    operator: str = Field(..., min_length=2, max_length=80)
    supplier_bill_ref: str = Field("", max_length=120)


class PaymentReviewIn(BaseModel):
    confirmed_amount: Optional[float] = Field(None, ge=0)
    reviewer: str = Field(..., min_length=1, max_length=50)
    reason: str = Field("", max_length=300)

# 演示版:固定 token;生产改 KMS / JWT(留 TODO)
# v0.8.0:环境变量名统一——优先 ZHXB_ADMIN_TOKEN,回退 ADMIN_TOKEN(与 .env / api_qcc 对齐)
ADMIN_TOKEN = os.environ.get("ZHXB_ADMIN_TOKEN") or os.environ.get("ADMIN_TOKEN") or "zhxb-admin-2026-demo"

# v0.4:脱敏开关(per-request,默认 True;前端 toggle 切换)
# 实现方式:通过 header X-Show-Raw: 1 关闭脱敏(只对授权后台开放)


def _check_token(x_admin_token: Optional[str]) -> None:
    if not x_admin_token or x_admin_token != ADMIN_TOKEN:
        raise HTTPException(401, "管理员 token 无效")


def _wants_raw(x_show_raw: Optional[str]) -> bool:
    """脱敏开关:返回 True 时返回原始数据(只对授权后台开放)"""
    return (x_show_raw or "").lower() in ("1", "true", "yes")


# v0.3:简单审计日志(内存,服务重启即丢;生产改 PG)
_AUDIT_LOG: list[dict] = []

# v1.2.0 B4c:审计持久化 — app/data/audit_log.jsonl 追加写(轻量,重启不丢)
from pathlib import Path as _Path  # noqa: E402
_AUDIT_FILE = runtime_path("audit_log.jsonl")


def _audit(action: str, payload: dict) -> None:
    import json as _json
    rec = {"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "ts_epoch": int(time.time()), "action": action, **payload}
    _AUDIT_LOG.append(rec)
    # 保留最近 200 条
    if len(_AUDIT_LOG) > 200:
        del _AUDIT_LOG[:-200]
    try:
        with _AUDIT_FILE.open("a", encoding="utf-8") as f:
            f.write(_json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass  # 审计写盘失败不阻断业务


def _audit_read(limit: int) -> list:
    """读 audit_log.jsonl 最近 limit 条(倒序);文件不存在回落内存日志"""
    import json as _json
    if _AUDIT_FILE.exists():
        try:
            lines = _AUDIT_FILE.read_bytes().decode("utf-8-sig", errors="replace").splitlines()
            recs = []
            for line in lines[-limit:]:
                line = line.strip()
                if not line:
                    continue
                try:
                    recs.append(_json.loads(line))
                except Exception:
                    continue
            return recs[::-1]
        except Exception:
            pass
    return _AUDIT_LOG[-limit:][::-1]


# v0.7.24: 供应商运行时切换(全局热开关,内存 + .env 同步)
# 实际生产应该落 SQLite + 跟 QueryOrchestrator 联动,这里 v0.7.24 最小版
_PROVIDER_RUNTIME: dict = {
    "qcc": {"enabled": True, "default": True, "live_certified": True, "note": "企查查 9 端点 MCP,已验真(2026-07-22 24 次均扣 1 分),主用"},
    "jingxian": {"enabled": True, "default": False, "live_certified": True, "note": "鲸海新市场 REST 2026-07-23 示例律师已跑通(信宜合作社),kqdaas.com + simple header + requests,备用"},
    "jinghai_mcp": {"enabled": False, "default": False, "live_certified": False, "note": "鲸海 MCP 握手成功 71 工具,未验计费,备用"},
}


def _provider_get(name: str) -> dict:
    return _PROVIDER_RUNTIME.get(name, {"enabled": False, "default": False, "live_certified": False, "note": "未知"})


def _provider_set(name: str, *, enabled: bool = None, live_certified: bool = None, note: str = None) -> dict:
    p = _PROVIDER_RUNTIME.setdefault(name, {"enabled": False, "default": False, "live_certified": False, "note": ""})
    if enabled is not None:
        p["enabled"] = bool(enabled)
    if live_certified is not None:
        p["live_certified"] = bool(live_certified)
    if note is not None:
        p["note"] = note
    p["updated_at"] = int(time.time())
    return p


class ProviderToggleIn(BaseModel):
    provider: str = Field(..., min_length=2, max_length=30)
    enabled: Optional[bool] = None
    live_certified: Optional[bool] = None
    note: Optional[str] = Field(None, max_length=300)


@router.get("/provider/status")
def provider_status(x_admin_token: Optional[str] = Header(None)) -> dict:
    """v0.7.22: 返回所有供应商的运行时状态(全局热开关)
    admin.html 通过 GET /api/admin/provider/status 展示 toggle 按钮
    """
    _check_token(x_admin_token)
    return {
        "providers": _PROVIDER_RUNTIME,
        "active_default": "qcc",  # 当前默认供应商(已验真,主用)
        "switchable": ["qcc", "jingxian"],  # 示例律师可在后台切换
        "ts": int(time.time()),
    }


@router.post("/provider/toggle")
def provider_toggle(body: ProviderToggleIn, x_admin_token: Optional[str] = Header(None)) -> dict:
    """v0.7.22: 示例律师后台手动切换供应商启用状态
    注意: 不触发任何外部 API 调用,只更新内存 + 写审计
    已生成的快照/报告不重跑,仅影响未开始查询
    """
    _check_token(x_admin_token)
    if body.provider not in ("qcc", "jingxian", "jinghai_mcp"):
        raise HTTPException(400, f"unknown provider: {body.provider}")
    before = _provider_get(body.provider)
    after = _provider_set(
        body.provider,
        enabled=body.enabled,
        live_certified=body.live_certified,
        note=body.note,
    )
    _audit("provider_toggle", {
        "provider": body.provider,
        "before": before,
        "after": after,
        "operator": "admin",
    })
    return {"ok": True, "provider": body.provider, "before": before, "after": after}


@router.get("/api-ledger")
def api_ledger_list(
    x_admin_token: Optional[str] = Header(None),
    limit: int = Query(100, ge=1, le=1000), offset: int = Query(0, ge=0),
    provider: str = Query("", max_length=40), reconciliation_status: str = Query("", max_length=30),
) -> dict:
    _check_token(x_admin_token)
    from external_api_ledger import list_rows, summary
    return {"summary": summary(), "items": list_rows(limit, offset, provider, reconciliation_status)}


@router.get("/api-ledger/export")
def api_ledger_export(
    x_admin_token: Optional[str] = Header(None), provider: str = Query("", max_length=40),
    reconciliation_status: str = Query("", max_length=30),
):
    _check_token(x_admin_token)
    from external_api_ledger import export_csv
    data = export_csv(provider, reconciliation_status)
    _audit("api_ledger_export", {"provider": provider, "status": reconciliation_status})
    return Response(data, media_type="text/csv; charset=utf-8", headers={
        "Content-Disposition": f'attachment; filename="external_api_ledger_{int(time.time())}.csv"'
    })


@router.post("/api-ledger/adjust")
def api_ledger_adjust(body: ApiLedgerAdjustmentIn, x_admin_token: Optional[str] = Header(None)) -> dict:
    _check_token(x_admin_token)
    from external_api_ledger import append_adjustment
    try:
        adjustment_id = append_adjustment(
            body.original_ledger_id, actual_points=body.actual_points, actual_cny=body.actual_cny,
            reason=body.reason, operator=body.operator, supplier_bill_ref=body.supplier_bill_ref,
        )
    except (KeyError, ValueError) as exc:
        raise HTTPException(400, str(exc))
    _audit("api_ledger_adjust", {"original": body.original_ledger_id, "adjustment": adjustment_id, "operator": body.operator})
    return {"ok": True, "adjustment_id": adjustment_id, "original_ledger_id": body.original_ledger_id}


@router.post("/api-ledger/reconcile/qcc-csv")
async def api_ledger_reconcile_qcc_csv(
    request: Request, x_admin_token: Optional[str] = Header(None),
    x_filename: str = Header("qcc_consumption.csv"), x_operator: str = Header("admin"),
) -> dict:
    _check_token(x_admin_token)
    content = await request.body()
    if not content or len(content) > 5 * 1024 * 1024:
        raise HTTPException(400, "账单文件为空或超过 5MB")
    from external_api_ledger import reconcile_qcc_csv
    result = reconcile_qcc_csv(content, x_filename[:120], x_operator[:80])
    _audit("api_ledger_reconcile_qcc_csv", {"filename": x_filename, "matched": len(result["matched"]), "unmatched": len(result["unmatched"])})
    return {"ok": True, **result}


@router.get("/stats")
def stats(x_admin_token: Optional[str] = Header(None)) -> dict:
    _check_token(x_admin_token)
    return {
        "cases": len(CASE_STORE),
        "orders": len(ORDER_STORE),
        "reports": len(REPORT_STORE),
        "consultations": len(CONSULT_STORE),
        "upgrades": len(UPGRADE_STORE),
        "beta_lawyers": sum(1 for x in BETA_LAWYER_STORE.values() if x.get("active", True)),
        "ts": int(time.time()),
    }


def _summarize_case(case_id: str, c: dict, raw: bool = False) -> dict:
    """脱敏 + 摘要

    case_id 优先用 store 字典的 key(权威),再 fallback 到 payload 里的 case_id 字段
    raw=True 时返回原始姓名/电话(只对授权后台开放,通过 X-Show-Raw header 触发)
    """
    cn = c.get("client_name", "")
    cp = c.get("client_phone") or c.get("phone") or ""
    return {
        "case_id": case_id or c.get("case_id") or c.get("clue_id"),
        "client_name": cn if raw else pii_mask(cn, "name"),
        "client_phone": cp if raw else pii_mask(cp, "phone"),
        "client_note": c.get("client_note"),
        "case_type": c.get("case_type"),
        "stage": c.get("stage"),
        "amount": c.get("amount"),
        "subject_name": c.get("subject_name") or c.get("company_name") or c.get("person_name"),
        "credit_code": c.get("credit_code"),
        "received_at": c.get("received_at"),
        "refusal_hits": (c.get("assessment") or {}).get("refusal_hits", 0),
        "lead_captured": c.get("lead_captured", False),
        "status": c.get("status"),
        "plan": c.get("plan"),
    }


@router.get("/cases")
def list_cases(
    x_admin_token: Optional[str] = Header(None),
    x_show_raw: Optional[str] = Header(None),
    status: str = Query("", max_length=40, description="v1.1.0 A1:按案件状态过滤(如 identity_received/assessed)"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
) -> dict:
    _check_token(x_admin_token)
    raw = _wants_raw(x_show_raw)
    items = list(CASE_STORE.items())
    if status:
        items = [x for x in items if (x[1].get("status") or "") == status]
    items.sort(key=lambda x: x[1].get("received_at") or "", reverse=True)
    return {"total": len(items), "raw_mode": raw, "items": [_summarize_case(cid, c, raw=raw) for cid, c in items[offset:offset + limit]]}


def _summarize_order(o: dict, path_case_id: Optional[str] = None) -> dict:
    cross = path_case_id is not None and o.get("case_id") != path_case_id
    # v1.1.0 A2:关联案件补主体名/客户名,后台一眼看清是谁的单
    case = CASE_STORE.get(o.get("case_id") or "") or {}
    return {
        "order_id": o.get("order_id"),
        "case_id": o.get("case_id"),
        "sku": o.get("sku"),
        "plan_name": o.get("plan_name"),
        "plan": o.get("plan"),
        "status": o.get("status"),
        "price": o.get("price"),
        "created_at": o.get("created_at"),
        "parent_order_id": o.get("parent_order_id"),
        "cross_case_warning": cross,
        "subject_name": case.get("subject_name") or case.get("company_name") or case.get("person_name") or "",
        "client_name": case.get("client_name") or "",
    }


@router.get("/orders")
def list_orders(
    x_admin_token: Optional[str] = Header(None),
    case_id: Optional[str] = None,
    plan: str = Query("", max_length=30, description="v1.1.0 A1:按档位过滤 basic/pro/lawyer_consult"),
    status: str = Query("", max_length=30, description="v1.1.0 A1:按状态过滤 paid/pending_demo/succeeded"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
) -> dict:
    _check_token(x_admin_token)
    items = [o for o in ORDER_STORE.values() if not case_id or o.get("case_id") == case_id]
    if plan:
        items = [o for o in items if (o.get("plan") or "") == plan]
    if status:
        items = [o for o in items if (o.get("status") or "") == status]
    items.sort(key=lambda x: x.get("created_at") or 0, reverse=True)
    return {
        "total": len(items),
        "items": [_summarize_order(o, path_case_id=case_id) for o in items[offset:offset + limit]],
    }


@router.post("/orders/{order_id}/approve")
def approve_order(
    order_id: str,
    body: PaymentReviewIn,
    x_admin_token: Optional[str] = Header(None),
) -> dict:
    _check_token(x_admin_token)
    from api_pay import review_payment
    order = review_payment(
        order_id,
        action="approve",
        confirmed_amount=body.confirmed_amount,
        reviewer=body.reviewer,
    )
    _audit("payment_approved", {
        "order_id": order_id,
        "case_id": order.get("case_id"),
        "amount": order.get("confirmed_amount"),
        "reviewer": body.reviewer,
    })
    return {"ok": True, **_summarize_order(order)}


@router.post("/orders/{order_id}/reject")
def reject_order(
    order_id: str,
    body: PaymentReviewIn,
    x_admin_token: Optional[str] = Header(None),
) -> dict:
    _check_token(x_admin_token)
    from api_pay import review_payment
    order = review_payment(
        order_id,
        action="reject",
        confirmed_amount=None,
        reviewer=body.reviewer,
        reason=body.reason,
    )
    _audit("payment_rejected", {
        "order_id": order_id,
        "case_id": order.get("case_id"),
        "reason": body.reason,
        "reviewer": body.reviewer,
    })
    return {"ok": True, **_summarize_order(order), "rejection_reason": order.get("rejection_reason")}


@router.get("/reports")
def list_reports(
    x_admin_token: Optional[str] = Header(None),
    case_id: Optional[str] = None,
    plan: str = Query("", max_length=30, description="v1.1.0 A1:按档位过滤 basic/pro/preview"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
) -> dict:
    _check_token(x_admin_token)
    items = []
    for (cid, p), r in REPORT_STORE.items():
        if case_id and cid != case_id:
            continue
        if plan and p != plan:
            continue
        # v1.1.0 A2:补主体名/金额/状态(金额状态取该案件最新订单)
        case = CASE_STORE.get(cid) or {}
        case_orders = [o for o in ORDER_STORE.values() if o.get("case_id") == cid]
        latest_order = max(case_orders, key=lambda x: x.get("created_at") or 0, default=None) or {}
        items.append({
            "case_id": cid,
            "plan": p,
            "client_name": pii_mask(r.get("client_name", ""), "name"),
            "subject_name": case.get("subject_name") or case.get("company_name") or case.get("person_name")
                            or (r.get("subject") or {}).get("current_name")
                            or (r.get("report_meta") or {}).get("subject_name") or "",
            "price": latest_order.get("price"),
            "order_status": latest_order.get("status"),
            "queried_at": r.get("queried_at"),
            "created_at": r.get("created_at") or latest_order.get("created_at"),
            "risk_count": sum(v.get("count", 0) for v in (r.get("risk_counts") or {}).values()),
        })
    items.sort(key=lambda x: (x.get("case_id") or "", x.get("plan") or ""))
    return {"total": len(items), "items": items[offset:offset + limit]}


@router.get("/consultations")
def list_consultations(
    x_admin_token: Optional[str] = Header(None),
    date: str = Query("", max_length=20, description="v1.1.0 A1:按日期过滤 YYYY-MM-DD(匹配创建日期或预约时段)"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
) -> dict:
    _check_token(x_admin_token)
    pool = CONSULT_STORE
    if date:
        def _hit(c: dict) -> bool:
            ts = c.get("created_at")
            try:
                from datetime import datetime as _dt
                if ts and _dt.fromtimestamp(int(ts)).strftime("%Y-%m-%d") == date:
                    return True
            except Exception:
                pass
            return date in str(c.get("preferred_time") or "")
        pool = [c for c in CONSULT_STORE if _hit(c)]
    items = []
    for c in pool[offset:offset + limit]:
        items.append({
            "booking_id": c.get("booking_id"),
            "case_id": c.get("case_id"),
            "order_id": c.get("order_id"),
            "name": pii_mask(c.get("name", ""), "name"),
            "phone": pii_mask(c.get("phone", ""), "phone"),
            "preferred_time": c.get("preferred_time"),
            "location": c.get("location"),
            "created_at": c.get("created_at"),
        })
    return {"total": len(pool), "items": items}


class ServiceEntitlementUpdateIn(BaseModel):
    status: str = Field(..., pattern=r"^(available|booked|completed|cancelled|expired)$")
    delivery_summary: str = Field("", max_length=1000)
    internal_note: str = Field("", max_length=1000)
    appointment_id: str = Field("", max_length=80)


def _admin_entitlement(item: dict) -> dict:
    payload = dict(item.get("payload") or {})
    return {
        "entitlement_id": item.get("entitlement_id"),
        "case_id": item.get("case_id"),
        "source_order_id": item.get("source_order_id"),
        "entitlement_type": item.get("entitlement_type"),
        "status": item.get("status"),
        "expires_at": item.get("expires_at"),
        "completed_at": item.get("completed_at"),
        "appointment_id": payload.get("appointment_id", ""),
        "delivery_summary": payload.get("delivery_summary", ""),
        "internal_note": item.get("internal_note", ""),
        "updated_at": item.get("updated_at"),
    }


@router.get("/service-entitlements")
def list_service_entitlements(
    x_admin_token: Optional[str] = Header(None),
    status: str = Query("", max_length=20),
    kind: str = Query("", max_length=20),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
) -> dict:
    _check_token(x_admin_token)
    kind_value = kind if isinstance(kind, str) else ""
    items = [
        item for item in SERVICE_ENTITLEMENT_STORE.values()
        if not status or item.get("status") == status
    ]
    if kind_value == "consultation":
        items = [
            item for item in items
            if str(item.get("entitlement_type") or "").startswith(("consult:", "strategy:"))
        ]
    elif kind_value:
        raise HTTPException(400, "不支持的权益类型筛选")
    items.sort(key=lambda item: int(item.get("updated_at") or 0), reverse=True)
    return {"total": len(items), "items": [_admin_entitlement(item) for item in items[offset:offset + limit]]}


@router.post("/service-entitlements/{entitlement_id}/transition")
def update_service_entitlement(
    entitlement_id: str,
    body: ServiceEntitlementUpdateIn,
    x_admin_token: Optional[str] = Header(None),
) -> dict:
    _check_token(x_admin_token)
    try:
        updated = transition_entitlement(
            entitlement_id,
            body.status,
            delivery_summary=body.delivery_summary,
            internal_note=body.internal_note,
            appointment_id=body.appointment_id,
        )
    except EntitlementTransitionError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    _audit("service_entitlement_transition", {
        "entitlement_id": entitlement_id,
        "case_id": updated.get("case_id"),
        "status": updated.get("status"),
    })
    return _admin_entitlement(updated)


@router.get("/upgrades")
def list_upgrades(
    x_admin_token: Optional[str] = Header(None),
    limit: int = Query(50, ge=1, le=200),
) -> dict:
    _check_token(x_admin_token)
    items = UPGRADE_STORE[:limit]
    return {"total": len(UPGRADE_STORE), "items": items}


@router.get("/beta-lawyers")
def list_beta_lawyers(x_admin_token: Optional[str] = Header(None)) -> dict:
    _check_token(x_admin_token)
    items = [
        {
            "phone": pii_mask(phone, "phone"),
            "name": pii_mask(p.get("name", ""), "name"),
            "firm": p.get("firm", ""),
            "role": p.get("role", "beta"),
            "active": p.get("active", True),
            "note": p.get("note", ""),
            "created_at": p.get("created_at"),
        }
        for phone, p in sorted(BETA_LAWYER_STORE.items())
    ]
    return {"total": len(items), "items": items}


class BetaLawyerIn(BaseModel):
    phone: str = Field(..., min_length=7, max_length=20)
    name: str = Field("", max_length=50)
    firm: str = Field("", max_length=100)
    role: str = Field("beta", max_length=20)
    note: str = Field("", max_length=200)
    active: bool = True


@router.post("/beta-lawyers")
def upsert_beta_lawyer(body: BetaLawyerIn, x_admin_token: Optional[str] = Header(None)) -> dict:
    _check_token(x_admin_token)
    payload = body.model_dump()
    payload["created_at"] = BETA_LAWYER_STORE.get(body.phone, {}).get("created_at") or int(time.time())
    persist_lawyer(body.phone, payload)
    _audit("beta_lawyer_upsert", {"phone": pii_mask(body.phone, "phone"), "role": body.role})
    return {"ok": True, "phone": pii_mask(body.phone, "phone")}


@router.get("/audit")
def get_audit(
    x_admin_token: Optional[str] = Header(None),
    limit: int = Query(100, ge=1, le=200),
) -> dict:
    _check_token(x_admin_token)
    return {"items": _audit_read(limit)}


# ---------- v1.2.0 B4b:登录门(带审计) ----------

class AdminLoginIn(BaseModel):
    token: str = Field(..., min_length=1, max_length=200)


@router.post("/login")
def admin_login(body: AdminLoginIn) -> dict:
    """B4b:后台登录门 — token 校验 + 成功/失败写审计。前端登录卡唯一入口。"""
    if body.token == ADMIN_TOKEN:
        _audit("admin_login", {"result": "ok"})
        return {"ok": True}
    _audit("admin_login", {"result": "fail"})
    raise HTTPException(401, "管理员 token 无效")


# ---------- v1.2.0 B4d:API key 连通性测试 ----------

class KeyTestIn(BaseModel):
    key: str = Field(..., min_length=3, max_length=40,
                     description="JINGXIAN_APP_ID | JINGXIAN_API_SECRET | QCC_TOKEN | JH_MCP_TOKEN")


@router.post("/settings/test-key")
def test_api_key(body: KeyTestIn, x_admin_token: Optional[str] = Header(None)) -> dict:
    """B4d:每个 key 旁的【测试连通】— 返回 成功/失败 + 业务状态码 + 耗时,写审计

    - 鲸海(JINGXIAN_*):受控 company_detail 调用(双闸:admin token + JINGXIAN_ALLOW_LIVE_TEST),¥0.05/次
    - QCC_TOKEN:get_company_by_query 试查"腾讯",1 积分
    - JH_MCP_TOKEN:MCP initialize 握手,0 费用
    """
    _check_token(x_admin_token)
    key = body.key.strip()
    if key not in ("JINGXIAN_APP_ID", "JINGXIAN_API_SECRET", "QCC_TOKEN", "JH_MCP_TOKEN"):
        raise HTTPException(400, f"不支持的 key:{key}")

    t0 = time.perf_counter()

    if key in ("JINGXIAN_APP_ID", "JINGXIAN_API_SECRET"):
        # 双闸:与 A7 补充查询同一 LIVE_TEST 铁律(未开闸 → 403 零费用)
        if os.environ.get("JINGXIAN_ALLOW_LIVE_TEST", "0") != "1":
            _audit("key_test", {"key": key, "result": "blocked", "reason": "AGENT_DIRECT_CALL_FORBIDDEN"})
            raise HTTPException(status_code=403, detail={
                "error": "AGENT_DIRECT_CALL_FORBIDDEN",
                "message": "真调开关 JINGXIAN_ALLOW_LIVE_TEST 未开启,连通测试已拦截(未产生任何费用)",
            })
        company = "示例印花材料有限公司"
        admin_authorization = issue_admin_authorization(
            actor="admin:key-test", purpose="admin_key_test"
        )
        gateway_result = ProviderGateway.execute(
            dataset_id="company_detail",
            subject_key=company,
            actor="admin:key-test",
            purpose="admin_key_test",
            company_name=company,
            tier="pro",
            metadata={"provider_override": "jinghai_rest"},
            admin_authorization=admin_authorization,
        )
        r = gateway_result.data if isinstance(gateway_result.data, dict) else {}
        if not gateway_result.ok:
            r = {**r, "found": False, "_reason": gateway_result.error, "data_source": gateway_result.source or "provider_error"}
        ms = int((time.perf_counter() - t0) * 1000)
        ok = bool(r.get("found"))
        out = {
            "ok": ok, "key": key, "provider": "jinghai_rest",
            "biz_status": ("found" if ok else "not_found"),
            "data_source": r.get("data_source", "live"),
            "cache_hit": r.get("_cache_hit", False),
            "duration_ms": ms,
            "cost_hint": "鲸海 company_detail ¥0.05(缓存命中 0)",
            "detail": r.get("_reason") or ("命中主体:" + str(r.get("company_name") or "幸运印花") if ok else "未命中"),
        }
        _audit("key_test", {"key": key, "result": "ok" if ok else "fail",
                            "provider": "jinghai_rest", "duration_ms": ms})
        return out

    if key == "QCC_TOKEN":
        token = os.environ.get("QCC_TOKEN", "").strip()
        if not token:
            _audit("key_test", {"key": key, "result": "fail", "reason": "QCC_TOKEN not set"})
            return {"ok": False, "key": key, "provider": "qcc", "biz_status": "no_token",
                    "duration_ms": int((time.perf_counter() - t0) * 1000),
                    "cost_hint": "0(未配置,未调用)", "detail": "QCC_TOKEN 未配置"}
        company = "腾讯科技（深圳）有限公司"
        admin_authorization = issue_admin_authorization(
            actor="admin:key-test", purpose="admin_key_test", server_plan="pro"
        )
        gateway_result = ProviderGateway.execute(
            dataset_id="company_detail",
            subject_key=company,
            actor="admin:key-test",
            purpose="admin_key_test",
            company_name=company,
            tier="pro",
            metadata={"provider_override": "qcc_mcp", "query_version": "qcc-key-test-v1"},
            admin_authorization=admin_authorization,
        )
        ms = int((time.perf_counter() - t0) * 1000)
        found = bool(
            gateway_result.ok
            and isinstance(gateway_result.data, dict)
            and gateway_result.data.get("found")
        )
        out = {
            "ok": found, "key": key, "provider": "qcc_mcp",
            "biz_status": "网关校验通过 · 命中" if found else "网关校验失败 · 未命中",
            "duration_ms": ms,
            "cost_hint": "QCC 企业与人员查询最多 6 积分；缓存命中 0",
            "detail": "试查腾讯科技（深圳）有限公司" + (
                "有返回" if found else f"失败:{gateway_result.error_code}"
            ),
        }
        _audit("key_test", {"key": key, "result": "ok" if out["ok"] else "fail",
                            "provider": "qcc", "duration_ms": ms})
        return out

    # JH_MCP_TOKEN:initialize 握手(0 费用)
    from mcp_clients import JH_MCP_URL, _call_sse
    token = os.environ.get("JH_MCP_TOKEN", "").strip()
    if not token:
        _audit("key_test", {"key": key, "result": "fail", "reason": "JH_MCP_TOKEN not set"})
        return {"ok": False, "key": key, "provider": "jh-mcp", "biz_status": "no_token",
                "duration_ms": int((time.perf_counter() - t0) * 1000),
                "cost_hint": "0(未配置,未调用)", "detail": "JH_MCP_TOKEN 未配置"}
    p = _call_sse(JH_MCP_URL, token, {
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                   "clientInfo": {"name": "zhxb-admin-keytest", "version": "1.2.0"}},
    })
    ms = int((time.perf_counter() - t0) * 1000)
    ok = bool(p and p.get("status") == 200)
    out = {
        "ok": ok, "key": key, "provider": "jh-mcp",
        "biz_status": (f"http {p['status']}" if p else "http null"),
        "duration_ms": ms,
        "cost_hint": "握手 0 费用",
        "detail": "MCP initialize 握手" + ("成功" if ok else "失败"),
    }
    _audit("key_test", {"key": key, "result": "ok" if ok else "fail",
                        "provider": "jh-mcp", "duration_ms": ms})
    return out


@router.get("/health")
def health(x_admin_token: Optional[str] = Header(None)) -> dict:
    _check_token(x_admin_token)
    return {"ok": True, "ts": int(time.time()), "audit_count": len(_AUDIT_LOG)}


# ======================================================================
# v0.4:卡点用户识别 / 数据导出 / 数据分析
# ======================================================================


def _build_case_summary_dict() -> dict[str, dict]:
    """case_id -> {client_*, has_orders, latest_order_plan, has_paid, has_consult, refusal_hits, ...}"""
    out: dict[str, dict] = {}
    for cid, c in CASE_STORE.items():
        # 找该 case 的订单
        case_orders = [o for o in ORDER_STORE.values() if o.get("case_id") == cid]
        latest_order = max(case_orders, key=lambda x: x.get("created_at") or 0, default=None)
        latest_plan = (latest_order or {}).get("plan", "none")
        paid_plans = {o.get("plan") for o in case_orders if o.get("status") in ("paid", "pending_demo", "succeeded")}
        # 卡点判定
        funnel_status = "no_order"  # 还没付过
        if paid_plans & {"lawyer_consult"}:
            funnel_status = "lawyer_consult_paid"  # 完整付费,VIP
        elif "pro" in paid_plans:
            funnel_status = "pro_paid"  # 已付 99 元
        elif "basic" in paid_plans:
            funnel_status = "basic_paid"  # 已付 49 元,可升 pro
            if latest_plan == "basic":
                funnel_status = "basic_stuck"  # 卡在 49 元,没升 pro
        # 是否有预约
        case_consults = [c for c in CONSULT_STORE if c.get("case_id") == cid]
        funnel_status = funnel_status + ("_consult_requested" if case_consults else "")
        out[cid] = {
            "case_id": cid,
            "client_name": c.get("client_name", ""),
            "client_phone": c.get("client_phone", ""),
            "client_note": c.get("client_note"),
            "subject_name": c.get("subject_name") or c.get("company_name") or c.get("person_name"),
            "credit_code": c.get("credit_code"),
            "case_type": c.get("case_type"),
            "stage": c.get("stage"),
            "amount": c.get("amount"),
            "received_at": c.get("received_at"),
            "refusal_hits": (c.get("assessment") or {}).get("refusal_hits", 0),
            "lead_captured": c.get("lead_captured", False),
            "funnel_status": funnel_status,
            "order_count": len(case_orders),
            "paid_plans": sorted(paid_plans),
            "latest_plan": latest_plan,
            "consult_count": len(case_consults),
        }
    return out


@router.get("/leads")
def list_leads(
    x_admin_token: Optional[str] = Header(None),
    x_show_raw: Optional[str] = Header(None),
    funnel: Optional[str] = Query(None, description="按 funnel_status 过滤:basic_paid/basic_stuck/no_order/pro_paid/lawyer_consult_paid"),
    limit: int = Query(100, ge=1, le=500),
) -> dict:
    """v0.4:销售线索 / 卡点用户列表

    排序:basic_stuck(最值钱) > basic_paid > no_order > pro_paid > lawyer_consult_paid
    """
    _check_token(x_admin_token)
    raw = _wants_raw(x_show_raw)
    s = _build_case_summary_dict()
    items = list(s.values())
    # 默认排序:卡点用户优先
    funnel_priority = {
        "basic_stuck_consult_requested": 0,
        "basic_stuck": 1,
        "basic_paid_consult_requested": 2,
        "basic_paid": 3,
        "no_order_consult_requested": 4,
        "no_order": 5,
        "pro_paid_consult_requested": 6,
        "pro_paid": 7,
        "lawyer_consult_paid_consult_requested": 8,
        "lawyer_consult_paid": 9,
    }
    items.sort(key=lambda x: (funnel_priority.get(x["funnel_status"], 99), -(x.get("received_at") and 0 or 0)))
    if funnel:
        items = [x for x in items if x["funnel_status"] == funnel]
    # 脱敏
    if not raw:
        for x in items:
            x["client_name"] = pii_mask(x["client_name"], "name")
            x["client_phone"] = pii_mask(x["client_phone"], "phone")
    return {"total": len(items), "raw_mode": raw, "items": items[:limit]}


@router.get("/funnel")
def get_funnel(
    x_admin_token: Optional[str] = Header(None),
    x_show_raw: Optional[str] = Header(None),
) -> dict:
    """v0.4:转化漏斗数据"""
    _check_token(x_admin_token)
    s = _build_case_summary_dict()
    by_status: dict[str, int] = {}
    for x in s.values():
        by_status[x["funnel_status"]] = by_status.get(x["funnel_status"], 0) + 1
    total = len(s)
    return {
        "total_cases": total,
        "by_funnel_status": by_status,
        "conversion": {
            "lead_captured": sum(1 for x in s.values() if x["lead_captured"]),
            "any_payment": sum(1 for x in s.values() if x["paid_plans"]),
            "pro_payment": sum(1 for x in s.values() if "pro" in x["paid_plans"]),
            "lawyer_consult": sum(1 for x in s.values() if "lawyer_consult" in x["paid_plans"]),
            "consult_requested": sum(1 for x in s.values() if x["funnel_status"].endswith("_consult_requested")),
        },
        "stuck_users": {
            "basic_stuck_no_consult": sum(1 for x in s.values() if x["funnel_status"] == "basic_stuck"),
            "basic_stuck_with_consult": sum(1 for x in s.values() if x["funnel_status"] == "basic_stuck_consult_requested"),
        },
    }


@router.get("/export")
def export_leads(
    x_admin_token: Optional[str] = Header(None),
    x_show_raw: Optional[str] = Header(None),
    funnel: Optional[str] = Query(None),
    format: str = Query("csv", description="csv | json"),
):
    """v0.4:导出销售线索 / 卡点用户

    默认 CSV(可直接 Excel 打开),header 行带中文列名
    """
    _check_token(x_admin_token)
    from fastapi.responses import Response
    raw = _wants_raw(x_show_raw)
    s = _build_case_summary_dict()
    items = list(s.values())
    if funnel:
        items = [x for x in items if x["funnel_status"] == funnel]
    items.sort(key=lambda x: x.get("received_at") or "", reverse=True)
    if not raw:
        for x in items:
            x["client_name"] = pii_mask(x["client_name"], "name")
            x["client_phone"] = pii_mask(x["client_phone"], "phone")
    if format == "json":
        return items
    # CSV
    import csv, io
    output = io.StringIO()
    # 写入 UTF-8 BOM(Excel 打开不乱码)
    output.write("\ufeff")
    writer = csv.writer(output)
    writer.writerow([
        "案件ID", "当事人姓名", "联系电话", "客户备注",
        "被执行主体", "统一社会信用代码", "案件类型", "阶段", "金额",
        "登记时间", "拒执命中", "卡点状态", "订单数", "已付档位", "最新档位", "预约数",
    ])
    for x in items:
        writer.writerow([
            x["case_id"], x["client_name"], x["client_phone"], x.get("client_note") or "",
            x.get("subject_name") or "", x.get("credit_code") or "", x.get("case_type") or "",
            x.get("stage") or "", x.get("amount") or "",
            x.get("received_at") or "", x.get("refusal_hits", 0),
            x["funnel_status"], x["order_count"], "|".join(x["paid_plans"]),
            x.get("latest_plan") or "", x.get("consult_count", 0),
        ])
    csv_data = output.getvalue()
    return Response(
        content=csv_data,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="zhxb_leads_{int(time.time())}.csv"'},
    )


# ======================================================================
# v1.1.0 管理后台全面升级(A3 案件详情 / A4 报告查看导出 / A5 站点设置 / A6 数据源 / A7 补充查询)
# ======================================================================

from store import DATA_DIR as _DATA_DIR  # noqa: E402
from version import APP_VERSION as _APP_VERSION  # noqa: E402


def _is_demo_case_id(case_id: str) -> bool:
    return (case_id or "").upper().startswith("DEMO")


def _admin_snapshot_for(case_id: str, case: Optional[dict]) -> Optional[dict]:
    """A3:案件详情快照解析 — 真实案件走 snapshot_for(credit_code 匹配);
    demo 案件(DEMO_demo_case_b 等)或 credit_code 命中幸运印花快照时读 subject_snapshot_demo_case_b.json"""
    import json as _json
    snap = None
    if case:
        try:
            from api_report import snapshot_for
            snap = snapshot_for(case)
        except Exception:
            snap = None
    if snap is None:
        p = _DATA_DIR / "subject_snapshot_demo_case_b.json"
        if p.exists():
            try:
                lucky = _json.loads(p.read_bytes().decode("utf-8-sig", errors="replace"))
            except Exception:
                lucky = None
            if isinstance(lucky, dict):
                norm = (case_id or "").lower()
                demo_hit = (any(k in norm for k in ("demo_case_b", "demo_case_a", "demo_case_a", "lucky"))
                            or "幸运印花" in (case_id or "") or "张三" in (case_id or ""))
                cc = (case or {}).get("credit_code")
                if demo_hit or (cc and cc == lucky.get("credit_code")):
                    snap = lucky
    return snap


def _mask_case_payload(case: dict, raw: bool) -> dict:
    """A3:完整 payload 返回前脱敏(除非 X-Show-Raw)"""
    if raw:
        return case
    masked = dict(case)
    for k in ("client_phone", "phone", "person_phone"):
        if masked.get(k):
            masked[k] = pii_mask(str(masked[k]), "phone")
    for k in ("id_card", "id_number", "person_id"):
        if masked.get(k):
            masked[k] = pii_mask(str(masked[k]), "idcard")
    if masked.get("client_name"):
        masked["client_name"] = pii_mask(str(masked["client_name"]), "name")
    return masked


@router.get("/cases/{case_id}/detail")
def case_detail(
    case_id: str,
    x_admin_token: Optional[str] = Header(None),
    x_show_raw: Optional[str] = Header(None),
) -> dict:
    """A3:案件细节视图(律师办案视角)— 完整 payload + 快照 7 类风险明细 + 关联订单/报告/预约"""
    _check_token(x_admin_token)
    raw = _wants_raw(x_show_raw)
    case = CASE_STORE.get(case_id)
    demo = False
    if case is None:
        if _is_demo_case_id(case_id):
            demo = True
            case = {
                "case_id": case_id,
                "client_name": "(demo 演示案件)",
                "subject_name": "示例印花材料有限公司",
                "case_type": "执行财产线索分析",
                "stage": "内测版 demo",
                "status": "demo",
                "note": "demo 案件不入库,详情读 subject_snapshot_demo_case_b.json",
            }
        else:
            raise HTTPException(404, "案件不存在")
    snap = _admin_snapshot_for(case_id, case if not demo else None)
    risk_sections: list = []
    company_brief: Optional[dict] = None
    if snap:
        try:
            from api_report import _v9_risk_sections
            risk_sections = _v9_risk_sections(snap)
        except Exception:
            risk_sections = []
        company_brief = snap.get("company") or None
    orders = [_summarize_order(o) for o in ORDER_STORE.values() if o.get("case_id") == case_id]
    orders.sort(key=lambda x: x.get("created_at") or 0, reverse=True)
    reports = [
        {"case_id": cid, "plan": p,
         "risk_count": sum(v.get("count", 0) for v in (r.get("risk_counts") or {}).values()),
         "queried_at": r.get("queried_at")}
        for (cid, p), r in REPORT_STORE.items() if cid == case_id
    ]
    consults = [
        {**c, "name": c.get("name", "") if raw else pii_mask(c.get("name", ""), "name"),
         "phone": c.get("phone", "") if raw else pii_mask(c.get("phone", ""), "phone")}
        for c in CONSULT_STORE if c.get("case_id") == case_id
    ]
    from site_config import get_active_provider
    return {
        "case_id": case_id,
        "demo": demo,
        "case": _mask_case_payload(case, raw),
        "snapshot": {
            "available": bool(snap),
            "queried_at": (snap or {}).get("queried_at"),
            "source": (snap or {}).get("source"),
            "company": company_brief,
            "risk_sections": risk_sections,
        },
        "orders": orders,
        "reports": reports,
        "consultations": consults,
        "supplement": {
            "provider": get_active_provider(),
            "live_enabled": os.environ.get("JINGXIAN_ALLOW_LIVE_TEST", "0") == "1",
            "cost_hint": "鲸海 ¥0.05/次 · QCC 6 积分/次 · seed_mock 免费",
        },
    }


def _adapt_for_print(r: dict, case_id: str, plan: str) -> dict:
    """A4:把存储版报告(build_report 旧结构)适配成 render_report_html 可渲染结构"""
    r2 = dict(r)
    if not r2.get("risk_sections") and isinstance(r2.get("risk_counts"), dict):
        # 旧结构 risk_counts 与 v9 risk_sections 条目同形(name/anchor/headers/fields/count/items)
        r2["risk_sections"] = list(r2["risk_counts"].values())
    if not r2.get("report_meta"):
        from site_config import get_config, get_public_config
        cfg = get_config()
        pub = get_public_config()
        case = CASE_STORE.get(case_id) or {}
        subject = r2.get("subject") or {}
        import datetime as _dt
        r2["report_meta"] = {
            "brand": pub["report_brand"],
            # v1.2.0 B5:自定义品牌抬头 → "{brand} · 报告标题"
            "brand_display": (f"{cfg.get('report_brand')} · 企业执行风险与财产尽调报告"
                              if cfg.get("report_brand") else pub["report_brand"]),
            "title": "企业执行风险与财产尽调报告",
            "subtitle": pub["report_subtitle"],
            "report_no": f"ZHB-{case_id}",
            "report_date": _dt.date.today().isoformat(),
            "subject_name": (case.get("subject_name") or case.get("company_name")
                             or subject.get("current_name") or case_id),
            "credit_code": case.get("credit_code") or r2.get("credit_code") or "—",
            "source_note": f"信源:{r2.get('data_source') or '企业公开信息授权查询通道'} · 数据日期:{r2.get('queried_at') or '—'}",
        }
    if not r2.get("lawyer_contact"):
        from api_report import _site_lawyer_contact
        r2["lawyer_contact"] = _site_lawyer_contact()
    if not r2.get("plan_name"):
        r2["plan_name"] = {"pro": "99元·完整执行分析报告", "basic": "49元·执行线索初筛报告"}.get(plan, plan)
    return r2


def _render_admin_report(case_id: str, plan: str) -> str:
    from report_html import render_report_html
    if _is_demo_case_id(case_id):
        r = REPORT_STORE.get((case_id, plan))
        if r is None:
            from api_report import get_demo_report
            r = get_demo_report(case_id=case_id, plan=plan)
    else:
        r = _build_verified_admin_report(case_id, plan)
    return render_report_html(_adapt_for_print(r, case_id, plan))


def _build_verified_admin_report(case_id: str, plan: str) -> dict:
    case = CASE_STORE.get(case_id)
    if not case:
        raise HTTPException(404, "报告不存在(案件无此档位报告)")
    from api_report import build_report, snapshot_for
    if snapshot_for(case) is None:
        raise HTTPException(
            status_code=409,
            detail={"code": "subject_not_verified", "message": "当前案件没有完整、匹配且可追溯的企业快照"},
        )
    return build_report(case_id, plan="pro" if plan == "pro" else "basic")


@router.get("/reports/{case_id}/{plan}/view")
def admin_report_view(
    case_id: str, plan: str,
    x_admin_token: Optional[str] = Header(None),
    token: Optional[str] = Query(None, description="window.open 场景用 query 传 token"),
):
    """A4:后台查看单个报告(新开页渲染,复用 v1.0.0 九节打印模板)"""
    _check_token(x_admin_token or token)
    html = _render_admin_report(case_id, plan)
    _audit("admin_report_view", {"case_id": case_id, "plan": plan})
    from fastapi.responses import HTMLResponse
    return HTMLResponse(html)


@router.get("/reports/{case_id}/{plan}/download")
def admin_report_download(
    case_id: str, plan: str,
    x_admin_token: Optional[str] = Header(None),
    token: Optional[str] = Query(None),
):
    """A4:后台导出单个报告(attachment 下载)"""
    _check_token(x_admin_token or token)
    html = _render_admin_report(case_id, plan)
    from urllib.parse import quote
    from fastapi.responses import HTMLResponse
    fname = f"执行宝报告_{case_id}_{plan}.html"
    _audit("admin_report_download", {"case_id": case_id, "plan": plan})
    return HTMLResponse(html, headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(fname)}"})


@router.get("/reports/{case_id}/{plan}/download.pdf")
def admin_report_download_pdf(
    case_id: str, plan: str,
    x_admin_token: Optional[str] = Header(None),
    token: Optional[str] = Query(None),
):
    """v1.2.0 B3:后台导出单个报告 PDF(attachment 下载)"""
    _check_token(x_admin_token or token)
    from urllib.parse import quote
    from report_pdf import normalize_report, pdf_filename, render_report_pdf
    if _is_demo_case_id(case_id):
        r = REPORT_STORE.get((case_id, plan))
        if r is None:
            from api_report import get_demo_report
            r = get_demo_report(case_id=case_id, plan=plan)
    else:
        r = _build_verified_admin_report(case_id, plan)
    r2 = normalize_report(_adapt_for_print(r, case_id, plan), case_id)
    pdf = render_report_pdf(r2)
    fname = pdf_filename((r2.get("report_meta") or {}).get("subject_name") or case_id)
    _audit("admin_report_download_pdf", {"case_id": case_id, "plan": plan})
    return Response(
        content=pdf,
        media_type="application/pdf",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(fname)}"},
    )


@router.get("/export/all")
def export_all(
    x_admin_token: Optional[str] = Header(None),
    token: Optional[str] = Query(None),
):
    """A4:导出全部 — reports + orders + consultations 全量打包单文件 JSON 下载"""
    _check_token(x_admin_token or token)
    import json as _json
    import datetime as _dt
    payload = {
        "exported_at": _dt.datetime.now().isoformat(timespec="seconds"),
        "app_version": _APP_VERSION,
        "reports": [
            {"case_id": cid, "plan": p, "payload": r}
            for (cid, p), r in REPORT_STORE.items()
        ],
        "orders": list(ORDER_STORE.values()),
        "consultations": list(CONSULT_STORE),
    }
    data = _json.dumps(payload, ensure_ascii=False, indent=2)
    _audit("admin_export_all", {"reports": len(payload["reports"]),
                                "orders": len(payload["orders"]),
                                "consultations": len(payload["consultations"])})
    return Response(
        content=data,
        media_type="application/json; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="zhxb_export_all_{int(time.time())}.json"'},
    )


# ---------- A5/A6 站点设置 ----------

class SettingsIn(BaseModel):
    lawyer_name: Optional[str] = Field(None, max_length=50)
    lawyer_phone: Optional[str] = Field(None, max_length=30)
    lawyer_wechat: Optional[str] = Field(None, max_length=60)
    lawyer_firm: Optional[str] = Field(None, max_length=100)
    report_subtitle: Optional[str] = Field(None, max_length=120)
    report_brand: Optional[str] = Field(None, max_length=120)
    payment_qr_url: Optional[str] = Field(None, max_length=200)
    provider: Optional[str] = Field(None, max_length=20)
    consult_slot_capacity: Optional[int] = Field(None, ge=1, le=100)


@router.get("/settings")
def get_settings(x_admin_token: Optional[str] = Header(None)) -> dict:
    """A5/A6:站点设置读取 — 品牌配置 + provider + key 状态(掩码)+ 台账摘要"""
    _check_token(x_admin_token)
    from site_config import PROVIDERS, get_active_provider, get_config, get_key_status
    from policy_loader import load_policy
    from external_api_ledger import summary as ledger_summary
    yaml_default = (load_policy().get("global") or {}).get("provider_default", "jinghai_rest")
    return {
        "config": get_config(),
        "provider_effective": get_active_provider(),
        "provider_yaml_default": yaml_default,
        "provider_options": list(PROVIDERS),
        "api_keys": get_key_status(),
        "ledger_summary": ledger_summary(),
    }


@router.put("/settings")
def put_settings(body: SettingsIn, x_admin_token: Optional[str] = Header(None)) -> dict:
    """A5/A6:站点设置写入(空字符串 = 回落默认)"""
    _check_token(x_admin_token)
    from site_config import get_active_provider, save_config
    patch = {k: v for k, v in body.model_dump().items() if v is not None}
    try:
        cfg = save_config(patch)
    except ValueError as e:
        raise HTTPException(400, str(e))
    _audit("settings_update", {"keys": sorted(patch.keys())})
    return {"ok": True, "config": cfg, "provider_effective": get_active_provider()}


@router.post("/settings/qr")
async def upload_qr(
    request: Request,
    x_admin_token: Optional[str] = Header(None),
    x_filename: str = Header("qr.jpg"),
) -> dict:
    """A5:律师二维码上传(raw body + X-Filename,限 2MB jpg/png)"""
    _check_token(x_admin_token)
    content = await request.body()
    from site_config import save_qr_image
    try:
        r = save_qr_image(content, x_filename[:120])
    except ValueError as e:
        raise HTTPException(400, str(e))
    _audit("settings_qr_upload", {"size": r["size"], "filename": x_filename[:120]})
    return r


@router.post("/settings/payment-qr")
async def upload_payment_qr(
    request: Request,
    x_admin_token: Optional[str] = Header(None),
    x_filename: str = Header("payment-qr.jpg"),
) -> dict:
    _check_token(x_admin_token)
    content = await request.body()
    from site_config import save_payment_qr_image
    try:
        result = save_payment_qr_image(content, x_filename[:120])
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    _audit("settings_payment_qr_upload", {"size": result["size"], "filename": x_filename[:120]})
    return result


class EnvKeyIn(BaseModel):
    key: str = Field(..., min_length=3, max_length=40)
    value: str = Field(..., min_length=4, max_length=300)


@router.post("/settings/env-key")
def write_env_key_ep(body: EnvKeyIn, x_admin_token: Optional[str] = Header(None)) -> dict:
    """A6:写 .env 指定 key(白名单,写前备份 .env.bak;永不回显完整 value)"""
    _check_token(x_admin_token)
    from site_config import write_env_key
    try:
        r = write_env_key(body.key, body.value)
    except ValueError as e:
        raise HTTPException(400, str(e))
    _audit("settings_env_key_write", {"key": body.key, "masked": r["masked"]})
    return {"ok": True, **r}


# ---------- A7 案件补充查询 ----------

class SupplementIn(BaseModel):
    provider: str = Field("", max_length=20, description="空 = 用站点设置的 provider;jinghai_rest/qcc_mcp/seed_mock")


@router.post("/cases/{case_id}/supplement")
def supplement_query(
    case_id: str,
    body: SupplementIn,
    request: Request,
    x_admin_token: Optional[str] = Header(None),
) -> dict:
    """A7:案件补充查询 — 双闸(LIVE_TEST 开关 + admin token)+ 每日上限 + 台账

    确认提示由前端弹窗完成:鲸海 ¥0.05/次、QCC 6 积分/次、seed_mock 免费。
    """
    _check_token(x_admin_token)  # 闸 2:admin token
    # 闸 1:与 /api/v6/jh/company/detail 同一 LIVE_TEST 铁律
    if os.environ.get("JINGXIAN_ALLOW_LIVE_TEST", "0") != "1":
        raise HTTPException(status_code=403, detail={
            "error": "AGENT_DIRECT_CALL_FORBIDDEN",
            "message": "真调开关 JINGXIAN_ALLOW_LIVE_TEST 未开启,补充查询已拦截(未产生任何费用)",
        })
    case = CASE_STORE.get(case_id)
    demo = False
    if case is None:
        if _is_demo_case_id(case_id):
            demo = True
        else:
            raise HTTPException(404, "案件不存在")
    company = (case or {}).get("subject_name") or (case or {}).get("company_name") or (case or {}).get("person_name")
    if not company:
        snap = _admin_snapshot_for(case_id, case)
        company = ((snap or {}).get("company") or {}).get("current_name") or ""
    if not company or len(company.strip()) < 4:
        raise HTTPException(400, "案件无可查询的主体名称")
    company = company.strip()

    from rate_limit import JH_QUERY_LIMIT_PER_DAY, check_daily_counter, get_real_ip, refund_daily_counter
    from site_config import PROVIDERS, get_active_provider
    provider = body.provider if body.provider in PROVIDERS else get_active_provider()
    ip = get_real_ip(request)
    allowed, remaining = check_daily_counter(ip, "jh_admin_supplement", JH_QUERY_LIMIT_PER_DAY)
    if not allowed:
        raise HTTPException(429, f"今日补充查询已达上限({JH_QUERY_LIMIT_PER_DAY} 次/日)")

    gateway_case_id = case_id if case is not None else ""
    admin_authorization = issue_admin_authorization(
        actor="admin:supplement", purpose="admin_supplement",
        case_id=gateway_case_id,
    )
    gateway_result = ProviderGateway.execute(
        dataset_id="company_detail",
        subject_key=company,
        case_id=gateway_case_id,
        actor="admin:supplement",
        purpose="admin_supplement",
        company_name=company,
        uscc=((case or {}).get("credit_code") or "").strip(),
        tier="pro",
        metadata={"provider_override": provider},
        admin_authorization=admin_authorization,
    )
    r = gateway_result.data if isinstance(gateway_result.data, dict) else {}
    if not gateway_result.ok:
        refund_daily_counter(ip, "jh_admin_supplement")
        r = {**r, "found": False, "_reason": gateway_result.error, "data_source": gateway_result.source or "provider_error"}
        _audit("supplement_query", {
            "case_id": case_id, "provider": provider, "company": company,
            "found": False, "error_code": gateway_result.error_code,
        })
        return {
            "ok": False,
            "error_code": gateway_result.error_code or "PROVIDER_ERROR",
            "message": gateway_result.error or "供应商查询失败",
            "case_id": case_id,
            "provider": provider,
            "found": False,
            "data_source": r.get("data_source", "provider_error"),
            "result": r,
        }
    cost_hint = {
        "qcc_mcp": "QCC get_company_by_query+get_key_personnel 6 积分(缓存命中 0)",
        "seed_mock": "seed_mock 演示模式,¥0",
    }.get(provider, "鲸海 REST company detail ¥0.05(缓存命中 0)")

    if r is None:
        refund_daily_counter(ip, "jh_admin_supplement")
        raise HTTPException(400, "主体名称无效")
    _audit("supplement_query", {"case_id": case_id, "provider": provider,
                                "company": company, "found": r.get("found"),
                                "cache_hit": r.get("_cache_hit", False)})
    return {
        "ok": True,
        "case_id": case_id,
        "demo": demo,
        "provider": provider,
        "company": company,
        "cost_hint": cost_hint,
        "remaining_today": remaining,
        "found": r.get("found", False),
        "data_source": r.get("data_source", "live"),
        "result": r,
    }
