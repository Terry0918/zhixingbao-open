from __future__ import annotations

import hashlib
import threading
import time
from typing import Callable, Iterable

from product_catalog import entitlements_for_sku, normalize_order_product
from store import SERVICE_ENTITLEMENT_STORE, persist_service_entitlement


ALLOWED_TRANSITIONS = {
    "available": frozenset({"booked", "cancelled", "expired"}),
    "booked": frozenset({"available", "booked", "completed", "cancelled", "expired"}),
    "completed": frozenset(),
    "cancelled": frozenset(),
    "expired": frozenset(),
}
_ENTITLEMENT_TRANSITION_LOCK = threading.RLock()


class EntitlementTransitionError(ValueError):
    pass


def _entitlement_id(case_id: str, order_id: str, entitlement_type: str) -> str:
    raw = f"{case_id}|{order_id}|{entitlement_type}".encode("utf-8")
    return "ENT_" + hashlib.sha256(raw).hexdigest()[:32].upper()


def _expiry_days(entitlement_type: str) -> int | None:
    if entitlement_type == "consult:15m":
        return 30
    if entitlement_type in {"consult:120m", "strategy:checklist"}:
        return 60
    return None


def _payload_for(entitlement_type: str) -> dict:
    if entitlement_type == "consult:15m":
        return {"minutes": 15}
    if entitlement_type == "consult:120m":
        return {"minutes": 120}
    if entitlement_type == "strategy:checklist":
        return {"deliverable": "咨询纪要 + 诉讼策略建议清单"}
    return {}


def create_entitlements_for_paid_order(order: dict, *, now: int | None = None) -> list[dict]:
    if order.get("status") != "paid":
        return []
    normalized = normalize_order_product(order)
    case_id = str(normalized.get("case_id") or "")
    order_id = str(normalized.get("order_id") or "")
    if not case_id or not order_id:
        raise ValueError("已付款订单必须包含 case_id 和 order_id")
    created_at = int(now if now is not None else time.time())
    results = []
    for entitlement_type in sorted(entitlements_for_sku(
        str(normalized["sku"]),
        "v2" if str(normalized["sku"]) in {
            "name_free", "identity_1", "screening_9", "full_49",
            "interpret_99", "interpret_89", "strategy_399",
        } else "v1",
    )):
        entitlement_id = _entitlement_id(case_id, order_id, entitlement_type)
        existing = SERVICE_ENTITLEMENT_STORE.get(entitlement_id)
        if existing:
            results.append(dict(existing))
            continue
        days = _expiry_days(entitlement_type)
        candidate = {
            "entitlement_id": entitlement_id,
            "case_id": case_id,
            "source_order_id": order_id,
            "entitlement_type": entitlement_type,
            "status": "available",
            "payload": _payload_for(entitlement_type),
            "created_at": created_at,
            "updated_at": created_at,
            "expires_at": created_at + days * 86400 if days else None,
        }
        persist_service_entitlement(entitlement_id, candidate)
        SERVICE_ENTITLEMENT_STORE[entitlement_id] = candidate
        results.append(dict(candidate))
    return results


def get_case_entitlements(case_id: str) -> list[dict]:
    return [
        dict(item) for item in SERVICE_ENTITLEMENT_STORE.values()
        if item.get("case_id") == case_id
    ]


def find_available_entitlement(case_id: str, entitlement_types: Iterable[str]) -> dict | None:
    allowed = set(entitlement_types)
    now = int(time.time())
    for item in get_case_entitlements(case_id):
        if item.get("entitlement_type") not in allowed:
            continue
        if item.get("status") != "available":
            continue
        if item.get("expires_at") and int(item["expires_at"]) <= now:
            continue
        return item
    return None


def transition_entitlement(
    entitlement_id: str,
    target_status: str,
    *,
    now: int | None = None,
    delivery_summary: str = "",
    appointment_id: str = "",
    internal_note: str = "",
    expected_status: str | None = None,
    persist_callback: Callable[[dict], None] | None = None,
) -> dict:
    with _ENTITLEMENT_TRANSITION_LOCK:
        current = SERVICE_ENTITLEMENT_STORE.get(entitlement_id)
        if not current:
            raise EntitlementTransitionError("咨询权益不存在")
        current_status = str(current.get("status") or "")
        if expected_status is not None and current_status != expected_status:
            raise EntitlementTransitionError("咨询权益已被使用或状态已变化")
        entitlement_type = current.get("entitlement_type")
        direct_strategy_completion = (
            entitlement_type == "strategy:checklist"
            and current_status == "available"
            and target_status == "completed"
        )
        if target_status not in ALLOWED_TRANSITIONS.get(current_status, frozenset()) and not direct_strategy_completion:
            raise EntitlementTransitionError(f"咨询权益不能从 {current_status} 变为 {target_status}")
        if current_status == target_status == "booked" and not appointment_id:
            raise EntitlementTransitionError("改约必须提供新的预约号")
        changed_at = int(now if now is not None else time.time())
        if current.get("expires_at") and int(current["expires_at"]) <= changed_at and target_status != "expired":
            raise EntitlementTransitionError("咨询权益已过期")
        payload = dict(current.get("payload") or {})
        if target_status == "completed" and entitlement_type in {"consult:120m", "strategy:checklist"}:
            if not delivery_summary.strip():
                raise EntitlementTransitionError("策略咨询或清单完成时必须填写交付摘要")
        if delivery_summary.strip():
            payload["delivery_summary"] = delivery_summary.strip()
        if appointment_id:
            payload["appointment_id"] = appointment_id
        candidate = {
            **current,
            "status": target_status,
            "payload": payload,
            "updated_at": changed_at,
        }
        if internal_note.strip():
            candidate["internal_note"] = internal_note.strip()
        if target_status == "completed":
            candidate["completed_at"] = changed_at
        if persist_callback is None:
            persist_service_entitlement(entitlement_id, candidate)
        else:
            persist_callback(candidate)
        SERVICE_ENTITLEMENT_STORE[entitlement_id] = candidate
        return dict(candidate)
