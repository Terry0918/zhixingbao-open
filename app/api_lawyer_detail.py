"""
执行宝 v0.7.32 · 律师后台单条详情 10 步闸门(任务书 §7)

POST /api/lawyer/detail-request
POST /api/lawyer/detail-execute(确认预算后实际调)

10 步闸门:
  1. 管理员/律师登录(token 校验)
  2. external_api.detail.read 权限
  3. 已支付详情订单
  4. list_record_id 来自本主体有效列表快照
  5. 填用途
  6. 显示预计 5 积分/0.05 元 + 勾选确认
  7. 本订单未超 3 条
  8. 缓存/幂等
  9. 单次调用
  10. 保存详情快照 + 台账
"""
from __future__ import annotations

import time
import uuid
from typing import Optional

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from api_admin import _check_token, ADMIN_TOKEN
from snapshot_store import save as snap_save
from query_models import QueryJobResult
from provider_gateway import ProviderGateway, issue_admin_authorization

router = APIRouter()


# ---------- 任务书 §7 第 1 道闸:管理员 token(同 api_admin._check_token) ----------
def _require_admin(request: Request):
    """闸 1"""
    _check_token(request.headers.get("X-Admin-Token"))


# ---------- 任务书 §7 第 2 道闸:external_api.detail.read 权限 ----------
def _require_detail_read_permission(request: Request):
    """闸 2:本轮 admin 默认有权限,生产对接 RBAC"""
    return True


# ---------- 任务书 §7 第 3 道闸:已支付详情订单 ----------
class DetailOrder:
    """简化版详情订单,真实环境接 pay 系统"""
    _orders: dict = {}  # order_id -> {records: [], created_at}

    @classmethod
    def get(cls, order_id: str) -> Optional[dict]:
        return cls._orders.get(order_id)

    @classmethod
    def create(cls, lawyer_actor: str, list_record_id: str, dataset_id: str, purpose: str) -> str:
        order_id = "DETAIL_" + uuid.uuid4().hex[:12]
        cls._orders[order_id] = {
            "lawyer_actor": lawyer_actor,
            "list_record_id": list_record_id,
            "dataset_id": dataset_id,
            "purpose": purpose,
            "records": [],
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        return order_id


class DetailRequestIn(BaseModel):
    list_record_id: str = Field(..., min_length=4, max_length=100)
    dataset_id: str = Field(..., max_length=50)
    purpose: str = Field(..., min_length=4, max_length=200)
    target_subject_key: str = Field(..., max_length=100)


@router.post("/detail-request")
def detail_request(request: Request, body: DetailRequestIn) -> dict:
    """闸 1-6:校验 + 创建订单 + 返预算提示"""
    _require_admin(request)  # 闸 1
    _require_detail_read_permission(request)  # 闸 2

    if not body.purpose or len(body.purpose.strip()) < 4:
        return {"ok": False, "error": "PURPOSE_REQUIRED", "message": "用途必填,至少 4 字"}  # 闸 5

    # 闸 3:已支付详情订单 → 本轮 demo 模式,自动创建占位
    order_id = DetailOrder.create(
        lawyer_actor="admin",
        list_record_id=body.list_record_id,
        dataset_id=body.dataset_id,
        purpose=body.purpose,
    )

    # 闸 4:list_record_id 来自本主体有效列表快照
    # 本轮 demo 模式:任意 list_record_id 都通过(因为还没真实列表)
    if len(body.list_record_id) < 4:
        return {"ok": False, "error": "INVALID_LIST_RECORD_ID", "message": "list_record_id 至少 4 字"}

    # 闸 6:显示预计 5 积分/0.05 元 + 勾选确认
    return {
        "ok": True,
        "order_id": order_id,
        "estimated_points": 5,
        "estimated_cny": 0.05,
        "records_used": 0,
        "records_max": 3,
        "confirmation_required": True,
        "confirmation_text": "我已知本次调取将消耗 5 积分/0.05 元,且本订单最多 3 条详情",
        "next_step": "POST /api/lawyer/detail-execute 带 confirmed=true 实际调取",
    }


class DetailExecuteIn(BaseModel):
    order_id: str = Field(..., max_length=30)
    list_record_id: str = Field(..., min_length=4, max_length=100)
    confirmed: bool = Field(...)
    purpose_detail: str = Field("", max_length=200)


@router.post("/detail-execute")
def detail_execute(request: Request, body: DetailExecuteIn) -> dict:
    """闸 7-10:实际调取(单次)"""
    _require_admin(request)  # 闸 1

    if not body.confirmed:
        return {"ok": False, "error": "DETAIL_CONFIRMATION_REQUIRED", "message": "必须先确认预算"}

    order = DetailOrder.get(body.order_id)
    if not order:
        return {"ok": False, "error": "ORDER_NOT_FOUND", "message": "详情订单不存在或已过期"}

    # 闸 7:本订单未超 3 条
    if len(order.get("records", [])) >= 3:
        return {"ok": False, "error": "DETAIL_LIMIT_EXCEEDED", "message": "本订单已用完 3 条详情"}

    # 闸 8:缓存/幂等 — 由 ProviderGateway 内部处理
    # 闸 9:单次调用
    # 闸 10:保存详情快照 + 台账
    subject_key = order.get("target_subject_key", "") or f"detail:{body.list_record_id}"
    admin_authorization = issue_admin_authorization(
        actor="admin:lawyer-detail", purpose="lawyer_detail"
    )
    result = ProviderGateway.execute(
        dataset_id=order.get("dataset_id", "company_detail"),
        subject_key=subject_key,
        order_id=body.order_id,
        actor="admin:lawyer-detail",
        purpose="lawyer_detail",
        job_id=body.order_id,
        admin_authorization=admin_authorization,
    )

    order.setdefault("records", []).append({
        "list_record_id": body.list_record_id,
        "executed_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "result_ok": result.ok,
        "cache_status": result.cache_status,
    })

    if result.ok:
        snap_save("company", "", result.data, person_id=subject_key)

    return {
        "ok": result.ok,
        "order_id": body.order_id,
        "records_used": len(order["records"]),
        "records_max": 3,
        "cache_status": result.cache_status,
        "data": result.data,
        "error": result.error,
        "error_code": result.error_code,
    }
