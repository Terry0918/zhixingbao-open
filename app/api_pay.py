# -*- coding: utf-8 -*-
"""
执行宝 · 支付路由(内测版 v0.2)

v0.2 改动:
- 仅售 49 元(basic)与 99 元(pro)两档报告
- 删除 399/899 销售入口
- 新增 /api/pay/upgrade:补差价接口(50 元升 99)
- 新增 /api/consult/book:律师预约接口
- 新增 /api/pay/upgrade/quote:补差价报价查询
"""
from __future__ import annotations

import os
import hashlib
import json
import re
import secrets
import threading
import time
import uuid
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from functools import wraps
from pathlib import Path
from runtime_paths import runtime_path
from typing import Literal, Optional
from urllib.parse import urlencode

from fastapi import APIRouter, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.responses import PlainTextResponse, RedirectResponse
from pydantic import BaseModel, Field, model_validator

from store import (
    BETA_CODE_STORE,
    CASE_STORE,
    CONSULT_STORE,
    ORDER_STORE,
    REPORT_STORE,
    UPGRADE_STORE,
    persist_beta_code,
    persist_case,
    persist_consult,
    persist_order,
    persist_upgrade,
    redeem_beta_code_atomic,
)
from payment_epay import checkout_payload, config_status as epay_config_status, load_config as load_epay_config, verify_signature as verify_epay_signature
from report_jobs import ensure_report_job, enqueue_report_job
from product_catalog import (
    ProductAlreadyOwnedError,
    active_catalog_version,
    get_sku,
    public_catalog_items,
    quote_upgrade,
)
from service_entitlements import (
    EntitlementTransitionError,
    create_entitlements_for_paid_order,
    get_case_entitlements,
    transition_entitlement,
)

router = APIRouter()
consult_router = APIRouter()
_PAYMENT_LOCK = threading.RLock()
_PAYMENT_AUDIT_LOCK = threading.Lock()
_CONSULT_BOOKING_LOCK = threading.RLock()
_BETA_REDEEM_FAILURES: dict[str, list[int]] = {}
PAYMENT_PROOF_DIR = Path(os.environ.get(
    "ZHXB_PAYMENT_PROOF_DIR",
    runtime_path("payment_proofs"),
))
MAX_PROOF_BYTES = 5 * 1024 * 1024
ALLOWED_PROOF_TYPES = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
}


def _payment_audit(event: str, payload: dict) -> None:
    """Write a credential-free payment security event to the runtime ledger."""
    allowed = {
        "order_id", "reason", "payment_method", "reviewer", "idempotent",
        "channel_trade_no_sha256",
    }
    record = {
        "ts": int(time.time()),
        "event": event,
        **{key: payload[key] for key in allowed if key in payload},
    }
    audit_file = runtime_path("payment_audit.jsonl")
    audit_file.parent.mkdir(parents=True, exist_ok=True)
    with _PAYMENT_AUDIT_LOCK, audit_file.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")


def _is_expired(order: dict, now: Optional[int] = None) -> bool:
    expires_at = order.get("expires_at")
    return bool(expires_at and int(expires_at) <= (now or int(time.time())))


def _persist_order_candidate(order_id: str, candidate: dict) -> dict:
    """Expose a new in-memory order state only after persistence succeeds."""
    persist_order(order_id, candidate)
    ORDER_STORE[order_id] = candidate
    return candidate


def _expire_order(order_id: str, order: dict) -> None:
    candidate = {**order, "status": "expired", "expired_at": int(time.time())}
    _persist_order_candidate(order_id, candidate)


def mark_order_paid(
    order_id: str,
    *,
    confirmed_amount: object,
    reviewer: str,
    payment_method: str,
    allowed_statuses: set[str],
    channel_trade_no: str = "",
    callback_sha256: str = "",
) -> tuple[dict, bool]:
    """Single durable transition used by online callbacks and manual review."""
    with _PAYMENT_LOCK:
        order = ORDER_STORE.get(order_id)
        if not order:
            raise HTTPException(404, "订单不存在")
        if _money(confirmed_amount) != _money(order.get("price")):
            raise HTTPException(409, "确认金额与订单应付金额不一致")
        if order.get("status") == "paid":
            same_transaction = (
                order.get("payment_method") == payment_method
                and (not channel_trade_no or order.get("channel_trade_no") == channel_trade_no)
            )
            if same_transaction:
                if order.get("plan") in {"basic", "pro"}:
                    job = ensure_report_job(order["case_id"], order_id, order["plan"])
                    enqueue_report_job(job["job_id"])
                create_entitlements_for_paid_order(order)
                return order, True
            raise HTTPException(409, "订单已由另一笔交易确认")
        if _is_expired(order):
            _expire_order(order_id, order)
            raise HTTPException(410, "订单已过期，到账款项需人工处理")
        if order.get("status") not in allowed_statuses:
            raise HTTPException(409, f"当前订单状态不能确认:{order.get('status')}")
        if channel_trade_no:
            for other_id, other in ORDER_STORE.items():
                if (
                    other_id != order_id
                    and other.get("channel_trade_no") == channel_trade_no
                    and other.get("status") == "paid"
                ):
                    raise HTTPException(409, "渠道交易号已绑定其他订单")

        now = int(time.time())
        candidate = {
            **order,
            "status": "paid",
            "payment_method": payment_method,
            "confirmed_amount": float(_money(confirmed_amount)),
            "paid_at": now,
            "reviewed_by": reviewer,
            "reviewed_at": now,
            "paid_fen": int(Decimal(_money(confirmed_amount)) * 100),
        }
        candidate.pop("rejection_reason", None)
        if channel_trade_no:
            candidate["channel_trade_no"] = channel_trade_no
        if callback_sha256:
            candidate["callback_sha256"] = callback_sha256
        paid_order = _persist_order_candidate(order_id, candidate)
        if paid_order.get("plan") in {"basic", "pro"}:
            job = ensure_report_job(paid_order["case_id"], order_id, paid_order["plan"])
            enqueue_report_job(job["job_id"])
        create_entitlements_for_paid_order(paid_order)
        return paid_order, False


def _money(value: object) -> str:
    try:
        amount = Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError):
        raise HTTPException(409, "订单金额无效")
    if amount <= 0:
        raise HTTPException(409, "订单金额无效")
    return format(amount, ".2f")


def _require_epay_config():
    config = load_epay_config()
    if not config.configured:
        raise HTTPException(503, "在线支付尚未配置，请使用人工转账")
    return config


def create_epay_checkout(order_id: str, pay_type: str) -> dict:
    if pay_type not in {"wxpay", "alipay"}:
        raise HTTPException(422, "不支持的在线支付方式")
    config = _require_epay_config()
    order = ORDER_STORE.get(order_id)
    if not order:
        raise HTTPException(404, "订单不存在")
    if order.get("case_id") not in CASE_STORE:
        raise HTTPException(410, "订单关联案件不存在")
    if _is_expired(order):
        with _PAYMENT_LOCK:
            _expire_order(order_id, order)
        raise HTTPException(410, "订单已过期，请重新创建")
    if order.get("status") not in {"awaiting_payment", "rejected"}:
        raise HTTPException(409, f"当前订单状态不能发起在线支付:{order.get('status')}")
    result = checkout_payload(
        order_id=order_id,
        pay_type=pay_type,
        name=str(order.get("plan_name") or "执行宝报告")[:64],
        money=_money(order.get("price")),
        config=config,
    )
    with _PAYMENT_LOCK:
        candidate = {
            **order,
            "payment_method": "epay_v1",
            "epay_type": pay_type,
            "epay_checkout_created_at": int(time.time()),
        }
        _persist_order_candidate(order_id, candidate)
    return result


def _validated_epay_order(params: dict[str, object]):
    config = _require_epay_config()
    if str(params.get("sign_type") or "").upper() != "MD5" or not verify_epay_signature(params, config.key):
        raise HTTPException(400, "支付通知验签失败")
    if str(params.get("pid") or "") != config.pid:
        raise HTTPException(400, "支付通知商户号不匹配")
    order_id = str(params.get("out_trade_no") or "")
    order = ORDER_STORE.get(order_id)
    if not order or order.get("case_id") not in CASE_STORE:
        raise HTTPException(404, "支付通知订单不存在")
    if _money(params.get("money")) != _money(order.get("price")):
        raise HTTPException(409, "支付通知金额与订单不一致")
    return order_id, order


def process_epay_notification(params: dict[str, object]) -> dict:
    order_id = str(params.get("out_trade_no") or "")
    try:
        order_id, order = _validated_epay_order(params)
        if str(params.get("trade_status") or "") != "TRADE_SUCCESS":
            raise HTTPException(409, "渠道交易尚未成功")
        trade_no = str(params.get("trade_no") or "").strip()
        if not trade_no:
            raise HTTPException(400, "支付通知缺少渠道交易号")
        if order.get("payment_method") != "epay_v1":
            raise HTTPException(409, "订单未发起易支付")
        callback_canonical = "&".join(f"{key}={params[key]}" for key in sorted(params) if key != "sign")
        callback_sha256 = hashlib.sha256(callback_canonical.encode("utf-8")).hexdigest()
        _, idempotent = mark_order_paid(
            order_id,
            confirmed_amount=order.get("price"),
            reviewer="epay_callback",
            payment_method="epay_v1",
            allowed_statuses={"awaiting_payment", "rejected"},
            channel_trade_no=trade_no,
            callback_sha256=callback_sha256,
        )
    except HTTPException as exc:
        _payment_audit("epay_callback_rejected", {
            "order_id": order_id,
            "reason": str(exc.detail),
            "payment_method": "epay_v1",
        })
        raise
    except Exception as exc:
        _payment_audit("epay_callback_rejected", {
            "order_id": order_id,
            "reason": type(exc).__name__,
            "payment_method": "epay_v1",
        })
        raise
    _payment_audit("epay_callback_accepted", {
        "order_id": order_id,
        "payment_method": "epay_v1",
        "idempotent": idempotent,
        "channel_trade_no_sha256": hashlib.sha256(trade_no.encode("utf-8")).hexdigest(),
    })
    return {"ack": "success", "idempotent": idempotent, "order_id": order_id}


def process_epay_return(params: dict[str, object]) -> dict:
    order_id, order = _validated_epay_order(params)
    query = urlencode({
        "order_id": order_id,
        "case_id": order.get("case_id", ""),
        "epay_return": "received",
    })
    return {"next_url": f"/pay.html?{query}", "status": order.get("status")}


def _check_admin_token(x_admin_token: Optional[str]) -> None:
    """v0.8.0:PII 接口统一 admin token 校验(与 api_admin / api_qcc 同一 token)"""
    expected = os.environ.get("ZHXB_ADMIN_TOKEN") or os.environ.get("ADMIN_TOKEN") or "zhxb-admin-2026-demo"
    if not x_admin_token or x_admin_token != expected:
        raise HTTPException(401, "管理员 token 无效")

# v0.4:降价(59→49,降低门槛)
PRICE_TABLE = {
    "basic": {"name": "49元·单主体线索初筛", "price": 49.0},
    "pro": {"name": "99元·增强财产分析", "price": 99.0},
}

# 律师线上解读补差价(报告生成后,客户另购)
LAWYER_CONSULT_PRICE = 399.0
LAWYER_CONSULT_FULL = 399.0
UPGRADE_DELTA = {
    "basic_to_consult": 350.0,  # 49 元客户补 350 元
    "pro_to_consult": 300.0,    # 99 元客户补 300 元
    "basic_to_pro": 50.0,       # 49 元升 99 元补 50 元
}


class PayIn(BaseModel):
    plan: Optional[Literal["basic", "pro", "lawyer_consult"]] = Field(None, description="兼容旧报告档位")
    case_id: str = Field(..., min_length=1, description="关联案件 / 线索 ID")
    target_sku: Optional[str] = Field(None, min_length=1, max_length=40)
    client_amount: Optional[str | float] = Field(None, description="兼容字段；服务端不会采用")


class PayOut(BaseModel):
    order_id: str
    plan: str
    plan_name: str
    price: float
    status: str
    msg: str
    payment_notice: str
    next_url: str
    sku: Optional[str] = None
    catalog_version: Optional[str] = None
    list_price_fen: Optional[int] = None
    credited_fen: Optional[int] = None
    payable_fen: Optional[int] = None
    credit_order_ids: list[str] = Field(default_factory=list)


class ProductQuoteIn(BaseModel):
    case_id: str = Field(..., min_length=1)
    target_sku: str = Field(..., min_length=1, max_length=40)


@router.post("/quote")
def quote_product(body: ProductQuoteIn) -> dict:
    if body.case_id not in CASE_STORE:
        raise HTTPException(status_code=404, detail="关联案件不存在或服务已重启")
    try:
        quote = quote_upgrade(
            body.case_id,
            body.target_sku,
            ORDER_STORE,
            catalog_version=active_catalog_version(),
        )
    except KeyError:
        raise HTTPException(status_code=400, detail=f"不支持的商品:{body.target_sku}")
    except ProductAlreadyOwnedError:
        raise HTTPException(status_code=409, detail={
            "code": "product_already_owned",
            "message": "本案件已拥有同档或更高权益，无需重复购买",
        })
    return {
        "target_sku": quote.target_sku,
        "catalog_version": quote.catalog_version,
        "list_price_fen": quote.list_price_fen,
        "credited_fen": quote.credited_fen,
        "payable_fen": quote.payable_fen,
        "credit_order_ids": list(quote.credit_order_ids),
        "entitlements": sorted(quote.entitlements),
    }


def _has_initial_report(case_id: str) -> bool:
    """Return True when the case has already unlocked the 1-yuan initial report."""
    paid_skus = {
        "identity_1", "screening_9", "full_49",
        "interpret_89", "interpret_99", "strategy_399",
    }
    for order in ORDER_STORE.values():
        if (
            order.get("case_id") != case_id
            or order.get("status") != "paid"
            or order.get("refunded_at")
        ):
            continue
        sku = str(order.get("sku") or "")
        plan = str(order.get("plan") or "")
        if sku in paid_skus or plan in {"basic", "pro", "lawyer_consult"}:
            return True
    return False


@router.post("/create", response_model=PayOut)
def create_pay(body: PayIn) -> PayOut:
    """创建待人工核验的转账订单。创建订单本身不授予报告权限。"""
    if body.case_id not in CASE_STORE:
        raise HTTPException(status_code=404, detail="关联案件不存在或服务已重启")

    catalog_version = active_catalog_version()
    if catalog_version == "v2" or body.target_sku:
        target_sku = body.target_sku or {
            "basic": "screening_9",
            "pro": "full_49",
            "lawyer_consult": "strategy_399",
        }.get(body.plan or "")
        if not target_sku:
            raise HTTPException(status_code=400, detail="请选择商品")
        quote = quote_product(ProductQuoteIn(case_id=body.case_id, target_sku=target_sku))
        product = get_sku(target_sku, quote["catalog_version"])
        if product.report_plan in {"basic", "pro"} and not _has_initial_report(body.case_id):
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "initial_report_required",
                    "message": "请先支付1元解锁初步报告，再购买详细报告或律师服务",
                },
            )
        plan = product.report_plan or target_sku
        info = {"name": product.name, "price": quote["payable_fen"] / 100}
    else:
        if body.plan not in PRICE_TABLE:
            raise HTTPException(status_code=400, detail=f"不支持的套餐:{body.plan}")
        target_sku = body.plan
        plan = body.plan
        info = PRICE_TABLE[body.plan]
        quote = {
            "catalog_version": "v1",
            "list_price_fen": int(round(info["price"] * 100)),
            "credited_fen": 0,
            "payable_fen": int(round(info["price"] * 100)),
            "credit_order_ids": [],
        }

    order_id = f"PAY_{target_sku}_{uuid.uuid4().hex.upper()}"
    created_at = int(time.time())
    expires_at = created_at + 2 * 60 * 60

    fully_credited = bool(
        quote["list_price_fen"] > 0
        and quote["payable_fen"] == 0
        and quote["credited_fen"] == quote["list_price_fen"]
    )
    result = PayOut(
        order_id=order_id,
        plan=plan,
        plan_name=info["name"],
        price=info["price"],
        status="paid" if fully_credited else "awaiting_payment",
        msg=("同案已付金额已全额抵扣，权益已开通"
             if fully_credited else "订单已创建，请扫码转账后提交付款凭证"),
        payment_notice=("无需再次付款，本订单由同案已付金额全额抵扣。"
                        if fully_credited else "提交凭证不等于付款成功，管理员确认到账后才会解锁报告。"),
        next_url=(f"/pay.html?order_id={order_id}&case_id={body.case_id}"
                  f"&plan={plan}&sku={target_sku}"),
        sku=target_sku,
        catalog_version=quote["catalog_version"],
        list_price_fen=quote["list_price_fen"],
        credited_fen=quote["credited_fen"],
        payable_fen=quote["payable_fen"],
        credit_order_ids=quote["credit_order_ids"],
    )
    # v0.2.1 修复:每笔订单必须带 case_id + parent_order_id(用于跨案件越权防护)
    result_dict = result.model_dump()
    result_dict["case_id"] = body.case_id
    result_dict["parent_order_id"] = None
    result_dict["payment_method"] = "same_case_credit" if fully_credited else "manual_transfer"
    result_dict["created_at"] = created_at
    result_dict["expires_at"] = expires_at
    if fully_credited:
        result_dict.update({
            "paid_fen": 0,
            "confirmed_amount": 0.0,
            "paid_at": created_at,
            "reviewed_by": "same_case_credit",
            "reviewed_at": created_at,
        })
    _persist_order_candidate(order_id, result_dict)
    # 同步更新案件状态到持久化
    CASE_STORE[body.case_id]["plan"] = plan
    CASE_STORE[body.case_id]["status"] = result.status
    persist_case(body.case_id, CASE_STORE[body.case_id])
    if fully_credited:
        if plan in {"basic", "pro"}:
            job = ensure_report_job(body.case_id, order_id, plan)
            enqueue_report_job(job["job_id"])
        create_entitlements_for_paid_order(result_dict)
    return result


@router.get("/plans")
def list_plans() -> dict:
    """Return the active immutable catalog used by every public price surface."""
    version = active_catalog_version()
    return {"catalog_version": version, "plans": public_catalog_items(version)}


class EpayCheckoutIn(BaseModel):
    pay_type: Literal["wxpay", "alipay"]


@router.post("/{order_id}/epay-checkout")
def epay_checkout(order_id: str, body: EpayCheckoutIn) -> dict:
    return create_epay_checkout(order_id, body.pay_type)


async def _epay_request_params(request: Request) -> dict[str, str]:
    params = {str(key): str(value) for key, value in request.query_params.items()}
    if request.method == "POST":
        form = await request.form()
        params.update({str(key): str(value) for key, value in form.items()})
    return params


@router.api_route("/callback/epay", methods=["GET", "POST"], response_class=PlainTextResponse)
async def epay_notify(request: Request):
    try:
        result = process_epay_notification(await _epay_request_params(request))
    except HTTPException as exc:
        return PlainTextResponse("fail", status_code=exc.status_code)
    return PlainTextResponse(result["ack"])


@router.api_route("/return/epay", methods=["GET", "POST"])
async def epay_return(request: Request):
    result = process_epay_return(await _epay_request_params(request))
    return RedirectResponse(result["next_url"], status_code=303)


@router.get("/{order_id}")
def get_order(order_id: str) -> dict:
    order = ORDER_STORE.get(order_id)
    if not order:
        raise HTTPException(status_code=404, detail="订单不存在或服务已重启")
    result = {
        "order_id": order.get("order_id"),
        "case_id": order.get("case_id"),
        "plan": order.get("plan"),
        "sku": order.get("sku") or order.get("plan"),
        "catalog_version": order.get("catalog_version") or "v1",
        "list_price_fen": order.get("list_price_fen"),
        "credited_fen": order.get("credited_fen", 0),
        "payable_fen": order.get("payable_fen"),
        "credit_order_ids": order.get("credit_order_ids", []),
        "plan_name": order.get("plan_name"),
        "price": order.get("price"),
        "status": order.get("status"),
        "parent_order_id": order.get("parent_order_id"),
        "created_at": order.get("created_at"),
        "expires_at": order.get("expires_at"),
        "rejection_reason": order.get("rejection_reason", ""),
        "online_payment_status": epay_config_status(),
    }
    if order.get("status") == "paid":
        result["next_url"] = _paid_order_next_url(order_id, order)
    return result


def _paid_order_next_url(order_id: str, order: dict) -> str:
    page = (
        "subject-confirm.html"
        if order.get("sku") == "identity_1" or order.get("plan") == "identity"
        else "report.html"
    )
    return f"/{page}?case_id={order.get('case_id')}&order_id={order_id}"


class BetaCodeCreateIn(BaseModel):
    plan: Optional[Literal["basic", "pro", "lawyer_consult"]] = None
    sku: Optional[Literal[
        "identity_1", "screening_9", "full_49",
        "interpret_89", "interpret_99", "strategy_399",
    ]] = None
    expires_minutes: int = Field(30, ge=30, le=365 * 24 * 60)
    purpose: Literal["demo", "sale", "campaign"] = "demo"
    batch_note: str = Field("", max_length=100)
    credit_value_fen: int = Field(0, ge=0)

    @model_validator(mode="after")
    def validate_product_and_credit(self):
        if not self.sku and not self.plan:
            raise ValueError("必须选择商品 SKU 或旧套餐")
        if self.sku:
            product = get_sku(self.sku, "v2")
            if self.credit_value_fen > product.price_fen:
                raise ValueError("激活码抵扣值不能超过商品标价")
        if self.purpose == "demo" and self.credit_value_fen:
            raise ValueError("演示激活码不得提供真实付款抵扣值")
        return self


class BetaCodeRedeemIn(BaseModel):
    order_id: str = Field(..., min_length=1, max_length=128)
    code: str = Field(..., min_length=8, max_length=128)


class BetaCodeRevokeIn(BaseModel):
    code_id: str = Field(..., min_length=8, max_length=64)


def _beta_code_enabled() -> bool:
    return os.environ.get("ZHXB_BETA_CODE_ENABLED", "true").strip().lower() in {
        "1", "true", "yes", "on",
    }


def _require_beta_code_enabled() -> None:
    if not _beta_code_enabled():
        raise HTTPException(404, "内测码功能未启用")


def _beta_code_hash(code: str) -> str:
    normalized = re.sub(r"\s+", "", code).upper()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _beta_code_public(record: dict) -> dict:
    return {
        "code_id": record.get("code_id"),
        "plan": record.get("plan"),
        "sku": record.get("sku"),
        "non_revenue": bool(record.get("non_revenue", True)),
        "credit_value_fen": int(record.get("credit_value_fen") or 0),
        "created_at": record.get("created_at"),
        "expires_at": record.get("expires_at"),
        "used_at": record.get("used_at"),
        "revoked_at": record.get("revoked_at"),
        "order_id": record.get("order_id"),
        "case_id": record.get("case_id"),
        "created_by": record.get("created_by"),
        "purpose": record.get("purpose", "demo"),
        "batch_note": record.get("batch_note", ""),
    }


def _beta_guess_history(order_id: str, now: int) -> list[int]:
    recent = [ts for ts in _BETA_REDEEM_FAILURES.get(order_id, []) if ts > now - 600]
    _BETA_REDEEM_FAILURES[order_id] = recent
    return recent


def _reject_beta_guess(order_id: str, now: int, detail: str) -> None:
    history = _beta_guess_history(order_id, now)
    history.append(now)
    raise HTTPException(409, detail)


def generate_beta_code(
    body: BetaCodeCreateIn,
    x_admin_token: str = Header(default=""),
) -> dict:
    _require_beta_code_enabled()
    _check_admin_token(x_admin_token)
    now = int(time.time())
    code = "ZXB-" + "-".join(
        secrets.token_hex(4).upper() for _ in range(3)
    )
    code_hash = _beta_code_hash(code)
    product = get_sku(body.sku, "v2") if body.sku else None
    plan = body.plan or (product.report_plan if product else None) or body.sku
    record = {
        "code_id": code_hash[:16],
        "plan": plan,
        "sku": body.sku or body.plan,
        "non_revenue": True,
        "credit_value_fen": body.credit_value_fen,
        "created_at": now,
        "expires_at": now + body.expires_minutes * 60,
        "used_at": None,
        "revoked_at": None,
        "order_id": None,
        "case_id": None,
        "created_by": "admin",
        "purpose": body.purpose,
        "batch_note": body.batch_note.strip(),
    }
    persist_beta_code(code_hash, record)
    _payment_audit("beta_code_created", {
        "reason": f"sku={record['sku']};code_id={record['code_id']}",
        "reviewer": "admin",
    })
    return {**_beta_code_public(record), "code": code}


def list_beta_codes(x_admin_token: str = Header(default="")) -> dict:
    _require_beta_code_enabled()
    _check_admin_token(x_admin_token)
    items = [_beta_code_public(record) for record in BETA_CODE_STORE.values()]
    items.sort(key=lambda item: int(item.get("created_at") or 0), reverse=True)
    return {"count": len(items), "items": items}


def revoke_beta_code(
    body: BetaCodeRevokeIn,
    x_admin_token: str = Header(default=""),
) -> dict:
    _require_beta_code_enabled()
    _check_admin_token(x_admin_token)
    match = next(
        ((code_hash, record) for code_hash, record in BETA_CODE_STORE.items()
         if record.get("code_id") == body.code_id),
        None,
    )
    if not match:
        raise HTTPException(404, "内测码不存在")
    code_hash, record = match
    if record.get("used_at"):
        raise HTTPException(409, "内测码已使用，不能撤销")
    if record.get("revoked_at"):
        return {"ok": True, **_beta_code_public(record)}
    candidate = {**record, "revoked_at": int(time.time())}
    persist_beta_code(code_hash, candidate)
    return {"ok": True, **_beta_code_public(candidate)}


@router.post("/beta-codes/redeem")
def redeem_beta_code(body: BetaCodeRedeemIn) -> dict:
    _require_beta_code_enabled()
    code_hash = _beta_code_hash(body.code)
    now = int(time.time())
    with _PAYMENT_LOCK:
        if len(_beta_guess_history(body.order_id, now)) >= 5:
            raise HTTPException(429, "内测码尝试次数过多，请 10 分钟后再试")
        record = BETA_CODE_STORE.get(code_hash)
        order = ORDER_STORE.get(body.order_id)
        if not record:
            _reject_beta_guess(body.order_id, now, "内测码无效、已使用或已过期")
        if record.get("used_at") or record.get("revoked_at"):
            _reject_beta_guess(body.order_id, now, "内测码无效、已使用或已过期")
        if int(record.get("expires_at") or 0) <= now:
            _reject_beta_guess(body.order_id, now, "内测码无效、已使用或已过期")
        if not order or order.get("case_id") not in CASE_STORE:
            raise HTTPException(404, "订单不存在或关联案件已失效")
        if _is_expired(order, now):
            _expire_order(body.order_id, order)
            raise HTTPException(410, "订单已过期，请重新创建")
        if order.get("status") not in {"awaiting_payment", "rejected"}:
            raise HTTPException(409, "当前订单不能使用内测码")
        order_product = order.get("sku") or order.get("plan")
        code_product = record.get("sku") or record.get("plan")
        if order_product != code_product:
            _reject_beta_guess(body.order_id, now, "内测码档位与当前订单不一致")

        beta_candidate = {
            **record,
            "used_at": now,
            "order_id": body.order_id,
            "case_id": order.get("case_id"),
        }
        order_candidate = {
            **order,
            "status": "paid",
            "payment_method": "beta_code",
            "confirmed_amount": 0.0,
            "paid_at": now,
            "reviewed_by": "beta_code",
            "reviewed_at": now,
            "non_revenue_test_unlock": True,
            "non_revenue": True,
            "paid_fen": 0,
            "credit_value_fen": int(record.get("credit_value_fen") or 0),
            "activation_purpose": record.get("purpose", "demo"),
            "activation_batch_note": record.get("batch_note", ""),
        }
        order_candidate.pop("rejection_reason", None)
        redeem_beta_code_atomic(
            code_hash,
            beta_candidate,
            body.order_id,
            order_candidate,
        )
        _BETA_REDEEM_FAILURES.pop(body.order_id, None)

    paid_order = ORDER_STORE.get(body.order_id) or order_candidate
    if paid_order.get("plan") in {"basic", "pro"}:
        job = ensure_report_job(paid_order["case_id"], body.order_id, paid_order["plan"])
        enqueue_report_job(job["job_id"])
    create_entitlements_for_paid_order(paid_order)

    _payment_audit("beta_code_redeemed", {
        "order_id": body.order_id,
        "payment_method": "beta_code",
        "reason": f"code_id={record.get('code_id')}",
    })
    return {
        "ok": True,
        "status": "paid",
        "non_revenue_test_unlock": True,
        "next_url": _paid_order_next_url(body.order_id, paid_order),
    }


@router.post("/{order_id}/proof")
async def submit_payment_proof(
    order_id: str,
    payer: str = Form(..., min_length=1, max_length=50),
    paid_at: str = Form(..., min_length=5, max_length=40),
    transfer_tail: str = Form(..., min_length=4, max_length=8),
    proof: Optional[UploadFile] = File(None),
) -> dict:
    """提交转账线索。提交后仍需管理员确认到账。"""
    order = ORDER_STORE.get(order_id)
    if not order:
        raise HTTPException(404, "订单不存在")
    if order.get("status") not in ("awaiting_payment", "rejected"):
        raise HTTPException(409, f"当前状态不能提交凭证:{order.get('status')}")
    now = int(time.time())
    if order.get("expires_at") and int(order["expires_at"]) <= now:
        order["status"] = "expired"
        persist_order(order_id, order)
        raise HTTPException(410, "订单已过期，请重新创建")
    payer = payer.strip()
    transfer_tail = transfer_tail.strip().upper()
    if not payer:
        raise HTTPException(422, "付款人不能为空")
    if not re.fullmatch(r"[0-9A-Z]{4,8}", transfer_tail):
        raise HTTPException(422, "流水号后四至八位只能包含数字或字母")

    proof_file = ""
    if proof is not None:
        suffix = ALLOWED_PROOF_TYPES.get((proof.content_type or "").lower())
        if not suffix:
            raise HTTPException(415, "付款截图仅支持 JPG、PNG 或 WebP")
        content = await proof.read(MAX_PROOF_BYTES + 1)
        if len(content) > MAX_PROOF_BYTES:
            raise HTTPException(413, "付款截图不能超过 5MB")
        PAYMENT_PROOF_DIR.mkdir(parents=True, exist_ok=True)
        proof_file = f"{order_id}_{uuid.uuid4().hex}{suffix}"
        (PAYMENT_PROOF_DIR / proof_file).write_bytes(content)

    with _PAYMENT_LOCK:
        order["proof"] = {
            "payer": payer,
            "paid_at": paid_at.strip(),
            "transfer_tail": transfer_tail,
            "file": proof_file,
        }
        order["status"] = "proof_submitted"
        order["proof_submitted_at"] = now
        order.pop("rejection_reason", None)
        persist_order(order_id, order)
    return {
        "order_id": order_id,
        "status": order["status"],
        "msg": "付款凭证已提交，管理员确认到账后解锁报告。",
    }


def review_payment(
    order_id: str,
    *,
    action: Literal["approve", "reject"],
    confirmed_amount: Optional[float],
    reviewer: str,
    reason: str = "",
) -> dict:
    """管理员审核入口的原子状态转换。"""
    with _PAYMENT_LOCK:
        order = ORDER_STORE.get(order_id)
        if not order:
            raise HTTPException(404, "订单不存在")
        if order.get("status") != "proof_submitted":
            raise HTTPException(409, f"当前状态不能审核:{order.get('status')}")
        reviewer = reviewer.strip()
        if not reviewer:
            raise HTTPException(422, "审核人不能为空")
        if action == "approve":
            if confirmed_amount is None or abs(float(confirmed_amount) - float(order.get("price", 0))) > 0.001:
                raise HTTPException(409, "确认金额与订单应付金额不一致")
            paid_order, _ = mark_order_paid(
                order_id,
                confirmed_amount=confirmed_amount,
                reviewer=reviewer,
                payment_method="manual_transfer",
                allowed_statuses={"proof_submitted"},
            )
            _payment_audit("manual_payment_approved", {
                "order_id": order_id,
                "reviewer": reviewer,
                "payment_method": "manual_transfer",
            })
            return paid_order
        else:
            if not reason.strip():
                raise HTTPException(422, "驳回必须填写原因")
            candidate = {
                **order,
                "status": "rejected",
                "rejection_reason": reason.strip(),
                "reviewed_by": reviewer,
                "reviewed_at": int(time.time()),
            }
            return _persist_order_candidate(order_id, candidate)


# 补差价报价
@router.get("/upgrade/quote/{order_id}")
def upgrade_quote(order_id: str) -> dict:
    """根据原订单档位返回补差价选项(v0.2.1 修复:从 order.case_id 反查)"""
    order = ORDER_STORE.get(order_id)
    if not order:
        raise HTTPException(status_code=404, detail="订单不存在或服务已重启")
    src_plan = order.get("plan")
    case_id = order.get("case_id")  # v0.2.1 修复:直接从订单读
    if not case_id:
        raise HTTPException(status_code=500, detail="订单未关联案件,演示版数据异常")
    if case_id not in CASE_STORE:
        raise HTTPException(status_code=410, detail="关联案件已失效(服务重启后未保存案件)")
    return {
        "order_id": order_id,
        "case_id": case_id,  # v0.2.1 修复:必须返回
        "src_plan": src_plan,
        "src_price": order.get("price"),
        "options": [
            {
                "target": "pro",
                "name": "升级 99 元完整报告",
                "delta": UPGRADE_DELTA["basic_to_pro"] if src_plan == "basic" else 0,
                "applicable": src_plan == "basic",
            },
            {
                "target": "lawyer_consult",
                "name": "预约律师线上解读(线上解读演示档)",
                "delta": (
                    UPGRADE_DELTA["basic_to_consult"] if src_plan == "basic"
                    else UPGRADE_DELTA["pro_to_consult"] if src_plan == "pro"
                    else LAWYER_CONSULT_PRICE
                ),
                "applicable": True,
                "lawyer": {
                    "name": "示例律师",
                    "firm": "示例律师事务所",
                    "phone": "13800000000",
                },
            },
        ],
    }


# 补差价
class UpgradeIn(BaseModel):
    order_id: str = Field(..., min_length=1)
    target: Optional[Literal["pro", "lawyer_consult"]] = None
    target_sku: Optional[str] = Field(None, min_length=1, max_length=40)

    @model_validator(mode="after")
    def validate_target(self):
        if not self.target and not self.target_sku:
            raise ValueError("必须选择升级目标")
        return self


class UpgradeOut(BaseModel):
    new_order_id: str
    src_order_id: str
    case_id: str
    target: str
    delta: float
    effective_plan: str
    status: str
    payment_notice: str
    next_url: str


@router.post("/upgrade", response_model=UpgradeOut)
def upgrade(body: UpgradeIn) -> UpgradeOut:
    """补差价接口(v0.2.1 修复:写正式订单库 + 继承 case_id + 返回 effective_plan)
    - 49 元订单 + target=pro → 补 50 元,new order plan="pro"
    - 49/99 元订单 + target=lawyer_consult → 补 350/300 元,new order plan="lawyer_consult"
    """
    src = ORDER_STORE.get(body.order_id)
    if not src:
        raise HTTPException(status_code=404, detail="原订单不存在或服务已重启")
    case_id = src.get("case_id")
    if not case_id:
        raise HTTPException(status_code=500, detail="原订单未关联案件,演示版数据异常")
    if case_id not in CASE_STORE:
        raise HTTPException(status_code=410, detail="关联案件已失效(服务重启后未保存案件)")
    if src.get("status") != "paid":
        raise HTTPException(status_code=409, detail="原订单尚未确认到账，不能补差价升级")

    if body.target_sku:
        quote = quote_product(ProductQuoteIn(case_id=case_id, target_sku=body.target_sku))
        if quote["payable_fen"] <= 0:
            raise HTTPException(status_code=409, detail="当前案件已拥有该商品全部权益")
        product = get_sku(body.target_sku, quote["catalog_version"])
        effective_plan = product.report_plan or body.target_sku
        delta = quote["payable_fen"] / 100
        new_order_id = f"PAY_UPG_{body.target_sku}_{uuid.uuid4().hex.upper()}"
        created_at = int(time.time())
        order_payload = {
            "order_id": new_order_id,
            "case_id": case_id,
            "sku": body.target_sku,
            "catalog_version": quote["catalog_version"],
            "plan": effective_plan,
            "plan_name": f"升级:{product.name}",
            "price": delta,
            "list_price_fen": quote["list_price_fen"],
            "credited_fen": quote["credited_fen"],
            "payable_fen": quote["payable_fen"],
            "credit_order_ids": quote["credit_order_ids"],
            "parent_order_id": body.order_id,
            "status": "awaiting_payment",
            "payment_method": "manual_transfer",
            "payment_notice": f"本案件已抵扣 {quote['credited_fen'] / 100:.2f} 元，请支付剩余 {delta:.2f} 元。",
            "created_at": created_at,
            "expires_at": created_at + 2 * 60 * 60,
        }
        _persist_order_candidate(new_order_id, order_payload)
        persist_upgrade(new_order_id, {
            "new_order_id": new_order_id,
            "src_order_id": body.order_id,
            "case_id": case_id,
            "target": body.target_sku,
            "delta": delta,
            "effective_plan": effective_plan,
            "created_at": created_at,
        })
        return UpgradeOut(
            new_order_id=new_order_id,
            src_order_id=body.order_id,
            case_id=case_id,
            target=body.target_sku,
            delta=delta,
            effective_plan=effective_plan,
            status="awaiting_payment",
            payment_notice=order_payload["payment_notice"],
            next_url=f"/pay.html?order_id={new_order_id}&case_id={case_id}&plan={effective_plan}&sku={body.target_sku}",
        )

    src_plan = src.get("plan")
    if src_plan == "basic" and body.target == "pro":
        delta = UPGRADE_DELTA["basic_to_pro"]
        effective_plan = "pro"
    elif body.target == "lawyer_consult":
        if src_plan == "basic":
            delta = UPGRADE_DELTA["basic_to_consult"]
        elif src_plan == "pro":
            delta = UPGRADE_DELTA["pro_to_consult"]
        else:
            delta = LAWYER_CONSULT_PRICE
        effective_plan = "lawyer_consult"
    else:
        raise HTTPException(status_code=400, detail=f"不支持的补差价:{src_plan} → {body.target}")

    new_order_id = f"PAY_UPG_{effective_plan}_{uuid.uuid4().hex.upper()}"
    created_at = int(time.time())
    # v0.2.1 修复:补差价订单必须写入正式 ORDER_STORE(继承 case_id),否则报告接口读不到
    order_payload = {
        "order_id": new_order_id,
        "case_id": case_id,  # 关键:继承案件
        "plan": effective_plan,  # 关键:目标档位
        "plan_name": "升级:完整报告" if effective_plan == "pro" else "升级:律师线上解读",
        "price": delta,
        "parent_order_id": body.order_id,  # 审计链
        "status": "awaiting_payment",
        "payment_method": "manual_transfer",
        "payment_notice": "请再支付 50 元并提交凭证，确认到账后解锁 99 元报告。",
        "created_at": created_at,
        "expires_at": created_at + 2 * 60 * 60,
    }
    persist_order(new_order_id, order_payload)
    # 审计链双写
    upg_record = {
        "new_order_id": new_order_id,
        "src_order_id": body.order_id,
        "case_id": case_id,
        "target": body.target,
        "delta": delta,
        "effective_plan": effective_plan,
        "created_at": created_at,
    }
    persist_upgrade(new_order_id, upg_record)

    if body.target == "lawyer_consult":
        next_url = f"/pay.html?order_id={new_order_id}&case_id={case_id}&plan=lawyer_consult"
    else:
        next_url = f"/pay.html?order_id={new_order_id}&case_id={case_id}&plan=pro"

    return UpgradeOut(
        new_order_id=new_order_id,
        src_order_id=body.order_id,
        case_id=case_id,
        target=body.target,
        delta=delta,
        effective_plan=effective_plan,
        status="awaiting_payment",
        payment_notice="请支付补差价并提交凭证，到账确认后生效。",
        next_url=next_url,
    )


# 律师预约
class ConsultIn(BaseModel):
    case_id: str = Field(..., min_length=1)
    order_id: Optional[str] = Field(None, description="已付款订单号(可空)")
    name: str = Field(..., min_length=1, max_length=20)
    phone: str = Field(..., min_length=7, max_length=20)
    preferred_time: Optional[str] = Field(None, min_length=1, max_length=50, description="旧版方便时段")
    appointment_date: Optional[str] = Field(None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    appointment_slot: Optional[Literal["09:00-12:00", "14:00-18:00", "19:00-21:00"]] = None
    location: str = Field(..., min_length=1, max_length=100, description="案件所在地")
    note: Optional[str] = Field(None, max_length=500)

    @model_validator(mode="after")
    def require_clear_appointment_time(self):
        if self.preferred_time and not self.appointment_date and not self.appointment_slot:
            return self
        if not self.appointment_date:
            raise ValueError("请选择方便联系的日期")
        if not self.appointment_slot:
            raise ValueError("请选择方便联系的时间")
        try:
            selected = date.fromisoformat(self.appointment_date)
        except ValueError as exc:
            raise ValueError("预约日期格式不正确") from exc
        if selected < date.today():
            raise ValueError("预约日期不能早于今天")
        self.preferred_time = f"{self.appointment_date} {self.appointment_slot}"
        return self


class ConsultOut(BaseModel):
    booking_id: str
    status: str
    msg: str
    contact: dict


def _serialize_consult_booking(func):
    @wraps(func)
    def wrapped(*args, **kwargs):
        with _CONSULT_BOOKING_LOCK:
            return func(*args, **kwargs)
    return wrapped


@consult_router.post("/book", response_model=ConsultOut)
@_serialize_consult_booking
def book_consult(body: ConsultIn) -> ConsultOut:
    """演示版律师预约接口(v0.2.1 修复:order_id 必须与 case_id 归属一致)
    v0.7.43:示例律师 7-24 07:30 反馈 "关联案件不存在" → demo case_id 跳过 case 校验
    - 不写日志(避免敏感信息泄露)
    - 仅内存存储
    - 返回 booking_id
    """
    # v0.7.43:demo case_id(DEMO / DEMO_demo_case_b / 以 DEMO_ 开头)跳过 case 校验
    is_demo_case = (not body.case_id) or body.case_id == "DEMO" or body.case_id.startswith("DEMO_")
    if not is_demo_case and body.case_id not in CASE_STORE:
        raise HTTPException(status_code=404, detail="关联案件不存在")
    # v0.2.1 修复:校验订单归属(仅对非 demo 模式)
    if body.order_id and not is_demo_case:
        order = ORDER_STORE.get(body.order_id)
        if not order:
            raise HTTPException(status_code=404, detail="关联订单不存在")
        if order.get("case_id") != body.case_id:
            raise HTTPException(
                status_code=403,
                detail="订单不属于该案件(跨案件预约被拒绝)",
            )
    # v0.7.43:demo 模式跳过 order_id 校验(不阻塞)

    try:
        from site_config import get_config as _get_site_config
        configured_capacity = _get_site_config().get("consult_slot_capacity", "6")
        slot_capacity = max(1, min(100, int(
            os.environ.get("ZHXB_CONSULT_SLOT_CAPACITY") or configured_capacity
        )))
    except ValueError:
        slot_capacity = 6
    if body.appointment_date and body.appointment_slot:
        slot_count = sum(
            1 for item in CONSULT_STORE
            if item.get("appointment_date") == body.appointment_date
            and item.get("appointment_slot") == body.appointment_slot
            and item.get("status", "booked") not in {"cancelled", "expired"}
        )
        if slot_count >= slot_capacity:
            raise HTTPException(status_code=409, detail={
                "code": "consultation_slot_full",
                "message": "该时段预约已满，请选择其他日期或时段",
            })

    consultation_entitlement = None
    if not is_demo_case and body.order_id:
        consultation_types = {"consult:15m", "consult:120m"}
        matching = [
            item for item in get_case_entitlements(body.case_id)
            if item.get("source_order_id") == body.order_id
            and item.get("entitlement_type") in consultation_types
        ]
        already_consumed = next((
            item for item in matching
            if item.get("status") in {"booked", "completed"}
        ), None)
        if already_consumed:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "consultation_already_booked",
                    "message": "该咨询权益已预约，请使用原预约改约",
                    "booking_id": (already_consumed.get("payload") or {}).get("appointment_id", ""),
                },
            )
        consultation_entitlement = next((
            item for item in matching if item.get("status") == "available"
        ), None)

    prefix = "DEMO_BOOK" if is_demo_case else "BOOK"
    booking_id = f"{prefix}_{int(time.time())}_{uuid.uuid4().hex[:8].upper()}"
    # 仅保留必要信息,phone 掩码
    record = {
        "booking_id": booking_id,
        "case_id": body.case_id,
        "order_id": body.order_id,
        "name": body.name,
        "phone_masked": body.phone[:3] + "****" + body.phone[-2:] if len(body.phone) >= 5 else "****",
        "preferred_time": body.preferred_time,
        "appointment_date": body.appointment_date,
        "appointment_slot": body.appointment_slot,
        "location": body.location,
        "note": body.note,
        "created_at": int(time.time()),
        "purchased_consultation": bool(consultation_entitlement),
        "status": "booked" if consultation_entitlement else "lead_received",
    }
    if consultation_entitlement:
        record["entitlement_id"] = consultation_entitlement["entitlement_id"]
        record["consult_minutes"] = int(
            (consultation_entitlement.get("payload") or {}).get("minutes") or 0
        )
        try:
            def persist_booking(entitlement_candidate: dict) -> None:
                persist_consult(
                    booking_id,
                    record,
                    entitlement_id=consultation_entitlement["entitlement_id"],
                    entitlement_payload=entitlement_candidate,
                )

            transition_entitlement(
                consultation_entitlement["entitlement_id"],
                "booked",
                appointment_id=booking_id,
                expected_status="available",
                persist_callback=persist_booking,
            )
        except EntitlementTransitionError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
    else:
        persist_consult(booking_id, record)

    status = "received_demo" if is_demo_case else (
        "booked" if consultation_entitlement else "lead_received"
    )
    message = (
        "预约已提交，请留意律师联系。"
        if consultation_entitlement
        else "咨询需求已收到；当前订单未含付费咨询权益，律师会联系确认服务安排。"
    )
    return ConsultOut(
        booking_id=booking_id,
        status=status,
        msg=message if not is_demo_case else "演示预约已收到。",
        contact={
            "lawyer": "示例律师",
            "firm": "示例律师事务所",
            "phone": "13800000000",
        },
    )


@consult_router.get("/list")
def list_consults(x_admin_token: str = Header(default="")) -> dict:
    """v0.8.0:预约列表含手机号等 PII,必须 admin token 鉴权后查看(脱敏)"""
    _check_admin_token(x_admin_token)
    return {"count": len(CONSULT_STORE), "items": CONSULT_STORE[-10:]}


# v0.3:内测律师登记 + 案件分配
# 端点:/api/beta/lawyer/register、/api/beta/lawyer/list、/api/beta/case/assign
from fastapi import APIRouter as _APIRouter  # 已在顶部导入
from store import BETA_LAWYER_STORE, persist_lawyer  # noqa: E402

beta_router = _APIRouter()


class BetaLawyerRegister(BaseModel):
    phone: str = Field(..., min_length=7, max_length=20, description="律师手机号(主键)")
    name: str = Field(..., min_length=1, max_length=50)
    firm: str = Field("", max_length=100)
    note: str = Field("", max_length=200)


@beta_router.post("/lawyer/register")
def beta_lawyer_register(body: BetaLawyerRegister) -> dict:
    """v0.3:3 名内测律师登记(13800000000/13800000001/13800000002)

    已登记的律师会自动出现在 /api/beta/lawyer/list;
    返回 case_assign_hint:可马上用其手机号体验 5 步漏斗(端点 /api/beta/case/assign)
    """
    payload = {
        "phone": body.phone,
        "name": body.name,
        "firm": body.firm or "待补",
        "role": "owner" if body.phone == "13800000000" else "beta",
        "note": body.note or ("产品主理人" if body.phone == "13800000000" else "同行内测"),
        "active": True,
        "created_at": int(time.time()),
    }
    persist_lawyer(body.phone, payload)
    return {
        "ok": True,
        "phone_masked": body.phone[:3] + "****" + body.phone[-2:],
        "name": body.name,
        "role": payload["role"],
        "next_step_hint": (
            "可在 H5 端用 13800000000 / 13800000001 / 13800000002 三档手机号走完 5 步漏斗,"
            "或在管理后台 /admin/console.html 用管理员 token 查看全部案件。"
        ),
    }


@beta_router.get("/lawyer/list")
def beta_lawyer_list(x_admin_token: str = Header(default="")) -> dict:
    """v0.8.0:内测律师名单必须 admin token 鉴权;默认脱敏,不再返回 phone_full"""
    _check_admin_token(x_admin_token)
    items = []
    for phone, p in sorted(BETA_LAWYER_STORE.items()):
        items.append({
            "phone": phone[:3] + "****" + phone[-2:] if len(phone) >= 5 else phone,
            "name": p.get("name", ""),
            "firm": p.get("firm", ""),
            "role": p.get("role", "beta"),
            "active": p.get("active", True),
            "note": p.get("note", ""),
        })
    return {"count": len(items), "items": items}


@beta_router.post("/case/assign")
def beta_case_assign(phone: str) -> dict:
    """v0.3:给指定内测律师分配一个测试案件

    返回:
    - case_id:可用作 5 步漏斗首步 /api/clue/identify 的 case_id
    - subject_snapshot 已绑定
    - 报告可直接 GET /api/report/case/{case_id} 看
    """
    if phone not in BETA_LAWYER_STORE:
        raise HTTPException(404, f"手机号 {phone[:3]}****{phone[-2:]} 未在 3 名内测律师名单中")
    case_id = f"BETA_{int(time.time())}_{uuid.uuid4().hex[:6].upper()}"
    case = {
        "case_id": case_id,
        "client_name": "示例示例盈科集团控股集团有限公司",
        "case_type": "执行财产分析",
        "stage": "执行中",
        "amount": "5073797.71",
        "credit_code": "91440300MA5EXAMPL1",
        "subject_name": "示例示例盈科集团控股集团有限公司",
        "phone": phone,
        "lawyer_assigned": phone,
        "answers": {
            "instrument": True,
            "limitation": True,
            "amount_clear": True,
            "filed": True,
            "court_measures": True,
            "property": True,
            "transfer": True,
            "operating": True,
            "submitted": True,
            "followup": True,
            "ability": True,
            "false_report": False,
        },
        "assessment": {
            "refusal_hits": 3,
            "conclusion": "已发现 3 项拒执方向信号,建议补强证据后评估移送。",
        },
        "received_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    persist_case(case_id, case)
    return {
        "ok": True,
        "case_id": case_id,
        "lawyer_phone": phone[:3] + "****" + phone[-2:],
        "next_step_hint": f"用 case_id={case_id} 走 5 步漏斗 /api/clue/identify?case_id={case_id} 起",
    }
