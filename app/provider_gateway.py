"""
执行宝 v0.7.32 · ProviderGateway(任务书 §1.2 唯一供应商网关)

执行签名:ProviderGateway.execute(dataset_id, subject_key, order_id, actor, purpose)
任何调用缺一即拒(任务书 §1.2)
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import threading
import unicodedata
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Optional

from query_models import QueryJob, QueryJobResult
from policy_loader import (
    load_policy,
    get_max_live_calls,
    get_max_live_calls_per_test_run,
    is_dataset_kind_allowed,
    get_error_codes,
)
from snapshot_store import get_status as snap_status, SnapshotStatus
from providers.jinghai import get_company_detail as _jinghai_get_company_detail
from providers.jinghai import search_company_exact as _jinghai_search_company_exact
from providers.jinghai_datasets import DATASETS as PAID_DATASETS
from providers.jinghai_datasets import query_company_dataset as _jinghai_query_company_dataset
from billing_orchestrator import TIER_BUDGETS
from gateway_state import (
    claim_gateway,
    finalize_gateway,
    mark_gateway_inflight,
    record_gateway_event,
)
from store import CASE_STORE, ORDER_STORE, persist_case, persist_order


_ADMIN_AUTH_PROOF = object()
_FREE_AUTH_PROOF = object()
_ADMIN_PURPOSES = {
    "admin_key_test": ("admin:key-test", False),
    "admin_supplement": ("admin:supplement", True),
    "admin_live_company_detail": ("admin:live-company-detail", False),
    "lawyer_detail": ("admin:lawyer-detail", False),
}
_GATEWAY_CONDITION = threading.Condition(threading.RLock())
_GATEWAY_ENTRIES: dict[str, dict] = {}
_GATEWAY_LEDGER: list[dict] = []


@dataclass(frozen=True)
class AdminGatewayAuthorization:
    actor: str
    purpose: str
    case_id: str
    server_plan: str
    authorization_id: str
    _proof: object = field(repr=False, compare=False)


@dataclass(frozen=True)
class FreeGatewayAuthorization:
    actor: str
    purpose: str
    case_id: str
    server_plan: str
    authorization_id: str
    _proof: object = field(repr=False, compare=False)


def issue_admin_authorization(
    *, actor: str, purpose: str, case_id: str = "", server_plan: str = "pro"
) -> AdminGatewayAuthorization:
    """Create a narrow capability after a protected endpoint authenticates an admin."""
    expected = _ADMIN_PURPOSES.get(purpose)
    if not expected or actor != expected[0] or (expected[1] and not case_id):
        raise ValueError("invalid admin gateway authorization scope")
    if server_plan not in {"basic", "pro", "lawyer_consult"}:
        raise ValueError("invalid admin gateway plan")
    scope = f"{actor}|{purpose}|{case_id}|{server_plan}"
    return AdminGatewayAuthorization(
        actor=actor,
        purpose=purpose,
        case_id=case_id,
        server_plan=server_plan,
        authorization_id="admin:" + hashlib.sha256(scope.encode("utf-8")).hexdigest()[:24],
        _proof=_ADMIN_AUTH_PROOF,
    )


def issue_free_authorization(*, actor: str, case_id: str) -> FreeGatewayAuthorization:
    """Create a narrow capability for one lead-bound identity lookup."""
    case = CASE_STORE.get(case_id)
    if (
        not case
        or actor != f"lead:{case_id}"
        or case.get("lead_captured") is not True
        or case.get("query_consent") is not True
        or not str(case.get("client_name") or "").strip()
        or not str(case.get("client_phone") or "").strip()
        or not str(case.get("case_location") or "").strip()
        or not str(case.get("company_name") or "").strip()
    ):
        raise ValueError("free company lookup requires a complete consented lead")
    scope = f"{actor}|free_subject_confirm|{case_id}|free"
    return FreeGatewayAuthorization(
        actor=actor,
        purpose="free_subject_confirm",
        case_id=case_id,
        server_plan="free",
        authorization_id="free:" + hashlib.sha256(scope.encode("utf-8")).hexdigest()[:24],
        _proof=_FREE_AUTH_PROOF,
    )


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _as_cache_data(value: object) -> object:
    if not isinstance(value, dict):
        return value
    hit = copy.deepcopy(value)
    origin_source = hit.get("origin_data_source") or hit.get("data_source") or "live"
    origin_queried_at = hit.get("origin_queried_at") or hit.get("queried_at")
    hit.update({
        "data_source": "cache",
        "origin_data_source": origin_source,
        "origin_queried_at": origin_queried_at,
        "cache_hit_at": _now_iso(),
        "_cache_hit": True,
        "_tokens_cost_estimate": 0,
    })
    return hit


def _gateway_idempotency_key(
    *, authorization_reference: str, case_id: str, dataset_id: str,
    company_name: str, uscc: str, metadata: Optional[dict]
) -> str:
    version = str((metadata or {}).get("query_version") or "v1")
    identity = "|".join([
        authorization_reference,
        case_id,
        dataset_id,
        _normalized_name(company_name),
        _normalized_uscc(uscc),
        version,
    ])
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()


def _estimated_gateway_cost(metadata: Optional[dict]) -> int:
    explicit = (metadata or {}).get("estimated_points")
    if explicit is not None:
        return max(0, int(explicit))
    provider = (metadata or {}).get("provider_override")
    if not provider:
        from site_config import get_active_provider
        provider = get_active_provider()
    if provider == "seed_mock":
        return 0
    if provider == "qcc_mcp":
        return 6
    return 5


def _plan_budget(plan: str) -> int:
    return TIER_BUDGETS.get("consult" if plan == "lawyer_consult" else plan, 0)


def _serialize_result(result: QueryJobResult) -> dict:
    return asdict(result)


def _deserialize_result(payload: object) -> Optional[QueryJobResult]:
    if not isinstance(payload, dict):
        return None
    try:
        fields = QueryJobResult.__dataclass_fields__.keys()
        return QueryJobResult(**{key: payload[key] for key in fields if key in payload})
    except (TypeError, ValueError):
        return None


def _persist_gateway_order(order_id: str, candidate: dict) -> dict:
    persist_order(order_id, candidate)
    ORDER_STORE[order_id] = candidate
    return candidate


def _as_reused_result(result: QueryJobResult) -> QueryJobResult:
    reused = copy.deepcopy(result)
    if reused.ok:
        reused.data = _as_cache_data(reused.data)
        reused.source = "cache"
        reused.cache_status = SnapshotStatus.FRESH
        reused.estimated_points = 0
        reused.metadata["idempotency_reused"] = True
    return reused


def _record_gateway_cache_hit(
    *, key: str, order_id: str, case_id: str, dataset_id: str,
    subject_key: str, plan: str, accepted: bool, status: str = ""
) -> None:
    event = {
        "idempotency_key": key,
        "case_id": case_id,
        "dataset_id": dataset_id,
        "subject_key_digest": hashlib.sha256(subject_key.encode("utf-8")).hexdigest(),
        "plan": plan,
        "reserved_points": 0,
        "actual_points": 0,
        "status": status or ("cache_hit" if accepted else "cache_rejected"),
        "created_at": _now_iso(),
        "completed_at": _now_iso(),
    }
    with _GATEWAY_CONDITION:
        order = ORDER_STORE.get(order_id)
        if order is not None:
            candidate = copy.deepcopy(order)
            candidate.setdefault("provider_budget_reserved_points", 0)
            candidate.setdefault("provider_gateway_ledger", []).append(event)
            _persist_gateway_order(order_id, candidate)
        else:
            _GATEWAY_LEDGER.append(event)


def _find_persisted_order_result(order_id: str, key: str) -> Optional[QueryJobResult]:
    order = ORDER_STORE.get(order_id)
    if not order:
        return None
    for event in reversed(order.get("provider_gateway_ledger") or []):
        if event.get("idempotency_key") == key and event.get("status") == "completed":
            result = _deserialize_result(event.get("result"))
            if result is not None:
                return result
    return None


def _claim_gateway_entry(
    *, key: str, order_id: str, case_id: str, dataset_id: str,
    subject_key: str, plan: str, cost: int, job_id: str,
    authorization_reference: str,
) -> tuple[str, Optional[QueryJobResult]]:
    with _GATEWAY_CONDITION:
        while True:
            existing = _GATEWAY_ENTRIES.get(key)
            if not existing:
                break
            if existing["status"] == "pending":
                _GATEWAY_CONDITION.wait(timeout=30)
                continue
            reused = _as_reused_result(existing["result"])
            _record_gateway_cache_hit(
                key=key, order_id=order_id, case_id=case_id, dataset_id=dataset_id,
                subject_key=subject_key, plan=plan, accepted=reused.ok,
                status="idempotency_reused",
            )
            return ("reused", reused)

        persisted = _find_persisted_order_result(order_id, key) if order_id else None
        if persisted is not None:
            reused = _as_reused_result(persisted)
            _record_gateway_cache_hit(
                key=key, order_id=order_id, case_id=case_id, dataset_id=dataset_id,
                subject_key=subject_key, plan=plan, accepted=reused.ok,
                status="idempotency_reused",
            )
            _GATEWAY_ENTRIES[key] = {
                "status": "completed", "result": copy.deepcopy(persisted),
                "event": {}, "order_id": order_id, "cost": 0,
                "authorization_reference": authorization_reference,
            }
            return ("reused", reused)

        durable_claim = claim_gateway(
            idempotency_key=key,
            authorization_reference=authorization_reference,
            order_id=order_id,
            case_id=case_id,
            plan=plan,
            cost=cost,
            budget=_plan_budget(plan),
        )
        if durable_claim["action"] == "denied":
            denied_event = {
                "idempotency_key": key,
                "case_id": case_id,
                "dataset_id": dataset_id,
                "subject_key_digest": hashlib.sha256(
                    subject_key.encode("utf-8")
                ).hexdigest(),
                "plan": plan,
                "reserved_points": 0,
                "actual_points": 0,
                "status": "budget_denied",
                "created_at": _now_iso(),
            }
            order = ORDER_STORE.get(order_id)
            if order is not None:
                candidate = copy.deepcopy(order)
                candidate.setdefault("provider_gateway_ledger", []).append(denied_event)
                _persist_gateway_order(order_id, candidate)
            else:
                _GATEWAY_LEDGER.append(denied_event)
            return ("denied", QueryJobResult(
                job_id=job_id or "no_job_id",
                ok=False,
                error="provider budget would be exceeded",
                error_code="TIER_BUDGET_EXCEEDED",
            ))
        if durable_claim["action"] in {"uncertain", "completed"}:
            return ("uncertain", QueryJobResult(
                job_id=job_id or "no_job_id",
                ok=False,
                error="provider request already started; automatic retry is blocked",
                error_code="PROVIDER_CALL_UNCERTAIN",
            ))

        event = {
            "idempotency_key": key,
            "case_id": case_id,
            "dataset_id": dataset_id,
            "subject_key_digest": hashlib.sha256(subject_key.encode("utf-8")).hexdigest(),
            "plan": plan,
            "reserved_points": cost,
            "status": "reserved",
            "created_at": _now_iso(),
        }
        order = ORDER_STORE.get(order_id)
        if order is not None:
            reserved = int(order.get("provider_budget_reserved_points", 0))
            if reserved + cost > _plan_budget(plan):
                finalize_gateway(
                    key, ok=False, actual_points=0, result=None,
                    error_code="TIER_BUDGET_EXCEEDED",
                )
                event.update({"status": "budget_denied", "reserved_points": 0})
                candidate = copy.deepcopy(order)
                candidate.setdefault("provider_gateway_ledger", []).append(event)
                _persist_gateway_order(order_id, candidate)
                return ("denied", QueryJobResult(
                    job_id=job_id or "no_job_id", ok=False,
                    error="order provider budget would be exceeded",
                    error_code="TIER_BUDGET_EXCEEDED",
                ))
            candidate = copy.deepcopy(order)
            candidate["provider_budget_reserved_points"] = reserved + cost
            candidate.setdefault("provider_gateway_ledger", []).append(event)
            _persist_gateway_order(order_id, candidate)
        else:
            _GATEWAY_LEDGER.append(event)
        _GATEWAY_ENTRIES[key] = {
            "status": "pending", "result": None, "event": event,
            "order_id": order_id if order is not None else "", "cost": cost,
            "authorization_reference": authorization_reference,
        }
        return ("execute", None)


def _finalize_gateway_entry(key: str, result: QueryJobResult) -> None:
    if not key:
        return
    with _GATEWAY_CONDITION:
        entry = _GATEWAY_ENTRIES.get(key)
        if not entry or entry["status"] != "pending":
            return
        event = entry["event"]
        actual_points = max(0, int(result.estimated_points))
        final_status = (
            "completed" if result.ok
            else ("failed_billed" if actual_points > 0 else "failed_released")
        )
        event.update({
            "status": final_status,
            "actual_points": actual_points,
            "error_code": result.error_code,
            "completed_at": _now_iso(),
            "result": _serialize_result(result) if result.ok else None,
        })
        order_id = entry.get("order_id")
        if order_id:
            order = ORDER_STORE.get(order_id)
            if order is not None:
                release_points = max(0, entry["cost"] - actual_points)
                candidate = copy.deepcopy(order)
                candidate["provider_budget_reserved_points"] = max(
                    0, int(order.get("provider_budget_reserved_points", 0)) - release_points
                )
                for stored_event in reversed(candidate.get("provider_gateway_ledger") or []):
                    if stored_event.get("idempotency_key") == key and stored_event.get("status") == "reserved":
                        stored_event.update(event)
                        break
                _persist_gateway_order(order_id, candidate)
        finalize_gateway(
            key,
            ok=result.ok,
            actual_points=actual_points,
            result=None,
            error_code=result.error_code,
        )
        record_gateway_event(
            key,
            final_status,
            points=actual_points,
            metadata={
                "error_code": result.error_code,
                "provider": result.provider,
                "source": result.source,
            },
        )
        entry["status"] = "completed"
        entry["result"] = copy.deepcopy(result)
        _GATEWAY_CONDITION.notify_all()


class ProviderGateway:
    """任务书 §1.2:唯一供应商入口,所有外部调用必经这里"""

    @staticmethod
    def execute(
        *,
        dataset_id: str,
        subject_key: str,
        order_id: str = "",
        case_id: str = "",
        actor: str = "",
        purpose: str = "",
        job_id: str = "",
        uscc: str = "",
        company_name: str = "",
        person_name: str = "",
        tier: str = "free",
        target_list_record_id: str = "",
        purpose_detail: str = "",
        max_records: int = 1,
        metadata: Optional[dict] = None,
        admin_authorization: Optional[AdminGatewayAuthorization] = None,
        free_authorization: Optional[FreeGatewayAuthorization] = None,
    ) -> QueryJobResult:
        # 闸 1:必填字段检查
        if not (dataset_id and subject_key and actor):
            return QueryJobResult(
                job_id=job_id or "no_job_id",
                ok=False,
                error="dataset_id/subject_key/actor 必填",
                error_code="DIRECT_PROVIDER_CALL_FORBIDDEN",
            )

        admin_context = _validated_admin_context(
            admin_authorization, actor=actor, purpose=purpose, case_id=case_id
        )
        free_context = _validated_free_context(
            free_authorization, actor=actor, purpose=purpose, case_id=case_id
        )
        effective_plan = tier
        authorization_reference = order_id
        if dataset_id in {"company_detail", "company_search_list", *PAID_DATASETS.keys()}:
            if admin_authorization is not None and admin_context is None:
                return QueryJobResult(
                    job_id=job_id or "no_job_id",
                    ok=False,
                    error="administrator authorization scope is invalid",
                    error_code="ADMIN_AUTHORIZATION_INVALID",
                )
            if free_authorization is not None and free_context is None:
                return QueryJobResult(
                    job_id=job_id or "no_job_id",
                    ok=False,
                    error="free lookup authorization scope is invalid",
                    error_code="FREE_AUTHORIZATION_INVALID",
                )
            if admin_context is None and free_context is None:
                authorization_error = _validate_case_paid_order(case_id, order_id)
                if authorization_error:
                    return QueryJobResult(
                        job_id=job_id or "no_job_id",
                        ok=False,
                        error=authorization_error[1],
                        error_code=authorization_error[0],
                    )
                effective_plan = ORDER_STORE[order_id]["plan"]
            elif admin_context is not None:
                effective_plan = admin_context.server_plan
                authorization_reference = admin_context.authorization_id
            else:
                effective_plan = "free"
                authorization_reference = free_context.authorization_id

        # Translate product plan names and dataset IDs to the policy vocabulary.
        policy_tier = {
            "identity": "identity",
            "basic": "basic_59",
            "pro": "pro_99",
            "lawyer_consult": "lawyer_399",
        }.get(effective_plan, effective_plan)
        dataset_kind = (
            "overview" if dataset_id == "company_detail"
            else PAID_DATASETS[dataset_id].get("kind", "list") if dataset_id in PAID_DATASETS
            else dataset_id
        )
        if not is_dataset_kind_allowed(policy_tier, dataset_kind):
            return QueryJobResult(
                job_id=job_id or "no_job_id",
                ok=False,
                error=f"tier={effective_plan} 不允许 dataset_id={dataset_id}",
                error_code="DATASET_NOT_ALLOWED",
            )

        # 闸 3:90 天快照(任务书 §3)
        subject_type = "company" if uscc or company_name else "person"
        snapshot_person_id = (
            company_snapshot_cache_identity(company_name or subject_key)
            if subject_type == "company" and not uscc
            else person_name
        )
        snap = (
            snap_status(subject_type, uscc=uscc, person_id=snapshot_person_id)
            if dataset_id in {"company_detail", "company_search_list"}
            else {"status": SnapshotStatus.MISSING}
        )
        if snap["status"] == SnapshotStatus.FRESH:
            result = QueryJobResult(
                job_id=job_id or "no_job_id",
                ok=True,
                data=_as_cache_data(snap.get("data")),
                cache_status=SnapshotStatus.FRESH,
                source="cache",
                snapshot_id=f"{snap['subject_key']}@v{snap.get('version', 1)}",
                estimated_points=0,
            )
            if case_id:
                binding_error = _bind_verified_company_snapshot(
                    case_id=case_id,
                    requested_company_name=company_name or subject_key,
                    requested_uscc=uscc,
                    provider_result=result.data,
                )
                if binding_error:
                    result.ok = False
                    result.error = binding_error[1]
                    result.error_code = binding_error[0]
            cache_key = _gateway_idempotency_key(
                authorization_reference=authorization_reference,
                case_id=case_id,
                dataset_id=dataset_id,
                company_name=company_name or subject_key,
                uscc=uscc,
                metadata=metadata,
            )
            _record_gateway_cache_hit(
                key=cache_key,
                order_id=order_id,
                case_id=case_id,
                dataset_id=dataset_id,
                subject_key=subject_key,
                plan=effective_plan,
                accepted=result.ok,
            )
            result.metadata["idempotency_key"] = cache_key
            result.metadata["server_plan"] = effective_plan
            return result
        if snap["status"] == SnapshotStatus.NEGATIVE:
            result = QueryJobResult(
                job_id=job_id or "no_job_id",
                ok=True,
                data=None,
                cache_status=SnapshotStatus.NEGATIVE,
                source="cache",
                snapshot_id=f"{snap['subject_key']}@v{snap.get('version', 1)}",
                estimated_points=0,
                error="negative_cache:7 天内返空结果,不重试",
            )
            cache_key = _gateway_idempotency_key(
                authorization_reference=authorization_reference,
                case_id=case_id,
                dataset_id=dataset_id,
                company_name=company_name or subject_key,
                uscc=uscc,
                metadata=metadata,
            )
            _record_gateway_cache_hit(
                key=cache_key, order_id=order_id, case_id=case_id,
                dataset_id=dataset_id, subject_key=subject_key,
                plan=effective_plan, accepted=True, status="negative_cache_hit",
            )
            result.metadata["idempotency_key"] = cache_key
            result.metadata["server_plan"] = effective_plan
            return result
        if snap["status"] == SnapshotStatus.STALE:
            # 任务书 §3.2:stale 无刷新订单也不发请求
            if not order_id and free_context is None:
                return QueryJobResult(
                    job_id=job_id or "no_job_id",
                    ok=False,
                    data=snap.get("data"),
                    cache_status=SnapshotStatus.STALE,
                    source="cache",
                    snapshot_id=f"{snap['subject_key']}@v{snap.get('version', 1)}",
                    estimated_points=0,
                    error="快照已过期;需新付费刷新订单才重调",
                    error_code="SNAPSHOT_REFRESH_PAYMENT_REQUIRED",
                )
            # 有 order_id → 继续走真实调用(fresh path)
        if snap["status"] == SnapshotStatus.FAILED:
            # 任务书 §3.2:failed 不当成功缓存,但允许重试(订单必带)
            if not order_id and free_context is None:
                return QueryJobResult(
                    job_id=job_id or "no_job_id",
                    ok=False,
                    error="上次调用失败;需付费刷新订单才重试",
                    error_code="SNAPSHOT_REFRESH_PAYMENT_REQUIRED",
                )

        # 闸 4:dataset_id 路由
        if dataset_id in {"company_detail", "company_search_list", *PAID_DATASETS.keys()}:
            idempotency_key = _gateway_idempotency_key(
                authorization_reference=authorization_reference,
                case_id=case_id,
                dataset_id=dataset_id,
                company_name=company_name or subject_key,
                uscc=uscc,
                metadata=metadata,
            )
            claim, claimed_result = _claim_gateway_entry(
                key=idempotency_key,
                order_id=order_id,
                case_id=case_id,
                dataset_id=dataset_id,
                subject_key=subject_key,
                plan=effective_plan,
                cost=_estimated_gateway_cost(metadata),
                job_id=job_id,
                authorization_reference=authorization_reference,
            )
            if claim in {"reused", "denied", "uncertain"}:
                result = claimed_result
            else:
                try:
                    mark_gateway_inflight(idempotency_key)
                except RuntimeError:
                    result = QueryJobResult(
                        job_id=job_id or "no_job_id",
                        ok=False,
                        error="provider request state is uncertain; automatic retry is blocked",
                        error_code="PROVIDER_CALL_UNCERTAIN",
                    )
                    result.metadata["idempotency_key"] = idempotency_key
                    result.metadata["server_plan"] = effective_plan
                    return result
                if dataset_id in PAID_DATASETS:
                    try:
                        provider_data = _jinghai_query_company_dataset(
                            dataset_id,
                            subject_key=subject_key,
                            company_name=company_name,
                            uscc=uscc,
                            provider_company_id=str((metadata or {}).get("provider_company_id") or ""),
                            actor=actor,
                            job_id=job_id,
                            order_id=authorization_reference,
                            purpose=purpose,
                            max_records=max_records,
                        )
                    except Exception as exc:
                        result = QueryJobResult(
                            job_id=job_id or "no_job_id", ok=False,
                            error=str(exc), error_code=getattr(exc, "code", "PROVIDER_FAILED"),
                        )
                    else:
                        reason = provider_data.get("_reason", "provider_error")
                        result = QueryJobResult(
                            job_id=job_id or "no_job_id",
                            ok=bool(provider_data.get("found")),
                            data=provider_data,
                            provider="jinghai_rest",
                            source=provider_data.get("data_source", "provider_error"),
                            estimated_points=provider_data.get("_tokens_cost_estimate", 5),
                            cache_status=SnapshotStatus.MISSING,
                            error=None if provider_data.get("found") else reason,
                            error_code=None if provider_data.get("found") else (
                                "SUBJECT_MISMATCH" if reason == "subject_mismatch" else "PROVIDER_ERROR"
                            ),
                        )
                elif dataset_id == "company_search_list":
                    from site_config import get_active_provider
                    active_provider = (metadata or {}).get("provider_override") or get_active_provider()
                    if active_provider == "seed_mock":
                        result = _route_company_detail(
                            job_id=job_id, order_id=authorization_reference, actor=actor, purpose=purpose,
                            uscc=uscc, company_name=company_name or subject_key,
                            tier=effective_plan, target_list_record_id=target_list_record_id,
                            purpose_detail=purpose_detail, max_records=max_records,
                            metadata=metadata,
                        )
                    else:
                        try:
                            provider_data = _jinghai_search_company_exact(
                                company_name or subject_key,
                                job_id=job_id,
                                dataset_id="company_search_list",
                                order_id=authorization_reference,
                                actor=actor,
                                purpose=purpose,
                                uscc=uscc,
                            )
                        except Exception as exc:
                            result = QueryJobResult(
                                job_id=job_id or "no_job_id",
                                ok=False,
                                error=str(exc),
                                error_code=getattr(exc, "code", "PROVIDER_FAILED"),
                            )
                        else:
                            reason = provider_data.get("_reason", "not_found")
                            result = QueryJobResult(
                                job_id=job_id or "no_job_id",
                                ok=bool(provider_data.get("found")),
                                data=provider_data,
                                provider="jinghai_rest",
                                source=provider_data.get("data_source", "provider_error"),
                                estimated_points=provider_data.get("_tokens_cost_estimate", 5),
                                cache_status=SnapshotStatus.MISSING,
                                error=None if provider_data.get("found") else reason,
                                error_code=None if provider_data.get("found") else (
                                    "SUBJECT_MISMATCH" if reason in {"subject_mismatch", "subject_ambiguous"}
                                    else "PROVIDER_ERROR"
                                ),
                            )
                else:
                    result = _route_company_detail(
                        job_id=job_id, order_id=authorization_reference, actor=actor, purpose=purpose,
                        uscc=uscc, company_name=company_name or subject_key,
                        tier=effective_plan, target_list_record_id=target_list_record_id,
                        purpose_detail=purpose_detail, max_records=max_records,
                        metadata=metadata,
                    )
            result.metadata["idempotency_key"] = idempotency_key
            if result.ok and case_id and dataset_id in {"company_detail", "company_search_list"}:
                binding_error = _bind_verified_company_snapshot(
                    case_id=case_id,
                    requested_company_name=company_name or subject_key,
                    requested_uscc=uscc,
                    provider_result=result.data,
                )
                if binding_error:
                    result.ok = False
                    result.error = binding_error[1]
                    result.error_code = binding_error[0]
            if claim == "execute":
                _finalize_gateway_entry(idempotency_key, result)
            result.metadata["server_plan"] = effective_plan
            return result
        return QueryJobResult(
            job_id=job_id or "no_job_id",
            ok=False,
            error=f"未知 dataset_id={dataset_id}",
            error_code="DATASET_NOT_ALLOWED",
        )


def _validate_case_paid_order(case_id: str, order_id: str) -> Optional[tuple[str, str]]:
    if not case_id or not order_id:
        return ("PAYMENT_REQUIRED", "real case_id and paid order are required before company_detail query")
    order = ORDER_STORE.get(order_id)
    if not order or order.get("status") != "paid":
        return ("PAYMENT_REQUIRED", "paid order is required before company_detail query")
    if order.get("case_id") != case_id:
        return ("ORDER_CASE_MISMATCH", "order does not belong to the requested case")
    if order.get("plan") not in {"identity", "basic", "pro", "lawyer_consult"}:
        return ("DATASET_NOT_ALLOWED", "order plan does not permit company_detail")
    if case_id not in CASE_STORE:
        return ("CASE_NOT_FOUND", "case does not exist")
    return None


def _validated_admin_context(
    authorization: Optional[AdminGatewayAuthorization], *, actor: str, purpose: str, case_id: str
) -> Optional[AdminGatewayAuthorization]:
    if not isinstance(authorization, AdminGatewayAuthorization):
        return None
    if authorization._proof is not _ADMIN_AUTH_PROOF:
        return None
    if authorization.actor != actor or authorization.purpose != purpose:
        return None
    if authorization.case_id != case_id:
        return None
    return authorization


def _validated_free_context(
    authorization: Optional[FreeGatewayAuthorization], *, actor: str, purpose: str, case_id: str
) -> Optional[FreeGatewayAuthorization]:
    if not isinstance(authorization, FreeGatewayAuthorization):
        return None
    if authorization._proof is not _FREE_AUTH_PROOF:
        return None
    if authorization.actor != actor or authorization.purpose != purpose:
        return None
    if authorization.case_id != case_id or authorization.server_plan != "free":
        return None
    case = CASE_STORE.get(case_id)
    if not case or case.get("lead_captured") is not True or case.get("query_consent") is not True:
        return None
    return authorization


def _normalized_name(value: str) -> str:
    value = unicodedata.normalize("NFKC", value or "").strip().lower()
    return re.sub(r"\s+", "", value)


def _normalized_uscc(value: str) -> str:
    return re.sub(r"\s+", "", value or "").upper()


def _company_identity_matches(
    requested_name: str,
    requested_uscc: str,
    returned_name: str,
    returned_uscc: str,
) -> bool:
    if not returned_name or not returned_uscc:
        return False
    if requested_uscc:
        return _normalized_uscc(returned_uscc) == _normalized_uscc(requested_uscc)
    return _normalized_name(returned_name) == _normalized_name(requested_name)


def company_snapshot_cache_identity(company_name: str) -> str:
    digest = hashlib.sha256(_normalized_name(company_name).encode("utf-8")).hexdigest()
    return "name:" + digest


def _seed_mock_verification_allowed() -> bool:
    return os.getenv("ZHXB_ENV", "").strip().lower() in {"test", "development"}


def validate_bound_snapshot(case: dict, snapshot: object) -> Optional[tuple[str, str]]:
    """Validate that a snapshot is complete, successful and bound to this case subject."""
    if not isinstance(snapshot, dict) or snapshot.get("verified") is not True:
        return ("SUBJECT_NOT_VERIFIED", "案件尚无已核验企业快照")
    if snapshot.get("data_source") == "seed_mock" and not _seed_mock_verification_allowed():
        return ("PROVIDER_ERROR", "生产环境禁止把演示数据绑定为已核验企业快照")
    case_id = case.get("case_id") or case.get("clue_id") or ""
    case_name = (case.get("company_name") or case.get("subject_name") or "").strip()
    case_uscc = (case.get("credit_code") or "").strip()
    if not case_id or snapshot.get("case_id") != case_id:
        return ("SUBJECT_MISMATCH", "快照不属于当前案件")
    if not case_name:
        return ("SUBJECT_NOT_VERIFIED", "案件缺少待核验企业名称")
    trace_valid = (
        isinstance(snapshot.get("subject_key"), str)
        and bool(snapshot.get("subject_key", "").strip())
        and isinstance(snapshot.get("response_sha256"), str)
        and bool(re.fullmatch(r"[0-9a-fA-F]{64}", snapshot.get("response_sha256", "")))
        and isinstance(snapshot.get("queried_at"), str)
        and bool(snapshot.get("queried_at", "").strip())
        and snapshot.get("raw_status") in {200, "200", "Success", "success"}
        and snapshot.get("data_source") in {"live", "cache", "seed_mock"}
        and isinstance(snapshot.get("provider"), str)
        and bool(snapshot.get("provider", "").strip())
    )
    if snapshot.get("data_source") == "cache":
        trace_valid = trace_valid and (
            snapshot.get("origin_data_source") == "live"
            and bool(snapshot.get("origin_queried_at"))
            and bool(snapshot.get("cache_hit_at"))
            and snapshot.get("cache_hit") is True
            and snapshot.get("cost") == 0
        )
    if not trace_valid:
        return ("PROVIDER_ERROR", "企业快照缺少完整可追溯字段")
    requested_name = snapshot.get("requested_company_name") or ""
    requested_uscc = snapshot.get("requested_uscc") or ""
    company = snapshot.get("company")
    if not isinstance(company, dict):
        return ("PROVIDER_ERROR", "企业快照缺少返回主体")
    returned_name = company.get("current_name") or company.get("name") or ""
    returned_uscc = company.get("credit_code") or company.get("creditNumber") or ""
    requested_matches_case = _normalized_name(requested_name) == _normalized_name(case_name)
    if case_uscc and requested_uscc:
        requested_matches_case = _normalized_uscc(requested_uscc) == _normalized_uscc(case_uscc)
    if (
        not requested_matches_case
        or not _company_identity_matches(case_name, case_uscc, returned_name, returned_uscc)
        or not _company_identity_matches(requested_name, requested_uscc, returned_name, returned_uscc)
    ):
        return ("SUBJECT_MISMATCH", "企业快照主体与当前案件不一致")
    return None


def _bind_verified_company_snapshot(
    *,
    case_id: str,
    requested_company_name: str,
    requested_uscc: str,
    provider_result: object,
) -> Optional[tuple[str, str]]:
    if not isinstance(provider_result, dict):
        return ("PROVIDER_ERROR", "供应商未返回可核验的企业结果")
    if provider_result.get("data_source") == "seed_mock" and not _seed_mock_verification_allowed():
        return ("PROVIDER_ERROR", "生产环境禁止把演示数据绑定为已核验企业快照")
    trace_valid = (
        isinstance(provider_result.get("subject_key"), str)
        and bool(provider_result.get("subject_key").strip())
        and isinstance(provider_result.get("response_sha256"), str)
        and bool(re.fullmatch(r"[0-9a-fA-F]{64}", provider_result.get("response_sha256", "")))
        and isinstance(provider_result.get("queried_at"), str)
        and bool(provider_result.get("queried_at").strip())
        and provider_result.get("raw_status") is not None
        and provider_result.get("data_source") in {"live", "cache", "seed_mock"}
    )
    if not trace_valid:
        return ("PROVIDER_ERROR", "供应商结果缺少完整追溯字段，禁止绑定案件")
    fields = provider_result.get("data")
    if not isinstance(fields, dict):
        return ("PROVIDER_ERROR", "供应商未返回企业字段")
    returned_name = (
        fields.get("name") or fields.get("companyName") or fields.get("company_name")
        or fields.get("entName") or ""
    )
    returned_uscc = (
        fields.get("creditNumber") or fields.get("unifiedSocialCreditCode")
        or fields.get("creditCode") or fields.get("uscc") or ""
    )
    if (
        not _company_identity_matches(
            requested_company_name, requested_uscc, returned_name, returned_uscc
        )
    ):
        return ("SUBJECT_MISMATCH", "供应商企业身份与案件请求主体不一致")

    case = CASE_STORE[case_id]
    snapshot = {
        "verified": True,
        "case_id": case_id,
        "requested_company_name": requested_company_name,
        "requested_uscc": requested_uscc,
        "company": {**fields, "current_name": returned_name, "credit_code": returned_uscc},
        "company_fields": fields,
        "provider": provider_result.get("_source") or provider_result.get("provider") or "jinghai_rest",
        "subject_key": provider_result.get("subject_key"),
        "response_sha256": provider_result.get("response_sha256"),
        "queried_at": provider_result.get("queried_at"),
        "raw_status": provider_result.get("raw_status"),
        "data_source": provider_result.get("data_source"),
        "origin_data_source": provider_result.get("origin_data_source"),
        "origin_queried_at": provider_result.get("origin_queried_at"),
        "cache_hit_at": provider_result.get("cache_hit_at"),
        "cache_hit": bool(provider_result.get("_cache_hit", False)),
        "cost": provider_result.get("_tokens_cost_estimate", 0),
        "limitations": ["仅取得工商详情；案件、执行、财产未查询。"],
        "provider_company_id": (
            fields.get("id") or fields.get("companyId") or fields.get("keyNo")
            or fields.get("company_id") or ""
        ),
    }
    validation_error = validate_bound_snapshot(case, snapshot)
    if validation_error:
        return validation_error
    case["verified_company_snapshot"] = snapshot
    case["subject_verified"] = True
    case["verified_snapshot_id"] = snapshot["subject_key"]
    case["credit_code"] = returned_uscc
    case["provider_company_id"] = snapshot["provider_company_id"]
    persist_case(case_id, case)
    return None


def _route_company_detail(
    *, job_id: str, order_id: str, actor: str, purpose: str,
    uscc: str, company_name: str, tier: str, target_list_record_id: str,
    purpose_detail: str, max_records: int, metadata,
) -> QueryJobResult:
    # 任务书 §7:详情 dataset_id=company_detail_record 是后台详情单条
    # 普通列表走 company_detail(无 record 标识)
    # 这里只做列表,单条详情由 detail_research 端点处理
    # v1.1.0 A6:provider 优先读 site_config.json(后台可切 jinghai_rest/qcc_mcp/seed_mock,不改 .env)
    from site_config import get_active_provider
    provider_override = (metadata or {}).get("provider_override") if isinstance(metadata, dict) else None
    active_provider = provider_override or get_active_provider()

    if active_provider == "seed_mock":
        # 纯演示模式:不触网,0 成本,返回 seed mock(标红 data_source)
        from mcp_clients import _fallback_company_mock
        mock = _fallback_company_mock(company_name, reason="seed_mock 模式(后台设置)")
        mock = dict(mock)
        mock["subject_key"] = f"seed:{_normalized_name(company_name or subject_key) or uscc}"
        mock["response_sha256"] = hashlib.sha256(
            json.dumps(mock, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()
        mock["queried_at"] = datetime.now(timezone.utc).isoformat()
        mock["raw_status"] = 200
        mock["data_source"] = "seed_mock"
        return QueryJobResult(
            job_id=job_id or "no_job_id",
            ok=True,
            data=mock,
            provider="seed_mock",
            source="seed_mock",
            estimated_points=0,
            cache_status=SnapshotStatus.MISSING,
        )

    if active_provider == "qcc_mcp":
        # 企查查 MCP 白名单链路(get_company_by_query 1 分 + get_key_personnel 5 分)
        from mcp_clients import qcc_get_company_personnel
        try:
            r = qcc_get_company_personnel(company_name)
        except Exception as e:
            return QueryJobResult(job_id=job_id or "no_job_id", ok=False, error=str(e),
                                  error_code=getattr(e, "code", "PROVIDER_FAILED"))
        if not r or not r.get("found"):
            return QueryJobResult(
                job_id=job_id or "no_job_id", ok=False, data=r,
                error=(r or {}).get("_reason", "not_found"),
                error_code=(
                    "SUBJECT_MISMATCH"
                    if (r or {}).get("_reason") == "subject_mismatch"
                    else "PROVIDER_FAILED"
                ),
                source=(r or {}).get("data_source", "mock"),
                estimated_points=(r or {}).get("_tokens_cost_estimate", 0),
            )
        selected = r.get("selected_company") if isinstance(r, dict) else None
        selected = selected if isinstance(selected, dict) else {}
        existing_data = r.get("data") if isinstance(r.get("data"), dict) else {}
        canonical_name = (
            selected.get("企业名称") or selected.get("name")
            or selected.get("companyName") or r.get("company_name")
            or existing_data.get("name") or existing_data.get("companyName") or ""
        )
        canonical_uscc = (
            selected.get("统一社会信用代码") or selected.get("creditNumber")
            or selected.get("credit_code") or existing_data.get("creditNumber")
            or existing_data.get("credit_code") or ""
        )
        response_sha256 = r.get("_raw_response_sha256") or r.get("response_sha256")
        queried_at = r.get("_fetched_at") or r.get("queried_at")
        raw_status = r.get("_raw_status") or r.get("raw_status")
        if not canonical_name or not canonical_uscc or not response_sha256 or not queried_at or raw_status is None:
            return QueryJobResult(
                job_id=job_id or "no_job_id",
                ok=False,
                data={"found": False, "_reason": "missing_company_identity"},
                error="供应商结果缺少企业身份或追溯字段，禁止绑定案件",
                error_code="PROVIDER_ERROR",
                provider="qcc_mcp",
                source="provider_error",
                estimated_points=r.get("_tokens_cost_estimate", 6),
            )
        name_digest = hashlib.sha256(
            _normalized_name(canonical_name).encode("utf-8")
        ).hexdigest()[:16]
        source = "cache" if r.get("_cache_hit") else "live"
        adapted = {
            "found": True,
            "company_name": canonical_name,
            "data": {
                **existing_data,
                **selected,
                "name": canonical_name,
                "creditNumber": canonical_uscc,
                "key_personnel": r.get("key_personnel"),
            },
            "subject_key": f"company:{_normalized_uscc(canonical_uscc)}:{name_digest}",
            "response_sha256": response_sha256,
            "queried_at": queried_at,
            "raw_status": raw_status,
            "data_source": source,
            "provider": "qcc_mcp",
            "_cache_hit": bool(r.get("_cache_hit")),
            "_tokens_cost_estimate": r.get("_tokens_cost_estimate", 6),
        }
        return QueryJobResult(
            job_id=job_id or "no_job_id",
            ok=True,
            data=adapted,
            provider="qcc_mcp",
            source=source,
            estimated_points=adapted["_tokens_cost_estimate"],
            cache_status=SnapshotStatus.MISSING,
        )

    # 默认:鲸海 REST(jinghai_rest)
    try:
        result = _jinghai_get_company_detail(
            company_name,
            job_id=job_id,
            dataset_id="company_detail",
            order_id=order_id,
            actor=actor,
            purpose=purpose,
            uscc=uscc,
        )
    except Exception as e:
        return QueryJobResult(
            job_id=job_id or "no_job_id",
            ok=False,
            error=str(e),
            error_code=getattr(e, "code", "PROVIDER_FAILED"),
        )

    if not result.get("found"):
        reason = result.get("_reason", "not_found")
        if reason == "subject_mismatch":
            error_code = "SUBJECT_MISMATCH"
        elif reason == "missing_company_identity":
            error_code = "PROVIDER_ERROR"
        elif "未找到" in reason:
            error_code = "SUBJECT_INPUT_INVALID"
        else:
            error_code = "PROVIDER_FAILED"
        return QueryJobResult(
            job_id=job_id or "no_job_id",
            ok=False,
            data=result,
            error=reason,
            error_code=error_code,
            source=result.get("data_source", "mock"),
            estimated_points=0,
        )

    return QueryJobResult(
        job_id=job_id or "no_job_id",
        ok=True,
        data=result,
        provider="jinghai_rest",
        source=result.get("data_source", "live"),
        estimated_points=result.get("_tokens_cost_estimate", 5),
        cache_status=SnapshotStatus.MISSING,
    )
