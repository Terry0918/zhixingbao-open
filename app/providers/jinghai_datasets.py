# -*- coding: utf-8 -*-
"""Verified Jinghai list/overview datasets used by paid report jobs."""
from __future__ import annotations

import hashlib
import json
import os
import time
from urllib.parse import quote

from mcp_clients import JH_CACHE_FILE, _jingxian_auth_headers, _load_cache, _save_cache, log_call
from providers.jinghai import (
    PROVIDER_NAME,
    _credential_is_usable,
    _normalize_company_name,
    _normalize_uscc,
    _parse_provider_json,
    _require_actor,
    _require_live_test,
    _reserve_budget,
)


DATASETS = {
    "jh_business_count": {
        "iface": "business_count", "method": "GET", "path": "/DataService/api/v3/company/business/count", "kind": "overview",
    },
    "jh_judicial_count": {
        "iface": "judicial_count", "method": "GET", "path": "/DataService/api/v3/company/judicial/count", "kind": "overview",
    },
    "jh_court_notice_list": {
        "iface": "court_notice", "method": "GET", "path": "/DataService/api/v3/company/courtNoticeList", "kind": "list",
    },
    "jh_latest_annual_report": {
        "iface": "annual_report", "method": "GET", "path": "/DataService/api/v3/company/annualReport", "kind": "overview",
        "estimated_points": 10,
    },
    "jh_10004_shareholder_list": {
        "iface": "10004", "method": "GET", "path": "/DataService/api/v3/company/shareholder", "kind": "list",
    },
    "jh_10006_key_person_list": {
        "iface": "10006", "method": "GET", "path": "/DataService/api/v3/company/keyPerson", "kind": "list",
    },
    "jh_10028_court_trial_list": {
        "iface": "10028", "method": "GET", "path": "/DataService/api/v3/company/courtTrialList", "kind": "list",
    },
    "jh_10029_case_list": {
        "iface": "10029", "method": "GET", "path": "/DataService/api/v3/company/casesInfoList", "kind": "list",
    },
    "jh_10031_termination_overview": {
        "iface": "10031", "method": "GET", "path": "/DataService/api/v3/company/termination", "kind": "overview",
    },
    "jh_10034_execution_list": {
        "iface": "10034", "method": "POST", "path": "/DataService/judicial/exec-person", "kind": "list",
    },
    "jh_10035_dishonest_list": {
        "iface": "10035", "method": "POST", "path": "/DataService/judicial/breach-of-trust", "kind": "list",
    },
    "jh_10036_high_spending_list": {
        "iface": "10036", "method": "POST", "path": "/DataService/judicial/high-spending", "kind": "list",
    },
    "jh_10037_chattel_mortgage_list": {
        "iface": "10037", "method": "POST", "path": "/DataService/judicial/chattel-mortgages", "kind": "list",
    },
}

CACHE_TTL_SECONDS = 90 * 24 * 60 * 60


def _cache_key(subject_key: str, dataset_id: str) -> str:
    digest = hashlib.sha256(f"{subject_key}|{dataset_id}|v1".encode("utf-8")).hexdigest()
    return f"rest:v3:dataset:{digest}"


def _cache_usable(entry: object, subject_key: str, dataset_id: str) -> bool:
    if not isinstance(entry, dict):
        return False
    if entry.get("subject_key") != subject_key or entry.get("dataset_id") != dataset_id:
        return False
    if not isinstance(entry.get("response_sha256"), str) or len(entry["response_sha256"]) != 64:
        return False
    try:
        queried = time.mktime(time.strptime(entry["queried_at"], "%Y-%m-%dT%H:%M:%S"))
    except (KeyError, TypeError, ValueError, OverflowError):
        return False
    return -300 <= time.time() - queried <= CACHE_TTL_SECONDS


def _records_from_data(data: object) -> list:
    if isinstance(data, list):
        return data
    if not isinstance(data, dict):
        return []
    for key in ("records", "list", "items", "rows"):
        value = data.get(key)
        if isinstance(value, list):
            return value
    return []


def _response_identity(payload: dict) -> tuple[str, str]:
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    name = (
        payload.get("companyName") or payload.get("name")
        or data.get("companyName") or data.get("name") or ""
    )
    uscc = (
        payload.get("creditNumber") or payload.get("creditCode") or payload.get("uscc")
        or data.get("creditNumber") or data.get("creditCode") or data.get("uscc") or ""
    )
    return str(name), str(uscc)


def query_company_dataset(
    dataset_id: str,
    *,
    subject_key: str,
    company_name: str,
    uscc: str,
    provider_company_id: str = "",
    actor: str,
    job_id: str,
    order_id: str,
    purpose: str,
    max_records: int = 50,
) -> dict:
    _require_actor(actor)
    definition = DATASETS.get(dataset_id)
    if not definition:
        return {"found": False, "_reason": "dataset_not_allowed", "data_source": "provider_error"}
    if not subject_key or not company_name or not uscc:
        return {"found": False, "_reason": "subject_not_verified", "data_source": "provider_error"}

    cache = _load_cache(JH_CACHE_FILE)
    key = _cache_key(subject_key, dataset_id)
    cached = cache.get(key)
    if _cache_usable(cached, subject_key, dataset_id):
        hit = dict(cached)
        hit["origin_data_source"] = hit.get("origin_data_source") or hit.get("data_source")
        hit["data_source"] = "cache"
        hit["_cache_hit"] = True
        hit["_tokens_cost_estimate"] = 0
        log_call("jh-rest", definition["iface"], 0, "ok", cached=True, subject_name=company_name, subject_id=uscc)
        return hit

    _require_live_test()
    app_id = os.environ.get("JINGXIAN_APP_ID", os.environ.get("JINGHAI_APP_ID", "")).strip()
    secret = os.environ.get("JINGXIAN_API_SECRET", os.environ.get("JINGHAI_API_KEY", "")).strip()
    if not _credential_is_usable(app_id) or not _credential_is_usable(secret):
        return {"found": False, "_reason": "credentials_not_set", "data_source": "provider_error"}

    _reserve_budget(order_id or job_id or actor)
    base = os.environ.get("JINGXIAN_API_BASE", "https://www.kqdaas.com").rstrip("/")
    provider_id = provider_company_id.strip()
    normalized_uscc = _normalize_uscc(uscc)
    if provider_id:
        bound_id = provider_id
        query_type = None
    elif normalized_uscc:
        bound_id = normalized_uscc
        query_type = 2
    else:
        bound_id = company_name.strip()
        query_type = 1
    url = f"{base}{definition['path']}/{quote(bound_id, safe='')}"
    headers = {**_jingxian_auth_headers(app_id, secret), "Content-Type": "application/json"}
    body = {
        "tag": "0",
        "pageIndex": 1,
        "pageSize": min(max(1, int(max_records)), 50),
    }
    if query_type is not None:
        body["queryType"] = query_type
    try:
        import requests
        if definition["method"] == "POST":
            response = requests.post(url, headers=headers, json=body, timeout=(3.05, 15))
        else:
            params = {"pageIndex": 1, "pageSize": body["pageSize"]}
            if query_type is not None:
                params["queryType"] = query_type
            response = requests.get(url, headers=headers, params=params, timeout=(3.05, 15))
        raw = response.content if isinstance(response.content, bytes) else response.text.encode("utf-8")
        text = response.text
        status = response.status_code
    except Exception as exc:
        reason = f"{type(exc).__name__}: {str(exc)[:120]}"
        log_call("jh-rest", definition["iface"], 0, "fail", err=reason, subject_name=company_name, subject_id=uscc)
        return {"found": False, "_reason": reason, "data_source": "provider_error"}

    payload = _parse_provider_json(raw, text)
    if dataset_id == "jh_latest_annual_report" and status == 200:
        annuals = _records_from_data(payload.get("data"))
        latest = max(
            (item for item in annuals if isinstance(item, dict)),
            key=lambda item: (item.get("reportDate") or 0, str(item.get("id") or "")),
            default=None,
        )
        annual_id = str((latest or {}).get("id") or "").strip()
        if annual_id:
            detail_url = f"{base}/DataService/api/v3/company/annualReportDetail/{quote(annual_id, safe='')}"
            try:
                detail_response = requests.get(detail_url, headers=headers, timeout=(3.05, 15))
                detail_raw = detail_response.content if isinstance(detail_response.content, bytes) else detail_response.text.encode("utf-8")
                detail_payload = _parse_provider_json(detail_raw, detail_response.text)
            except Exception as exc:
                reason = f"{type(exc).__name__}: {str(exc)[:120]}"
                log_call("jh-rest", "annual_report_detail", 5, "fail", err=reason, subject_name=company_name, subject_id=uscc)
                return {"found": False, "_reason": reason, "data_source": "provider_error"}
            detail_ok = detail_response.status_code == 200 and (
                detail_payload.get("status") == 200 or detail_payload.get("errcode") == 200
                or detail_payload.get("code") == 200 or detail_payload.get("success") is True
            )
            if not detail_ok:
                return {"found": False, "_reason": "annual_report_detail_failed", "data_source": "provider_error"}
            payload = dict(payload)
            payload["data"] = {"report": latest, "detail": detail_payload.get("data") or {}}
            raw = raw + b"\n" + detail_raw
    business_ok = status == 200 and (
        payload.get("status") == 200 or payload.get("errcode") == 200
        or payload.get("code") == 200 or payload.get("success") is True
    )
    returned_name, returned_uscc = _response_identity(payload)
    if returned_name and _normalize_company_name(returned_name) != _normalize_company_name(company_name):
        business_ok = False
        reason = "subject_mismatch"
    elif returned_uscc and _normalize_uscc(returned_uscc) != _normalize_uscc(uscc):
        business_ok = False
        reason = "subject_mismatch"
    else:
        reason = "provider_error"

    data = payload.get("data")
    records = _records_from_data(data)
    out = {
        "found": bool(business_ok),
        "dataset_id": dataset_id,
        "records": records,
        "data": data if isinstance(data, dict) else {},
        "subject_key": subject_key,
        "response_sha256": hashlib.sha256(raw).hexdigest(),
        "queried_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "raw_status": payload.get("status") or payload.get("errcode") or payload.get("code"),
        "raw_message": payload.get("message") or payload.get("errmsg") or payload.get("msg"),
        "data_source": "live" if business_ok else "provider_error",
        "_cache_hit": False,
        "_tokens_cost_estimate": int(definition.get("estimated_points", 5)),
        "_source": PROVIDER_NAME,
        "_job_id": job_id,
        "_order_id": order_id,
        "_purpose": purpose,
    }
    if business_ok:
        cache[key] = out
        _save_cache(JH_CACHE_FILE, cache)
        log_call("jh-rest", definition["iface"], int(definition.get("estimated_points", 5)), "ok", subject_name=company_name, subject_id=uscc)
    else:
        out["_reason"] = reason if reason == "subject_mismatch" else (
            f"http_or_business_status:{status}:{out['raw_status']}"
        )
        log_call("jh-rest", definition["iface"], 5, "fail", err=out["_reason"], subject_name=company_name, subject_id=uscc)
    return out
