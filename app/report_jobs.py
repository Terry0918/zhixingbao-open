# -*- coding: utf-8 -*-
"""Durable, idempotent paid-report orchestration."""
from __future__ import annotations

import copy
import threading
import time
import uuid
from typing import Any

from provider_gateway import ProviderGateway
from store import (
    CASE_STORE,
    ORDER_STORE,
    REPORT_JOB_STORE,
    persist_case,
    persist_report_job,
)


BASIC_MANIFEST = [
    "company_detail",
    "jh_10029_case_list",
    "jh_10031_termination_overview",
    "jh_10034_execution_list",
    "jh_10035_dishonest_list",
    "jh_10036_high_spending_list",
    "jh_10037_chattel_mortgage_list",
]
PRO_MANIFEST = BASIC_MANIFEST + [
    "jh_10004_shareholder_list",
    "jh_10006_key_person_list",
    "jh_10028_court_trial_list",
    "jh_court_notice_list",
]

DATASET_TARGETS = {
    "jh_10029_case_list": "filings",
    "jh_10031_termination_overview": "termination_overview",
    "jh_10034_execution_list": "execution_records",
    "jh_10035_dishonest_list": "dishonest_records",
    "jh_10036_high_spending_list": "high_spending_records",
    "jh_10037_chattel_mortgage_list": "chattel_mortgages",
    "jh_10004_shareholder_list": "shareholders",
    "jh_10006_key_person_list": "key_persons",
    "jh_10028_court_trial_list": "court_sessions",
    "jh_court_notice_list": "court_notices",
}

DATASET_LABELS = {
    "company_detail": "工商详情",
    "jh_10029_case_list": "立案",
    "jh_10031_termination_overview": "终本概况",
    "jh_10034_execution_list": "被执行",
    "jh_10035_dishonest_list": "失信",
    "jh_10036_high_spending_list": "限高",
    "jh_10037_chattel_mortgage_list": "动产抵押",
    "jh_10004_shareholder_list": "股东",
    "jh_10006_key_person_list": "主要人员",
    "jh_10028_court_trial_list": "开庭公告",
    "jh_court_notice_list": "法院公告",
}

TERMINAL = {"ready", "partial", "failed"}
SUBJECT_FATAL_CODES = {"SUBJECT_MISMATCH", "subject_mismatch"}
_LOCK = threading.RLock()
_RUNNING_THREADS: set[str] = set()


def manifest_for_plan(plan: str) -> list[str]:
    if plan == "basic":
        return list(BASIC_MANIFEST)
    if plan == "pro":
        return list(PRO_MANIFEST)
    raise ValueError("付费报告只支持 basic/pro")


def _now() -> int:
    return int(time.time())


def _store(job: dict) -> dict:
    job["updated_at"] = _now()
    persist_report_job(job["job_id"], job)
    REPORT_JOB_STORE[job["job_id"]] = job
    return job


def _find_job(case_id: str, order_id: str, plan: str) -> dict | None:
    return next((
        job for job in REPORT_JOB_STORE.values()
        if job.get("case_id") == case_id
        and job.get("order_id") == order_id
        and job.get("plan") == plan
    ), None)


def ensure_report_job(case_id: str, order_id: str, plan: str) -> dict:
    with _LOCK:
        existing = _find_job(case_id, order_id, plan)
        if existing:
            return existing
        case = CASE_STORE.get(case_id)
        order = ORDER_STORE.get(order_id)
        if not case:
            raise ValueError("case_not_found")
        if not order or order.get("status") != "paid":
            raise ValueError("payment_required")
        if order.get("case_id") != case_id or order.get("plan") != plan:
            raise ValueError("order_case_or_plan_mismatch")
        manifest = manifest_for_plan(plan)
        now = _now()
        job = {
            "job_id": "RPTJOB_" + uuid.uuid4().hex,
            "case_id": case_id,
            "order_id": order_id,
            "plan": plan,
            "status": "queued",
            "current_dataset": "",
            "completed_count": 0,
            "total_count": len(manifest),
            "datasets": {dataset_id: {"status": "pending"} for dataset_id in manifest},
            "created_at": now,
            "updated_at": now,
        }
        return _store(job)


def _dataset_trace(result_data: dict, *, status: str) -> dict:
    return {
        "status": status,
        "subject_key": result_data.get("subject_key", ""),
        "response_sha256": result_data.get("response_sha256", ""),
        "queried_at": result_data.get("queried_at", ""),
        "raw_status": result_data.get("raw_status"),
        "data_source": result_data.get("data_source", ""),
        "cache_hit": bool(result_data.get("_cache_hit")),
        "estimated_points": int(result_data.get("_tokens_cost_estimate") or 0),
        "records": copy.deepcopy(result_data.get("records", [])),
        "payload": copy.deepcopy(result_data.get("data", {})),
    }


def _merge_report_snapshot(case: dict, job: dict) -> dict:
    snapshot = copy.deepcopy(case.get("verified_company_snapshot") or {})
    snapshot.setdefault("case_id", job["case_id"])
    snapshot["paid_dataset_trace"] = {}
    paid_limitations: list[str] = []
    for dataset_id, state in job["datasets"].items():
        snapshot["paid_dataset_trace"][dataset_id] = {
            key: value for key, value in state.items()
            if key not in {"records", "payload"}
        }
        if state.get("status") not in {"success", "empty"}:
            paid_limitations.append(f"{DATASET_LABELS.get(dataset_id, dataset_id)}：本次未取得。")
            continue
        if dataset_id == "company_detail":
            if state.get("payload"):
                snapshot["company_fields"] = copy.deepcopy(state["payload"])
            continue
        target = DATASET_TARGETS.get(dataset_id)
        if not target:
            continue
        if dataset_id == "jh_10031_termination_overview":
            snapshot[target] = copy.deepcopy(state.get("payload") or {})
            snapshot["termination_records"] = (
                [copy.deepcopy(state["payload"])] if state.get("payload") else []
            )
        else:
            records = copy.deepcopy(state.get("records") or [])
            if dataset_id == "jh_10004_shareholder_list":
                records = [
                    {
                        **record,
                        "holding": record.get("holding") or record.get("shareholdingRatio") or "",
                        "subscribed": record.get("subscribed") or record.get("planPayedNumber") or "",
                        "paid_in": record.get("paid_in") or record.get("payedNumber") or "",
                    }
                    for record in records if isinstance(record, dict)
                ]
            snapshot[target] = records
        if dataset_id == "jh_10037_chattel_mortgage_list":
            snapshot["asset_clues"] = [
                {
                    **copy.deepcopy(record),
                    "category": "动产抵押",
                    "rank": "待核验",
                    "analysis": "已取得动产抵押登记记录，抵押标的、权利顺位和可处置价值需结合登记详情核验。",
                }
                for record in (state.get("records") or [])
                if isinstance(record, dict)
            ]
    existing_limitations = [
        str(value) for value in (snapshot.get("limitations") or [])
        if str(value).strip()
    ]
    snapshot["limitations"] = list(dict.fromkeys(existing_limitations + paid_limitations))
    snapshot["paid_report_job_id"] = job["job_id"]
    snapshot["paid_report_plan"] = job["plan"]
    snapshot["paid_datasets_completed_at"] = _now()
    return snapshot


def run_report_job(job_id: str) -> dict:
    with _LOCK:
        job = REPORT_JOB_STORE.get(job_id)
        if not job:
            raise ValueError("report_job_not_found")
        if job.get("status") in TERMINAL:
            return job
        case = CASE_STORE.get(job["case_id"])
        order = ORDER_STORE.get(job["order_id"])
        if not case or not order or order.get("status") != "paid" or order.get("case_id") != job["case_id"]:
            job.update({"status": "failed", "error_code": "PAYMENT_REQUIRED"})
            return _store(job)
        job["status"] = "running"
        _store(job)

    expected_subject_key = str(
        (case.get("verified_company_snapshot") or {}).get("subject_key") or ""
    )
    company_name = str(case.get("company_name") or case.get("subject_name") or "")
    uscc = str(case.get("credit_code") or "")
    any_failed = False

    for dataset_id in manifest_for_plan(job["plan"]):
        state = job["datasets"].get(dataset_id) or {"status": "pending"}
        if state.get("status") in {"success", "empty"}:
            continue
        job["current_dataset"] = dataset_id
        job["datasets"][dataset_id] = {"status": "running", "started_at": _now()}
        _store(job)
        result = ProviderGateway.execute(
            dataset_id=dataset_id,
            subject_key=expected_subject_key,
            order_id=job["order_id"],
            case_id=job["case_id"],
            actor=f"case:{job['case_id']}",
            purpose="paid_report",
            job_id=job["job_id"],
            uscc=uscc,
            company_name=company_name,
            tier=job["plan"],
            max_records=50,
            metadata={"provider_company_id": case.get("provider_company_id", "")},
        )
        if not result.ok:
            error_code = result.error_code or "PROVIDER_ERROR"
            job["datasets"][dataset_id] = {
                "status": "failed",
                "error_code": error_code,
                "message": result.error or "供应商暂时不可用",
                "completed_at": _now(),
            }
            any_failed = True
            if error_code in SUBJECT_FATAL_CODES:
                job.update({
                    "status": "failed",
                    "error_code": "SUBJECT_MISMATCH",
                    "current_dataset": "",
                })
                return _store(job)
            _store(job)
            continue

        data = result.data if isinstance(result.data, dict) else {}
        returned_subject_key = str(data.get("subject_key") or "")
        if expected_subject_key and returned_subject_key != expected_subject_key:
            job["datasets"][dataset_id] = {
                "status": "failed",
                "error_code": "SUBJECT_MISMATCH",
                "completed_at": _now(),
            }
            job.update({
                "status": "failed",
                "error_code": "SUBJECT_MISMATCH",
                "current_dataset": "",
            })
            return _store(job)
        records = data.get("records")
        status = "empty" if isinstance(records, list) and not records and dataset_id != "company_detail" else "success"
        trace = _dataset_trace(data, status=status)
        trace["completed_at"] = _now()
        job["datasets"][dataset_id] = trace
        job["completed_count"] = sum(
            item.get("status") in {"success", "empty"}
            for item in job["datasets"].values()
        )
        _store(job)

    job["current_dataset"] = ""
    job["status"] = "partial" if any_failed else "ready"
    job["report_snapshot"] = _merge_report_snapshot(case, job)
    candidate = copy.deepcopy(case)
    candidate["verified_company_snapshot"] = copy.deepcopy(job["report_snapshot"])
    persist_case(job["case_id"], candidate)
    CASE_STORE[job["case_id"]] = candidate
    return _store(job)


def get_report_job(job_id: str) -> dict | None:
    return REPORT_JOB_STORE.get(job_id)


def public_job_status(job: dict) -> dict:
    status = job.get("status")
    completed = max(0, int(job.get("completed_count", 0)))
    total = max(completed, int(job.get("total_count", 0)))
    now = int(time.time())
    if status in TERMINAL:
        eta = 0
    elif completed > 0:
        elapsed = max(1, now - int(job.get("created_at") or now))
        per_item = min(30, max(5, elapsed / completed))
        eta = min(1800, max(0, round((total - completed) * per_item)))
    else:
        eta = min(1800, max(0, total * 10))
    return {
        "job_id": job["job_id"],
        "case_id": job["case_id"],
        "order_id": job["order_id"],
        "plan": job["plan"],
        "status": job["status"],
        "current_dataset": job.get("current_dataset", ""),
        "completed_count": job.get("completed_count", 0),
        "total_count": job.get("total_count", 0),
        "datasets": {
            dataset_id: {
                key: value for key, value in state.items()
                if key not in {"records", "payload"}
            }
            for dataset_id, state in job.get("datasets", {}).items()
        },
        "error_code": job.get("error_code"),
        "updated_at": job.get("updated_at"),
        "estimated_seconds_remaining": eta,
        "estimated_ready_at": now + eta,
    }


def recover_report_jobs() -> int:
    recovered = 0
    with _LOCK:
        for job in REPORT_JOB_STORE.values():
            if job.get("status") == "running":
                job["status"] = "queued"
                job["current_dataset"] = ""
                _store(job)
                recovered += 1
    return recovered


def enqueue_report_job(job_id: str) -> None:
    with _LOCK:
        job = REPORT_JOB_STORE.get(job_id)
        if not job or job.get("status") in TERMINAL or job_id in _RUNNING_THREADS:
            return
        _RUNNING_THREADS.add(job_id)

    def worker() -> None:
        try:
            run_report_job(job_id)
        finally:
            with _LOCK:
                _RUNNING_THREADS.discard(job_id)

    threading.Thread(target=worker, name=f"zhxb-report-{job_id[-8:]}", daemon=True).start()


def ensure_and_enqueue(case_id: str, order_id: str, plan: str) -> dict:
    job = ensure_report_job(case_id, order_id, plan)
    enqueue_report_job(job["job_id"])
    return job


def resume_queued_jobs() -> int:
    recover_report_jobs()
    queued = [job["job_id"] for job in REPORT_JOB_STORE.values() if job.get("status") == "queued"]
    for job_id in queued:
        enqueue_report_job(job_id)
    return len(queued)


def reconcile_paid_report_jobs() -> int:
    """Repair the narrow crash window between payment persistence and job creation."""
    created = 0
    for order in list(ORDER_STORE.values()):
        if order.get("status") != "paid" or order.get("plan") not in {"basic", "pro"}:
            continue
        if order.get("case_id") not in CASE_STORE:
            continue
        existed = _find_job(order["case_id"], order["order_id"], order["plan"])
        job = ensure_report_job(order["case_id"], order["order_id"], order["plan"])
        if not existed:
            created += 1
        if job.get("status") in {"queued", "running"}:
            enqueue_report_job(job["job_id"])
    return created
