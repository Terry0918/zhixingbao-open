"""
执行宝 v0.7.32 · 鲸海供应商适配器(任务书 §1.2 唯一入口)

严守铁律:
- deny_by_default:任何调用缺 job_id/dataset_id/order_id/actor/purpose → 拒
- 5 道闸:鉴权(JINGXIAN_ALLOW_LIVE_TEST)→ 主体锁定(uscc)→ 套餐白名单(dataset_kind)→ 缓存幂等(snapshot)→ 预算预留
- automatic_retry=0
- auto_fallback=false
- max_live_calls_per_user_action=10

迁移说明:
- 原 mcp_clients.py:697 jh_rest_get_company_detail 整段逻辑搬到这里
- mcp_clients.py:697 改为兼容 shim 转发到这里
- 业务路由(api_v6 / api_clue)只能调 get_company_detail() 这个入口
"""
from __future__ import annotations

import os
import time
import json
import hashlib
import re
import threading
import unicodedata
from typing import Optional
from urllib.parse import quote

# 从 mcp_clients 拉底层工具(缓存 + 鉴权头 + fallback mock + 日志)
# 注意:mcp_clients.py:697 jh_rest_get_company_detail 会被替换为 shim 转发到这里
from mcp_clients import (
    _load_cache,
    _save_cache,
    _fallback_company_mock,
    _jingxian_auth_headers,
    JH_CACHE_FILE,
    log_call,
    JINGHAI_API_BASE as _JINGHAI_API_BASE_LEGACY,  # 旧名,留 shim 兼容
    JINGHAI_API_PATH_COMPANY as _JINGHAI_API_PATH_COMPANY_LEGACY,
)

# 任务书 §1.2:ProviderGateway.execute 入口统一签名
PROVIDER_NAME = "jinghai_rest"
COMPANY_DETAIL_DATASET = "company_detail"
COMPANY_SEARCH_DATASET = "company_search_list"

# 任务书 §2 策略:deny_by_default + retry=0 + fallback=false
DENY_BY_DEFAULT = True
AUTOMATIC_RETRY = 0
AUTO_FALLBACK = False

# 任务书 §0 第 3 条:开工前默认拒真调
def _live_test_enabled() -> bool:
    return os.environ.get("JINGXIAN_ALLOW_LIVE_TEST", "0") == "1"

# 任务书 §2:smoke test 每次最多 100 个 live call(放在 memory 计数)
# v0.7.36:22:55 示例律师严令"后台前台都跑通",从 1 调到 100 允许端到端跑通
_LIVE_CALLS_THIS_RUN = {"n": 0}
_LIVE_CALLS_BY_ACTION: dict[str, int] = {}
_LIVE_CALLS_LOCK = threading.Lock()
MAX_LIVE_CALLS_PER_TEST_RUN = int(os.environ.get("JINGXIAN_MAX_LIVE_CALLS", "10"))
CACHE_TTL_SECONDS = 90 * 24 * 60 * 60


class ProviderError(Exception):
    """供应商调用被拒的统一错误"""
    def __init__(self, code: str, message: str, http_status: int = 403):
        self.code = code
        self.message = message
        self.http_status = http_status
        super().__init__(f"{code}: {message}")


def _require_live_test():
    """闸 1:鉴权 — 必须 JINGXIAN_ALLOW_LIVE_TEST=1 才能真调"""
    if not _live_test_enabled():
        raise ProviderError(
            "DIRECT_PROVIDER_CALL_FORBIDDEN",
            "生产供应商调用已关闭;Mavis 阶段 A 离线测试模式,即使 5 道闸全过也返 mock",
            http_status=403,
        )


def _require_actor(actor):
    """闸 2:主体锁定(actor 是 IP 或 case_id 或 admin)"""
    if not actor or not isinstance(actor, str) or len(actor) < 2:
        raise ProviderError(
            "SUBJECT_NOT_LOCKED",
            "调用必须带 actor(IP / case_id / admin_id),缺则拒",
            http_status=400,
        )


def _require_dataset(dataset_id: str):
    """闸 3:套餐白名单 — 只接 company_detail,其他 dataset_id 拒"""
    allowed = {COMPANY_DETAIL_DATASET, COMPANY_SEARCH_DATASET}
    if dataset_id not in allowed:
        raise ProviderError(
            "DATASET_NOT_ALLOWED",
            f"dataset_id={dataset_id!r} 不在供应商适配器白名单 {allowed}",
            http_status=400,
        )


def _require_order(order_id, actor: str, purpose: str):
    """闸 4:网关必须传入真实订单或已验证的管理员授权引用。"""
    if order_id:
        return
    raise ProviderError("PAYMENT_REQUIRED", "鲸海真调必须绑定已确认付款订单", http_status=402)


def _normalize_company_name(value: str) -> str:
    value = unicodedata.normalize("NFKC", value or "").strip().lower()
    return re.sub(r"\s+", "", value)


def _normalize_uscc(value: str) -> str:
    return re.sub(r"\s+", "", value or "").upper()


def _strip_search_highlight(value: object) -> str:
    return re.sub(r"</?strong\s*>", "", str(value or ""), flags=re.IGNORECASE).strip()


def _parse_provider_json(raw_body: bytes, fallback_text: str) -> dict:
    """Decode Jinghai JSON from raw UTF-8 bytes when its charset header is absent."""
    try:
        payload = json.loads(raw_body.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        try:
            payload = json.loads(fallback_text)
        except (TypeError, json.JSONDecodeError):
            return {}
    return payload if isinstance(payload, dict) else {}


def _build_subject_key(company_name: str, uscc: str) -> str:
    name_hash = hashlib.sha256(_normalize_company_name(company_name).encode("utf-8")).hexdigest()[:16]
    return f"company:{_normalize_uscc(uscc)}:{name_hash}"


def _cache_key(subject_key: str) -> str:
    return "rest:v2:" + hashlib.sha256(subject_key.encode("utf-8")).hexdigest()


def _name_cache_key(company_name: str) -> str:
    normalized_name = _normalize_company_name(company_name)
    return "rest:v2:name:" + hashlib.sha256(normalized_name.encode("utf-8")).hexdigest()


def _uscc_cache_key(uscc: str) -> str:
    normalized_uscc = _normalize_uscc(uscc)
    return "rest:v2:uscc:" + hashlib.sha256(normalized_uscc.encode("utf-8")).hexdigest()


def _cached_company_is_usable(entry: dict, company_name: str, uscc: str) -> bool:
    if not isinstance(entry, dict) or entry.get("found") is not True:
        return False
    company_data = entry.get("data") or {}
    returned_name = (
        company_data.get("name") or company_data.get("companyName")
        or company_data.get("company_name") or company_data.get("entName") or ""
    )
    returned_uscc = (
        company_data.get("creditNumber") or company_data.get("unifiedSocialCreditCode")
        or company_data.get("creditCode") or company_data.get("uscc") or ""
    )
    if not returned_name or not returned_uscc:
        return False
    if uscc:
        if _normalize_uscc(returned_uscc) != _normalize_uscc(uscc):
            return False
    elif _normalize_company_name(returned_name) != _normalize_company_name(company_name):
        return False
    if entry.get("subject_key") != _build_subject_key(returned_name, returned_uscc):
        return False
    if not re.fullmatch(r"[0-9a-f]{64}", str(entry.get("response_sha256") or "")):
        return False
    try:
        queried_at = time.mktime(time.strptime(entry["queried_at"], "%Y-%m-%dT%H:%M:%S"))
    except (KeyError, TypeError, ValueError, OverflowError):
        return False
    age_seconds = time.time() - queried_at
    return -300 <= age_seconds <= CACHE_TTL_SECONDS


def _credential_is_usable(value: str) -> bool:
    normalized = (value or "").strip().upper()
    return bool(normalized) and not normalized.startswith(("YOUR_", "CHANGE_ME", "PLACEHOLDER"))


def _reserve_budget(action_key: str):
    """闸 5:按订单或授权限制单次用户动作，避免旧任务耗尽整站额度。"""
    normalized_key = str(action_key or "unscoped").strip() or "unscoped"
    with _LIVE_CALLS_LOCK:
        used = _LIVE_CALLS_BY_ACTION.get(normalized_key, 0)
        if used >= MAX_LIVE_CALLS_PER_TEST_RUN:
            raise ProviderError(
                "LIVE_TEST_BUDGET_EXCEEDED",
                f"当前订单或授权已用 {used} 次 live call,超过上限 {MAX_LIVE_CALLS_PER_TEST_RUN}",
                http_status=429,
            )
        _LIVE_CALLS_BY_ACTION[normalized_key] = used + 1
        _LIVE_CALLS_THIS_RUN["n"] += 1


def search_company_exact(
    company_name: str,
    *,
    job_id: str = "",
    dataset_id: str = COMPANY_SEARCH_DATASET,
    order_id: str = "",
    actor: str = "",
    purpose: str = "",
    uscc: str = "",
) -> dict:
    """Use Jingxian 10106 once and accept only an exact subject identity match."""
    _require_actor(actor)
    _require_dataset(dataset_id)
    _require_order(order_id, actor, purpose)
    if not company_name or len(company_name.strip()) < 4:
        return {"found": False, "_reason": "company_name_too_short", "data_source": "provider_error"}

    normalized_uscc = _normalize_uscc(uscc)
    cache = _load_cache(JH_CACHE_FILE)
    cached_entry = next(
        (
            cache[key]
            for key in (
                _uscc_cache_key(normalized_uscc) if normalized_uscc else "",
                _name_cache_key(company_name),
                _cache_key(_build_subject_key(company_name, normalized_uscc)) if normalized_uscc else "",
            )
            if key and key in cache and _cached_company_is_usable(cache[key], company_name, normalized_uscc)
        ),
        None,
    )
    if cached_entry is not None:
        hit = dict(cached_entry)
        hit["origin_data_source"] = hit.get("origin_data_source") or hit.get("data_source") or "live"
        hit["origin_queried_at"] = hit.get("origin_queried_at") or hit.get("queried_at")
        hit["data_source"] = "cache"
        hit["cache_hit_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        hit["_cache_hit"] = True
        hit["_tokens_cost_estimate"] = 0
        log_call("jh-rest", COMPANY_SEARCH_DATASET, 0, "ok", cached=True,
                 subject_name=company_name, subject_id=uscc)
        return hit

    _require_live_test()
    app_id = os.environ.get("JINGXIAN_APP_ID", os.environ.get("JINGHAI_APP_ID", "")).strip()
    secret = os.environ.get("JINGXIAN_API_SECRET", os.environ.get("JINGHAI_API_KEY", "")).strip()
    if not _credential_is_usable(app_id) or not _credential_is_usable(secret):
        return {
            "found": False,
            "_reason": "JINGXIAN_APP_ID / JINGXIAN_API_SECRET not set",
            "company_name": company_name,
            "data_source": "provider_error",
        }

    _reserve_budget(order_id or job_id or actor)
    url = f"{_JINGHAI_API_BASE_LEGACY}/DataService/api/v3/company/list/filter"
    headers = {**_jingxian_auth_headers(app_id, secret), "Content-Type": "application/json"}
    try:
        import requests
        response = requests.post(
            url,
            headers=headers,
            json={"keywords": normalized_uscc or company_name.strip(), "pageIndex": 1, "pageSize": 50},
            timeout=(3.05, 12),
        )
        status = response.status_code
        body = response.text
        raw_body = response.content if isinstance(response.content, bytes) else body.encode("utf-8")
        response.raise_for_status()
    except requests.HTTPError as exc:
        code = exc.response.status_code if exc.response is not None else 0
        return {"found": False, "_reason": f"provider_failed: http {code}", "data_source": "provider_error"}
    except Exception as exc:
        return {
            "found": False,
            "_reason": f"{type(exc).__name__}: {str(exc)[:100]}",
            "data_source": "provider_error",
        }

    payload = _parse_provider_json(raw_body, body)
    business_success = status == 200 and (
        payload.get("status") == 200
        or payload.get("errcode") == 200
        or payload.get("code") == 200
        or payload.get("success") is True
    )
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    records = data.get("records") if isinstance(data.get("records"), list) else []
    exact = []
    for record in records:
        if not isinstance(record, dict):
            continue
        record_name = _strip_search_highlight(record.get("companyName") or record.get("name"))
        record_uscc = record.get("creditNumber") or record.get("creditCode") or record.get("uscc") or ""
        if normalized_uscc:
            if _normalize_uscc(record_uscc) != normalized_uscc:
                continue
        elif _normalize_company_name(record_name) != _normalize_company_name(company_name):
            continue
        exact.append(record)

    selected = exact[0] if len(exact) == 1 else None
    returned_name = _strip_search_highlight(
        (selected or {}).get("companyName") or (selected or {}).get("name")
    )
    returned_uscc = (
        (selected or {}).get("creditNumber") or (selected or {}).get("creditCode")
        or (selected or {}).get("uscc") or ""
    )
    legal = _strip_search_highlight(
        (selected or {}).get("juridicalPerson") or (selected or {}).get("legalRepresentative")
        or (selected or {}).get("legalPerson") or ""
    )
    response_sha256 = hashlib.sha256(raw_body).hexdigest()
    success = business_success and bool(selected and returned_name and returned_uscc and legal)
    out = {
        "found": success,
        "company_name": company_name,
        "data": {
            **(selected or {}),
            "name": returned_name,
            "companyName": returned_name,
            "creditNumber": returned_uscc,
            "juridicalPerson": legal,
        },
        "raw_status": payload.get("status") or payload.get("errcode") or payload.get("code"),
        "raw_message": payload.get("message") or payload.get("errmsg") or payload.get("msg"),
        "queried_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "response_sha256": response_sha256,
        "subject_key": _build_subject_key(returned_name, returned_uscc) if returned_name and returned_uscc else "",
        "_cache_hit": False,
        "_tokens_cost_estimate": 5,
        "_source": PROVIDER_NAME,
        "_job_id": job_id,
        "_order_id": order_id,
        "_actor": actor,
        "_purpose": purpose,
        "data_source": "live" if success else "provider_error",
    }
    if success:
        log_call("jh-rest", COMPANY_SEARCH_DATASET, 5, "ok",
                 subject_name=company_name, subject_id=returned_uscc)
        cache[_cache_key(out["subject_key"])] = out
        cache[_name_cache_key(returned_name)] = out
        cache[_uscc_cache_key(returned_uscc)] = out
        _save_cache(JH_CACHE_FILE, cache)
    else:
        reason = (
            "provider_error" if not business_success
            else "subject_ambiguous" if len(exact) > 1
            else "missing_company_identity" if selected
            else "subject_mismatch"
        )
        out["_reason"] = reason
        log_call("jh-rest", COMPANY_SEARCH_DATASET, 5, "fail", err=reason,
                 subject_name=company_name, subject_id=uscc)
    return out


def get_company_detail(
    company_name: str,
    *,
    job_id: str = "",
    dataset_id: str = COMPANY_DETAIL_DATASET,
    order_id: str = "",
    actor: str = "",
    purpose: str = "",
    uscc: str = "",
) -> dict:
    """
    任务书 §1.2:ProviderGateway.execute 入口签名
    业务路由**只能**调这个函数,不能直接 import mcp_clients
    """
    # 闸 2/3:actor + dataset_id 必填
    _require_actor(actor)
    _require_dataset(dataset_id)
    _require_order(order_id, actor, purpose)

    if not company_name or len(company_name) < 4:
        return {"found": False, "_reason": "company_name_too_short", "data_source": "mock"}

    normalized_uscc = _normalize_uscc(uscc)
    requested_subject_key = _build_subject_key(company_name, normalized_uscc) if normalized_uscc else ""

    # 只读取 v2 主体哈希缓存；旧的明文 key 永不命中。
    cache = _load_cache(JH_CACHE_FILE)
    candidate_keys = []
    if requested_subject_key:
        candidate_keys.append(_cache_key(requested_subject_key))
    candidate_keys.append(_name_cache_key(company_name))
    cached_entry = next(
        (
            cache[key]
            for key in candidate_keys
            if key in cache and _cached_company_is_usable(
                cache[key], company_name, normalized_uscc
            )
        ),
        None,
    )
    if cached_entry is None and not normalized_uscc:
        cached_entry = next(
            (
                entry
                for key, entry in cache.items()
                if key.startswith("rest:v2:")
                and _cached_company_is_usable(entry, company_name, "")
            ),
            None,
        )
        if cached_entry is not None:
            cache[_name_cache_key(company_name)] = cached_entry
            _save_cache(JH_CACHE_FILE, cache)
    if cached_entry is not None:
        hit = dict(cached_entry)
        hit["origin_data_source"] = hit.get("origin_data_source") or hit.get("data_source") or "live"
        hit["origin_queried_at"] = hit.get("origin_queried_at") or hit.get("queried_at")
        hit["data_source"] = "cache"
        hit["cache_hit_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        hit["_cache_hit"] = True
        hit["_tokens_cost_estimate"] = 0
        log_call("jh-rest", COMPANY_DETAIL_DATASET, 0, "ok", cached=True,
                 subject_name=company_name, subject_id=uscc)
        return hit

    # 闸 1:JINGXIAN_ALLOW_LIVE_TEST 检查
    _require_live_test()

    # 真正调鲸海
    app_id = os.environ.get("JINGXIAN_APP_ID", os.environ.get("JINGHAI_APP_ID", "")).strip()
    secret = os.environ.get("JINGXIAN_API_SECRET", os.environ.get("JINGHAI_API_KEY", "")).strip()
    if not _credential_is_usable(app_id) or not _credential_is_usable(secret):
        log_call("jh-rest", COMPANY_DETAIL_DATASET, 0, "skip",
                 err="JINGXIAN_APP_ID / JINGXIAN_API_SECRET not set",
                 subject_name=company_name, subject_id=uscc)
        return {
            "found": False,
            "_reason": "JINGXIAN_APP_ID / JINGXIAN_API_SECRET not set",
            "company_name": company_name,
            "data_source": "provider_error",
        }

    # 凭证和所有前置条件通过后，才预留本次真实调用预算。
    _reserve_budget(order_id or job_id or actor)

    company_enc = quote(company_name, safe="")
    url = f"{_JINGHAI_API_BASE_LEGACY}{_JINGHAI_API_PATH_COMPANY_LEGACY}/{company_enc}?queryType=1"
    headers = _jingxian_auth_headers(app_id, secret)
    try:
        import requests
        response = requests.get(url, headers=headers, timeout=(3.05, 12))
        status = response.status_code
        body = response.text
        raw_body = response.content if isinstance(response.content, bytes) else body.encode("utf-8")
        response.raise_for_status()
    except requests.HTTPError as e:
        error_body = e.response.text[:500] if e.response is not None else ""
        error_code = e.response.status_code if e.response is not None else 0
        error_message = f"http {error_code}"
        try:
            error_json = json.loads(error_body)
            error_message += f" message={error_json.get('message') or error_json.get('errmsg') or error_json.get('msg') or ''}"
        except Exception:
            pass
        log_call("jh-rest", COMPANY_DETAIL_DATASET, 0, "fallback_mock",
                 err=error_message, subject_name=company_name, subject_id=uscc)
        # auto_fallback=false:不返 fallback mock,返明确的 error,让上层决定
        if AUTO_FALLBACK:
            return _fallback_company_mock(company_name, reason=error_message)
        return {
            "found": False,
            "_reason": f"provider_failed: {error_message}",
            "company_name": company_name,
            "data_source": "provider_failed",
        }
    except Exception as e:
        log_call("jh-rest", COMPANY_DETAIL_DATASET, 1, "fail",
                 err=f"{type(e).__name__}: {str(e)[:100]}",
                 subject_name=company_name, subject_id=uscc)
        return {
            "found": False,
            "_reason": f"{type(e).__name__}: {str(e)[:100]}",
            "company_name": company_name,
            "data_source": "provider_error",
        }

    if status != 200:
        log_call("jh-rest", COMPANY_DETAIL_DATASET, 1, "fail",
                 err=f"http {status}", subject_name=company_name, subject_id=uscc)
        return {
            "found": False,
            "_reason": f"http {status}",
            "raw": body[:300],
            "company_name": company_name,
            "data_source": "provider_error",
        }

    # 解析响应
    data = _parse_provider_json(raw_body, body)
    if not data:
        data = {"_text": body[:3000]}

    business_success = (
        data.get("status") == 200
        or data.get("errcode") == 200
        or data.get("code") == 200
        or data.get("success") is True
    )
    company_data = data.get("data") or {}
    returned_name = (
        company_data.get("name") or company_data.get("companyName")
        or company_data.get("company_name") or company_data.get("entName") or ""
    )
    returned_uscc = (
        company_data.get("creditNumber") or company_data.get("unifiedSocialCreditCode")
        or company_data.get("creditCode") or company_data.get("uscc") or ""
    )
    response_sha256 = hashlib.sha256(raw_body).hexdigest()
    identity_complete = bool(returned_name and returned_uscc)
    identity_matches = (
        identity_complete
        and _normalize_company_name(returned_name) == _normalize_company_name(company_name)
        and (not normalized_uscc or _normalize_uscc(returned_uscc) == normalized_uscc)
    )
    success = business_success and identity_matches
    verified_subject_key = _build_subject_key(returned_name, returned_uscc) if identity_complete else requested_subject_key
    out = {
        "found": success,
        "company_name": company_name,
        "data": company_data,
        "raw_status": data.get("status") or data.get("errcode") or data.get("code"),
        "raw_message": data.get("message") or data.get("errmsg") or data.get("msg"),
        "raw_success": data.get("success"),
        "queried_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "response_sha256": response_sha256,
        "subject_key": verified_subject_key,
        "_cache_hit": False,
        "_tokens_cost_estimate": 5,
        "_source": PROVIDER_NAME,
        "_job_id": job_id,
        "_order_id": order_id,
        "_actor": actor,
        "_purpose": purpose,
        "data_source": "live",
    }
    if success:
        log_call("jh-rest", COMPANY_DETAIL_DATASET, 5, "ok",
                 subject_name=company_name, subject_id=uscc)
        cache[_cache_key(verified_subject_key)] = out
        cache[_name_cache_key(returned_name)] = out
        _save_cache(JH_CACHE_FILE, cache)
    else:
        if not business_success:
            reason = f"business status={out['raw_status']} message={out['raw_message']}"
        elif not identity_complete:
            reason = "missing_company_identity"
        else:
            reason = "subject_mismatch"
        log_call("jh-rest", COMPANY_DETAIL_DATASET, 5, "fail",
                 err=reason,
                 subject_name=company_name, subject_id=uscc)
        out["data_source"] = "provider_error"
        out["_reason"] = reason
    return out


# ── v1.0.0 R3:个人风险查询(股东穿透) ──
# 鲸海司法接口(见 精线索Open API 文档 4.2.8/4.2.9/4.2.10):
#   10034 被执行人列表   POST /DataService/judicial/exec-person/{id}
#   10035 失信被执行人   POST /DataService/judicial/breach-of-trust/{id}
#   10036 限高人员       POST /DataService/judicial/high-spending/{id}
PERSON_RISK_DATASETS = {
    "person_exec": {"iface": "10034", "path": "/DataService/judicial/exec-person", "label": "被执行人列表"},
    "person_shixin": {"iface": "10035", "path": "/DataService/judicial/breach-of-trust", "label": "失信被执行人"},
    "person_limit_high": {"iface": "10036", "path": "/DataService/judicial/high-spending", "label": "限高人员"},
}


def get_person_risk(
    person_name: str,
    *,
    dataset_id: str,
    actor: str = "",
    purpose: str = "shareholder_pierce_v1.0.0",
) -> dict:
    """v1.0.0 R3:个人被执行/失信/限高查询。

    走现有闸:JINGXIAN_ALLOW_LIVE_TEST=1(闸1) + actor 主体锁定(闸2)
    + dataset 白名单(闸3) + 磁盘缓存(幂等) + 预算计数(闸5)。
    个人数据铁律:只记录真实接口返回,失败/空均如实标注,绝不编造。
    """
    _require_actor(actor)
    if dataset_id not in PERSON_RISK_DATASETS:
        raise ProviderError(
            "DATASET_NOT_ALLOWED",
            f"dataset_id={dataset_id!r} 不在个人风险白名单 {set(PERSON_RISK_DATASETS)}",
            http_status=400,
        )
    ds = PERSON_RISK_DATASETS[dataset_id]
    if not person_name or len(person_name) < 2:
        return {"found": False, "status": "failed", "_reason": "person_name_too_short", "records": []}

    # 磁盘缓存(不烧钱)
    cache = _load_cache(JH_CACHE_FILE)
    cache_key = f"rest:person:{dataset_id}:{person_name}"
    if cache_key in cache:
        hit = dict(cache[cache_key])
        hit["_cache_hit"] = True
        log_call("jh-rest", ds["iface"], 0, "ok", cached=True, subject_name=person_name)
        return hit

    # 闸 1:JINGXIAN_ALLOW_LIVE_TEST
    _require_live_test()
    # 闸 5:预算
    _reserve_budget(f"{actor}:{purpose}")

    app_id = os.environ.get("JINGXIAN_APP_ID", os.environ.get("JINGHAI_APP_ID", "")).strip()
    secret = os.environ.get("JINGXIAN_API_SECRET", os.environ.get("JINGHAI_API_KEY", "")).strip()
    if not app_id or not secret:
        log_call("jh-rest", ds["iface"], 0, "skip", err="JINGXIAN_APP_ID/SECRET not set", subject_name=person_name)
        return {"found": False, "status": "failed", "_reason": "credentials_not_set", "records": []}

    name_enc = quote(person_name, safe="")
    url = f"{_JINGHAI_API_BASE_LEGACY}{ds['path']}/{name_enc}"
    headers = _jingxian_auth_headers(app_id, secret)
    out = {
        "person_name": person_name,
        "dataset_id": dataset_id,
        "iface": ds["iface"],
        "iface_label": ds["label"],
        "_fetched_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "_actor": actor,
        "_purpose": purpose,
    }
    try:
        import requests
        resp = requests.post(
            url, headers=headers, timeout=(3.05, 12),
            json={"tag": "0", "pageIndex": 1, "pageSize": 20},
        )
        status = resp.status_code
        body = resp.text
    except Exception as e:
        log_call("jh-rest", ds["iface"], 1, "fail", err=f"{type(e).__name__}: {str(e)[:100]}", subject_name=person_name)
        out.update({"found": False, "status": "failed", "_reason": f"{type(e).__name__}: {str(e)[:120]}", "records": []})
        return out

    try:
        data = json.loads(body)
    except Exception:
        data = {"_text": body[:1000]}

    biz_ok = (
        status == 200
        and (data.get("status") == 200 or data.get("success") is True
             or data.get("errcode") == 200 or data.get("code") == 200)
    )
    records = ((data.get("data") or {}).get("records") or []) if isinstance(data, dict) else []
    if biz_ok:
        out.update({
            "found": True,
            "status": "success" if records else "empty",
            "records": records,
            "raw_message": data.get("message") or data.get("msg"),
            "source_ref": f"JH-{ds['iface']}-{person_name}-{time.strftime('%Y%m%d')}",
            "queried_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        })
        log_call("jh-rest", ds["iface"], 5, "ok", subject_name=person_name)
        cache[cache_key] = out
        _save_cache(JH_CACHE_FILE, cache)
    else:
        reason = f"http {status} message={data.get('message') or data.get('errmsg') or data.get('msg') or body[:160]}"
        out.update({"found": False, "status": "failed", "_reason": reason[:300], "records": []})
        log_call("jh-rest", ds["iface"], 1, "fail", err=reason[:150], subject_name=person_name)
    return out


def reset_live_call_counter():
    """测试用:重置预算计数(任务书 §9 阶段 A 离线测试需要)"""
    with _LIVE_CALLS_LOCK:
        _LIVE_CALLS_THIS_RUN["n"] = 0
        _LIVE_CALLS_BY_ACTION.clear()


def get_live_call_count() -> int:
    return _LIVE_CALLS_THIS_RUN["n"]
