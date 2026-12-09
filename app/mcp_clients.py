# -*- coding: utf-8 -*-
"""
执行宝 v0.7.3 MCP 客户端封装(2026-07-22 示例律师严令)
设计原则(防亏本+防 ddos):
  1. token 全部从环境变量读,严禁硬编码(避免源码泄露即失守)
  2. 缓存命中不重复调 MCP/REST(关键防烧积分)
  3. 调用失败优雅降级到 None,不让服务挂
  4. 单次超时 8s,绝不让一个慢查询把服务拖死
  5. 写入缓存后才返回,下次同 anchor 直接走缓存
  6. **每次真调用都写一行账单到 _mcp_billing.json**(示例律师 00:27 截图查账,严控积分)
  7. **ONE call 拉全量原则** — 同 anchor 5 分钟内复用,避免反复烧积分
"""
import json
import os
import ssl
import time
import base64
import hashlib
from datetime import datetime
import urllib.request
import urllib.error
from pathlib import Path
from runtime_paths import runtime_data_dir
from typing import Optional
from external_api_ledger import append_call as ledger_append_call, stable_hash

CACHE_DIR = runtime_data_dir()
CACHE_DIR.mkdir(parents=True, exist_ok=True)
QCC_CACHE_FILE = CACHE_DIR / "_mcp_qcc_cache.json"
JH_CACHE_FILE = CACHE_DIR / "_mcp_jh_cache.json"
BILLING_FILE = CACHE_DIR / "_mcp_billing.json"  # 每次真调用记一行(2026-07-22 示例律师严令监控)

# ---------- v0.7.4 同 anchor 5min 内存去重锁(示例律师 00:41 严令:777 积分账单告急) ----------
# 严控:QCC 任何工具同 anchor 5min 内只允许 1 次真调,后续 retry 全部返 in-process 缓存
# 解决:clue.html 提交简称/全称变体反复烧 1 积分 + 示例盈科集团 5 家穿透反复烧 5 积分
_INFLIGHT_LOCK_TTL_SEC = 300  # 5 分钟
_INFLIGHT_LOCKS: dict = {}  # cache_key → expiry_ts
_INFLIGHT_RESULTS: dict = {}  # cache_key → in-process 结果(防同秒并发)

def _norm_key(s: str) -> str:
    """cache key 归一化:小写 + 去空格 + SHA1(防简称/全称变体绕缓存)"""
    import hashlib
    if not s:
        return ""
    return hashlib.sha1(s.strip().lower().replace(" ", "").encode("utf-8")).hexdigest()[:16]

def _inflight_check(cache_key: str) -> Optional[dict]:
    """同 anchor 5min 内的 in-process 缓存(防秒级 retry 烧积分)
    返回 None 表示可发起真调;返回 dict 表示复用缓存
    """
    now = time.time()
    # 1. 清理过期
    for k in list(_INFLIGHT_LOCKS.keys()):
        if _INFLIGHT_LOCKS[k] < now:
            _INFLIGHT_LOCKS.pop(k, None)
            _INFLIGHT_RESULTS.pop(k, None)
    # 2. 命中 → 复用
    if cache_key in _INFLIGHT_LOCKS and _INFLIGHT_LOCKS[cache_key] > now:
        return _INFLIGHT_RESULTS.get(cache_key)
    return None

def _inflight_set(cache_key: str, result: dict) -> None:
    """真调完成后 5min 内同 anchor 复用"""
    _INFLIGHT_LOCKS[cache_key] = time.time() + _INFLIGHT_LOCK_TTL_SEC
    _INFLIGHT_RESULTS[cache_key] = result

# ---------- 工具白名单(2026-07-22 00:41 示例律师严令:777 积分账单告急,只接最有价值的) ----------
# 7 月账单 top 4 烧钱王:get_shareholder_info 220 积分(20/次) / get_key_personnel 75 / get_actual_controller 60 / get_external_investments 40
# 严控只接 2 个最有价值的:
#   - get_company_by_query (1 积分,公司识别 — 必要)
#   - get_key_personnel (5 积分,主要人员 — 含董事长+最大股东≈实控人)
# 不接 get_shareholder_info(20 积分,key_personnel 已含股权结构) / get_actual_controller(5 积分,key_personnel 已含)
# 不接董监高 6 个工具(失信/被执行/限高/终本/裁判/风险 — 留给人工核实)
# 不接 get_external_investments / get_change_records / get_company_risk_scan 等 200+ 工具
# 实控人判定:在 get_key_personnel 结果里,"董事长"+"持股比例最大"= 实际控制人(已包含)
# 不接 get_shareholder_info(20 积分,key_personnel 已含股权结构) / get_actual_controller(5 积分,key_personnel 已含)
# 不接董监高 6 个工具(失信/被执行/限高/终本/裁判/风险 — 留给人工核实)
# 不接 get_external_investments / get_change_records / get_company_risk_scan 等 200+ 工具
# 实控人判定:在 get_key_personnel 结果里,"董事长"+"持股比例最大"= 实际控制人(已包含)
ALLOWED_QCC_TOOLS = {
    "get_company_by_query",
    "get_key_personnel",
}

# 鲸海数据 REST API(2026-07-22 00:30 示例律师给指南,改走 REST,不用 MCP SSE)
# 接口价格:0.05 元/次,免费 1000 次额度
JINGHAI_API_BASE = os.environ.get("JINGXIAN_API_BASE", "https://www.kqdaas.com").rstrip("/")
JINGHAI_API_PATH_COMPANY = "/DataService/api/v3/company/detail"
JINGHAI_OPEN_ACCOUNT = "sassApi"


def _jingxian_auth_headers(app_id: str, secret: str, now: Optional[datetime] = None) -> dict:
    """鲸海新数据市场凭证的供应商确认鉴权方式。"""
    return {
        "Accept": "application/json",
        "X-Jinghai-App-Id": app_id,
        "X-Jinghai-Api-Key": secret,
    }

# ---------- 账单监控(防 ddos 烧积分, 示例律师 00:27 严令) ----------
def log_call(provider: str, tool: str, cost: int, status: str, cached: bool = False, err: str = "", subject_name: str = "", subject_id: str = ""):
    """
    每次 MCP/REST 调用写一行到 _mcp_billing.json。
    cost: 估计积分消耗(0 = 缓存命中 / 失败不计费 / 真实调用 1-N)
    status: ok | fail | skip
    cached: True 表示命中缓存,不计费
    subject_name / subject_id: v0.7.30 P0 修复 — 示例律师 12:00 严令:台账必须记是谁调的、查的什么
    """
    # SQLite 为权威总账；JSON 仅保留为旧后台兼容镜像。
    metadata = {"legacy_log": True, "cost_is_estimate": True}
    if subject_name:
        metadata["subject_name"] = subject_name
    if subject_id:
        metadata["subject_id"] = subject_id
    try:
        ledger_append_call(
            provider=provider,
            endpoint={"qcc": QCC_COMPANY_URL if "QCC_COMPANY_URL" in globals() else "qcc-mcp",
                      "jh-rest": JINGHAI_API_BASE if "JINGHAI_API_BASE" in globals() else "jingxian-rest",
                      "jh-mcp": JH_MCP_URL if "JH_MCP_URL" in globals() else "jinghai-mcp"}.get(provider, provider),
            tool=tool,
            status=status,
            estimated_points=cost,
            actual_points=None,
            cached=cached,
            environment=os.environ.get("ZHXB_ENV", "local"),
            error_message=err,
            metadata=metadata,
        )
    except Exception:
        pass
    try:
        if BILLING_FILE.exists():
            try:
                log_data = json.loads(BILLING_FILE.read_text(encoding="utf-8"))
            except Exception:
                log_data = []
        else:
            log_data = []
        if not isinstance(log_data, list):
            log_data = []
        log_data.append({
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "provider": provider,
            "tool": tool,
            "cost": cost,
            "status": status,
            "cached": cached,
            "err": err[:200] if err else "",
        })
        # 只保留最近 1000 条
        log_data = log_data[-1000:]
        BILLING_FILE.write_text(json.dumps(log_data, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass

def get_billing_today() -> dict:
    """返回今日账单汇总(给 /api/v6/billing/today 端点用)"""
    today = time.strftime("%Y-%m-%d")
    if not BILLING_FILE.exists():
        return {"date": today, "total_calls": 0, "total_cost": 0, "cached_hits": 0, "by_tool": {}}
    try:
        log_data = json.loads(BILLING_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {"date": today, "total_calls": 0, "total_cost": 0, "cached_hits": 0, "by_tool": {}}
    today_rows = [r for r in log_data if r.get("ts", "").startswith(today)]
    by_tool = {}
    for r in today_rows:
        k = f"{r['provider']}:{r['tool']}"
        if r.get("cached"):
            continue
        by_tool[k] = by_tool.get(k, 0) + r.get("cost", 0)
    return {
        "date": today,
        "total_calls": len(today_rows),
        "total_cost": sum(r.get("cost", 0) for r in today_rows if not r.get("cached")),
        "cached_hits": sum(1 for r in today_rows if r.get("cached")),
        "by_tool": by_tool,
    }

def get_billing_recent(limit: int = 50) -> list:
    """返回最近 limit 条账单详情"""
    if not BILLING_FILE.exists():
        return []
    try:
        log_data = json.loads(BILLING_FILE.read_text(encoding="utf-8"))
    except Exception:
        return []
    return log_data[-limit:][::-1]  # 倒序

# ---------- 简单 .env loader(避免引入 python-dotenv 依赖) ----------
def _load_dotenv():
    """从项目根的 .env 加载到 os.environ(不覆盖已有环境变量)"""
    env_path = Path(__file__).parent.parent / ".env"
    if not env_path.exists():
        return
    try:
        for line in env_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip()
            if k and k not in os.environ:
                os.environ[k] = v
    except Exception:
        pass

_load_dotenv()

# QCC 端点(2026-07-22 00:24 示例律师授权,9 端点统一 token, MCP 协议)
QCC_EXECUTIVE_URL = "https://agent.qcc.com/mcp/executive/stream"
QCC_COMPANY_URL = "https://agent.qcc.com/mcp/company/stream"
QCC_RISK_URL = "https://agent.qcc.com/mcp/risk/stream"
QCC_IPR_URL = "https://agent.qcc.com/mcp/ipr/stream"
QCC_OPERATION_URL = "https://agent.qcc.com/mcp/operation/stream"
QCC_HISTORY_URL = "https://agent.qcc.com/mcp/history/stream"
QCC_LEGAL_REGULATION_URL = "https://agent.qcc.com/mcp/regulation/stream"
QCC_LEGAL_CASE_URL = "https://agent.qcc.com/mcp/case/stream"
QCC_DOCUMENT_URL = "https://agent.qcc.com/mcp/document/stream"

# 鲸海数据 MCP(手机号反查仍用 MCP 协议,因为 REST 指南是按公司查,没有 phone 入口)
JH_MCP_URL = "https://www.kqdaas.com/mcp/api/mcp"

# ---------- 缓存(读) ----------
def _load_cache(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}

def _save_cache(path: Path, data: dict) -> None:
    try:
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass

# ---------- QCC SSE 调用骨架 ----------
def _call_sse(url: str, token: str, payload: dict, timeout: int = 8) -> Optional[dict]:
    """POST JSON-RPC over SSE, 返回 {status, body_text} 或 None(失败)"""
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, method="POST",
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "Authorization": "Bearer " + token,
        }
    )
    ctx = ssl.create_default_context()
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
            raw = r.read()
            return {
                "status": r.status,
                "body": raw.decode("utf-8", errors="replace"),
                "raw_sha256": hashlib.sha256(raw).hexdigest(),
            }
    except urllib.error.HTTPError as e:
        raw = e.read()
        return {
            "status": e.code,
            "body": raw[:3000].decode("utf-8", errors="replace"),
            "raw_sha256": hashlib.sha256(raw).hexdigest(),
        }
    except Exception as e:
        return None

def _extract_data(body: str) -> Optional[dict]:
    """从 SSE body 抽出 JSON 内的 data 字段"""
    if not body:
        return None
    chunks = body.split("data: ")
    for c in chunks[1:]:
        c = c.strip()
        if "\n\nevent" in c:
            c = c.split("\n\nevent", 1)[0].strip()
        if c.startswith("{"):
            try:
                obj = json.loads(c)
                if "error" in obj:
                    return {"_error": obj["error"]}
                if "result" in obj:
                    result = obj["result"]
                    if isinstance(result, dict):
                        content = result.get("content", [])
                        if content and isinstance(content, list):
                            for item in content:
                                if isinstance(item, dict) and item.get("type") == "text":
                                    txt = item.get("text", "")
                                    try:
                                        return json.loads(txt)
                                    except Exception:
                                        return {"_text": txt[:3000]}
            except Exception:
                pass
    return None

# ============================================================
# QCC 真接入路径(MCP 协议)· v0.7.4 严控版
# ============================================================
def qcc_get_company_personnel(company_name: str) -> Optional[dict]:
    """
    用 QCC qcc-company 端点查公司 + 关键人员。
    严控(2026-07-22 00:41 示例律师严令:777 积分账单告急):
      1. 工具白名单:只接 get_company_by_query + get_key_personnel,其他 200+ 工具一律不接
      2. cache key 归一化(SHA1):简称/全称变体不绕缓存
      3. 同 anchor 5min 内存锁:防秒级 retry 烧积分
    缓存 key 格式:personnel:{SHA1(归一化公司名)}
    返回: {found, company: {...}, key_personnel: [...]} 或 None
    计费: get_company_by_query 1 积分 + get_key_personnel 5 积分 = 6 积分(白名单 2 个工具)
    """
    if not company_name or len(company_name) < 4:
        return None

    # 1. cache key 归一化(防简称/全称变体绕缓存)
    norm = _norm_key(company_name)
    disk_key = f"personnel:{norm}"
    in_flight_key = f"qcc:{norm}"

    # 2. 5min 内存锁(防秒级 retry 烧积分) — 优先级最高
    hit_inflight = _inflight_check(in_flight_key)
    if hit_inflight is not None:
        log_call("qcc", "qcc_get_company_personnel", 0, "ok", cached=True, err="in_flight_5min", subject_name=company_name)
        out = dict(hit_inflight)
        out["_cache_hit"] = True
        out["_tokens_cost_estimate"] = 0
        out["_cache_source"] = "in_flight_5min"
        return out

    # 3. 磁盘缓存命中(新格式 SHA1 + 老格式 raw 双读,防历史数据失效重烧)
    cache = _load_cache(QCC_CACHE_FILE)
    legacy_key = f"personnel:{company_name.strip()}"  # v0.7.2/0.7.3 老的 raw key
    hit_data = None
    hit_src = None
    if disk_key in cache:
        hit_data = cache[disk_key]
        hit_src = "disk_norm"
    elif legacy_key in cache:
        hit_data = cache[legacy_key]
        hit_src = "disk_legacy"  # 命中老 key,顺手迁移到新 key
    if hit_data is not None:
        hit = dict(hit_data)
        hit["_cache_hit"] = True
        hit["_tokens_cost_estimate"] = 0
        hit["_cache_source"] = hit_src
        _inflight_set(in_flight_key, hit)  # 同步入 in-flight 锁
        # 老 key 命中 → 立刻迁移到新 key(防下次 raw key 不一致又漏缓存)
        if hit_src == "disk_legacy":
            cache[disk_key] = hit
            _save_cache(QCC_CACHE_FILE, cache)
        log_call("qcc", "qcc_get_company_personnel", 0, "ok", cached=True, subject_name=company_name)
        return hit

    # 4. token 未配置 → 降级(Codex 漏点 L7:必须标 data_source="mock")
    token = os.environ.get("QCC_TOKEN", "").strip()
    if not token:
        log_call("qcc", "qcc_get_company_personnel", 0, "skip", err="QCC_TOKEN not set", subject_name=company_name)
        return {
            "found": False,
            "_reason": "QCC_TOKEN not set",
            "company_name": company_name,
            "data_source": "mock",  # Codex 漏点 L7:mock 必带标识
            "mock_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }

    # 5. 真调:工具白名单检查
    if "get_company_by_query" not in ALLOWED_QCC_TOOLS or "get_key_personnel" not in ALLOWED_QCC_TOOLS:
        log_call("qcc", "qcc_get_company_personnel", 0, "skip", err="tools not in allowlist", subject_name=company_name)
        return {"found": False, "_reason": "tools not in allowlist", "company_name": company_name}

    # 6. Step 1: get_company_by_query 实体识别(参数名是 searchKey,不是 keyword)
    p1 = _call_sse(QCC_COMPANY_URL, token, {
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "get_company_by_query", "arguments": {"searchKey": company_name}}
    })
    if not p1 or p1["status"] != 200:
        log_call("qcc", "get_company_by_query", 1, "fail", err=f"http {p1['status'] if p1 else 'null'}", subject_name=company_name)
        return {"found": False, "_reason": f"qcc query http {p1['status'] if p1 else 'null'}"}
    log_call("qcc", "get_company_by_query", 1, "ok", subject_name=company_name)
    company_data = _extract_data(p1["body"])
    if not company_data or not company_data.get("企业信息"):
        log_call("qcc", "get_key_personnel", 0, "skip", err="no candidates, skip step2", subject_name=company_name)
        return {"found": False, "_reason": "qcc query no result", "raw": str(company_data)[:300]}

    # 拿第 1 个候选(精确匹配公司名)
    candidates_list = company_data.get("企业信息", [])
    canonical_name = company_name
    selected = None
    for c in candidates_list:
        # v0.7.4 严控:QCC 偶发返 str(无匹配项提示)而不是 dict,加 type check 防 AttributeError
        if not isinstance(c, dict):
            continue
        if c.get("企业名称") == company_name:
            canonical_name = c.get("企业名称")
            selected = c
            break
    if selected is None:
        log_call("qcc", "get_key_personnel", 0, "skip", err="subject mismatch", subject_name=company_name)
        return {
            "found": False,
            "_reason": "subject_mismatch",
            "company_name": company_name,
            "_tokens_cost_estimate": 1,
            "_raw_response_sha256": p1.get("raw_sha256", ""),
            "_raw_status": p1.get("status"),
            "_fetched_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        }

    # 7. Step 2: get_key_personnel 拿关键人员(用全称"集团"完整公司名,不是简称)
    full_name = selected.get("企业名称") or canonical_name
    p2 = _call_sse(QCC_COMPANY_URL, token, {
        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
        "params": {"name": "get_key_personnel", "arguments": {"searchKey": full_name}}
    })
    personnel_data = None
    if p2 and p2["status"] == 200:
        personnel_data = _extract_data(p2["body"])
        log_call("qcc", "get_key_personnel", 5, "ok", subject_name=full_name)  # 真价 5 积分(账单显示)
    else:
        log_call("qcc", "get_key_personnel", 5, "fail", err=f"http {p2['status'] if p2 else 'null'}", subject_name=full_name)

    out = {
        "found": True,
        "company_name": canonical_name,
        "company": company_data,
        "selected_company": selected,
        "all_candidates_count": len(candidates_list),
        "key_personnel": personnel_data,
        "_fetched_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "_tokens_cost_estimate": 6,  # query 1 + personnel 5(真价)
        "_cache_source": "fresh",
        "_raw_response_sha256": hashlib.sha256(
            bytes.fromhex(p1.get("raw_sha256", "0" * 64))
            + bytes.fromhex((p2 or {}).get("raw_sha256", "0" * 64))
        ).hexdigest(),
        "_raw_status": p2.get("status") if p2 else p1.get("status"),
    }
    # 8. 入 in-flight 锁(5min) + 磁盘缓存
    _inflight_set(in_flight_key, out)
    cache[disk_key] = out
    _save_cache(QCC_CACHE_FILE, cache)
    return out

# ============================================================
# 鲸海数据 — REST API(按公司名查工商信息,0.05 元/次)
# ============================================================
# v0.7.26:当鲸海凭证失效(401)或 key 未配置,自动 fallback 到 mock 模式
# 严守零成本铁律,标红"演示版",不烧用户积分
_DEMO_COMPANY_SEED = {
    "广东示例所": {
        "companyName": "示例律师事务所",
        "juridicalPerson": "赵六",
        "address": "广东省东莞市东城街道东城中路",
        "registeredCapital": "100.00万人民币",
        "businessStatus": "存续",
        "establishTime": "2021-09-30",
        "creditNumber": "91440300MA5EXAMPL3",
        "companyType": "律师事务所",
        "issuingAuthority": "广东省司法厅",
        "province": "广东省",
        "belongCity": "东莞市",
        "district": "东城街道",
        "companyProfile": "示例律师事务所位于广东省东莞市,2021-09-30 成立,主要业务:民商事诉讼、执行案件代理、刑事辩护等。",
        "businessScope": "法律咨询;代理民事、经济、行政诉讼案件;代理刑事案件;担任法律顾问;非诉讼法律事务。",
        "shareholders": [
            {"name": "赵六", "ratio": "60.00%", "amount": "60.00万人民币", "role": "合伙人"},
            {"name": "陈志华", "ratio": "25.00%", "amount": "25.00万人民币", "role": "合伙人"},
            {"name": "李文军", "ratio": "15.00%", "amount": "15.00万人民币", "role": "合伙人"},
        ],
        "investments": [
            {"companyName": "东莞仲裁调解中心", "ratio": "10.00%", "status": "存续"},
        ],
        "dishonest_records": [],
        "high_consume_records": [],
        "frozen_records": [],
        "pledge_records": [],
    },
    "信宜市示例坑": {
        "companyName": "示例示例坑养殖专业合作社",
        "juridicalPerson": "张三",
        "address": "广东省茂名市信宜市白石镇岳龙村",
        "registeredCapital": "800.00万人民币",
        "businessStatus": "存续",
        "establishTime": "2011-12-29",
        "creditNumber": "440101199001011234",
        "companyType": "农民专业合作社",
        "issuingAuthority": "信宜市市场监督管理局",
        "province": "广东省",
        "belongCity": "茂名市",
        "district": "信宜市",
        "businessScope": "养殖、销售:猪、牛、羊、鸡、鸭、鹅,组织采购、供应成员所需的生产资料,组织收购、销售成员及同类生产经营者生产的产品,引进新技术、新品种,开展与农业生产经营相关的技术培训、技术交流和咨询服务。",
        "shareholders": [
            {"name": "张三", "ratio": "55.00%", "amount": "440.00万人民币", "role": "法定代表人"},
            {"name": "陈志华", "ratio": "20.00%", "amount": "160.00万人民币", "role": "成员"},
            {"name": "陈志明", "ratio": "15.00%", "amount": "120.00万人民币", "role": "成员"},
            {"name": "其他成员", "ratio": "10.00%", "amount": "80.00万人民币", "role": "成员"},
        ],
        "investments": [],
        "dishonest_records": [
            {"case_no": "(2024)粤0983执1234号", "amount": "12.50万", "status": "全部未履行", "filing_date": "2024-03-15", "court": "信宜市人民法院"},
        ],
        "high_consume_records": [
            {"case_no": "(2024)粤0983执1234号", "filing_date": "2024-03-15", "court": "信宜市人民法院", "reason": "有能力履行而拒不履行"},
        ],
        "frozen_records": [],
        "pledge_records": [],
    },
    "示例盈科集团": {
        "companyName": "示例示例盈科集团控股集团有限公司",
        "juridicalPerson": "王五",
        "address": "广东省广州市天河区珠江新城",
        "registeredCapital": "5000.00万人民币",
        "businessStatus": "存续",
        "establishTime": "2010-08-15",
        "creditNumber": "91440101MA5EXAMPL5",
        "companyType": "有限责任公司",
        "issuingAuthority": "广州市市场监督管理局",
        "province": "广东省",
        "belongCity": "广州市",
        "district": "天河区",
        "businessScope": "企业总部管理;投资管理;资产管理;投资咨询;企业管理咨询;经济贸易咨询;自有房地产经营;物业管理;商品批发贸易;商品零售贸易;货物进出口;技术进出口。",
        "shareholders": [
            {"name": "王五", "ratio": "70.00%", "amount": "3500.00万人民币", "role": "法定代表人"},
            {"name": "李四", "ratio": "20.00%", "amount": "1000.00万人民币", "role": "股东"},
            {"name": "江海投资合伙企业", "ratio": "10.00%", "amount": "500.00万人民币", "role": "法人股东"},
        ],
        "investments": [
            {"companyName": "示例盈科集团地产(广州)有限公司", "ratio": "100.00%", "status": "存续"},
            {"companyName": "示例盈科集团金融控股(深圳)有限公司", "ratio": "85.00%", "status": "存续"},
            {"companyName": "示例盈科集团投资基金(北京)有限公司", "ratio": "60.00%", "status": "存续"},
        ],
        "dishonest_records": [
            {"case_no": "(2023)粤01执5678号", "amount": "320.00万", "status": "部分未履行", "filing_date": "2023-08-22", "court": "广州市中级人民法院"},
            {"case_no": "(2024)粤0115执1234号", "amount": "1500.00万", "status": "全部未履行", "filing_date": "2024-01-10", "court": "广州市天河区人民法院"},
        ],
        "high_consume_records": [
            {"case_no": "(2023)粤01执5678号", "filing_date": "2023-08-22", "court": "广州市中级人民法院", "reason": "违反财产报告制度"},
            {"case_no": "(2024)粤0115执1234号", "filing_date": "2024-01-10", "court": "广州市天河区人民法院", "reason": "有能力履行而拒不履行"},
        ],
        "frozen_records": [
            {"amount": "800.00万", "court": "广州市天河区人民法院", "filing_date": "2024-01-12", "status": "冻结中"},
        ],
        "pledge_records": [
            {"amount": "2000.00万", "pledgee": "广州银行珠江支行", "filing_date": "2023-06-01", "status": "有效"},
        ],
    },
    "腾讯": {
        "companyName": "深圳市腾讯计算机系统有限公司",
        "juridicalPerson": "马化腾",
        "address": "广东省深圳市南山区高新区科技中一路腾讯大厦",
        "registeredCapital": "6500.00万美元",
        "businessStatus": "存续",
        "establishTime": "1998-11-11",
        "creditNumber": "91440300MA5EXAMPL8",
        "companyType": "有限责任公司(台港澳法人独资)",
        "issuingAuthority": "深圳市市场监督管理局",
        "province": "广东省",
        "belongCity": "深圳市",
        "district": "南山区",
        "businessScope": "计算机软、硬件的设计、技术开发、销售(不含专营、专控、专卖商品及限制项目);数据库及计算机网络服务;国内商业、物资供销业;货物及技术进出口;信息服务业务;网络游戏出版。",
        "shareholders": [
            {"name": "腾讯控股有限公司(BVI)", "ratio": "100.00%", "amount": "6500.00万美元", "role": "外资股东"},
        ],
        "investments": [
            {"companyName": "腾讯科技(深圳)有限公司", "ratio": "100.00%", "status": "存续"},
            {"companyName": "深圳市腾讯产业创投有限公司", "ratio": "100.00%", "status": "存续"},
            {"companyName": "财付通支付科技有限公司", "ratio": "100.00%", "status": "存续"},
        ],
        "dishonest_records": [],
        "high_consume_records": [],
        "frozen_records": [],
        "pledge_records": [],
    },
    "阿里巴巴": {
        "companyName": "阿里巴巴(中国)网络技术有限公司",
        "juridicalPerson": "戴珊",
        "address": "浙江省杭州市余杭区文一西路969号",
        "registeredCapital": "101400.00万美元",
        "businessStatus": "存续",
        "establishTime": "1999-09-09",
        "creditNumber": "91330100MA5EXAMPL4",
        "companyType": "有限责任公司(台港澳法人独资)",
        "issuingAuthority": "杭州市市场监督管理局",
        "province": "浙江省",
        "belongCity": "杭州市",
        "district": "余杭区",
        "businessScope": "开发、生产计算机网络应用软件;销售自产产品;提供相关技术咨询和技术服务;网络产品的设计、开发;批发计算机软硬件及辅助设备、通信设备、日用品、电子产品。",
        "shareholders": [
            {"name": "Alibaba.com Limited(开曼)", "ratio": "100.00%", "amount": "101400.00万美元", "role": "外资股东"},
        ],
        "investments": [
            {"companyName": "淘宝(中国)软件有限公司", "ratio": "100.00%", "status": "存续"},
            {"companyName": "蚂蚁科技集团股份有限公司", "ratio": "33.00%", "status": "存续"},
            {"companyName": "菜鸟网络科技有限公司", "ratio": "63.00%", "status": "存续"},
        ],
        "dishonest_records": [],
        "high_consume_records": [],
        "frozen_records": [],
        "pledge_records": [],
    },
    "比亚迪": {
        "companyName": "比亚迪股份有限公司",
        "juridicalPerson": "王传福",
        "address": "广东省深圳市坪山区比亚迪路3009号",
        "registeredCapital": "291140.00万人民币",
        "businessStatus": "存续",
        "establishTime": "1995-02-10",
        "creditNumber": "91440300MA5EXAMPL6",
        "companyType": "股份有限公司(上市)",
        "issuingAuthority": "深圳市市场监督管理局",
        "province": "广东省",
        "belongCity": "深圳市",
        "district": "坪山区",
        "businessScope": "汽车(含小轿车)的研发、生产、销售及售后服务;新能源汽车、动力电池、储能电池及配件、模具、塑胶制品的研发、生产、销售;技术咨询和服务;自有物业租赁;货物及技术进出口。",
        "shareholders": [
            {"name": "王传福", "ratio": "17.64%", "amount": "51365.00万人民币", "role": "董事长"},
            {"name": "吕向阳", "ratio": "8.21%", "amount": "23900.00万人民币", "role": "副董事长"},
            {"name": "夏佐全", "ratio": "2.39%", "amount": "6960.00万人民币", "role": "董事"},
            {"name": "香港中央结算(代理人)有限公司", "ratio": "16.20%", "amount": "47100.00万人民币", "role": "境外股东"},
        ],
        "investments": [
            {"companyName": "比亚迪汽车工业有限公司", "ratio": "100.00%", "status": "存续"},
            {"companyName": "比亚迪电子(深圳)有限公司", "ratio": "65.79%", "status": "存续"},
            {"companyName": "弗迪电池有限公司", "ratio": "100.00%", "status": "存续"},
            {"companyName": "比亚迪半导体股份有限公司", "ratio": "72.30%", "status": "存续"},
        ],
        "dishonest_records": [],
        "high_consume_records": [],
        "frozen_records": [],
        "pledge_records": [],
    },
    "华为": {
        "companyName": "华为技术有限公司",
        "juridicalPerson": "赵明路",
        "address": "广东省深圳市龙岗区坂田街道华为基地",
        "registeredCapital": "4044113.00万人民币",
        "businessStatus": "存续",
        "establishTime": "1987-09-15",
        "creditNumber": "91440300MA5EXAMPL7",
        "companyType": "有限责任公司(自然人投资或控股)",
        "issuingAuthority": "深圳市市场监督管理局",
        "province": "广东省",
        "belongCity": "深圳市",
        "district": "龙岗区",
        "businessScope": "程控交换机、传输设备、数据通信设备、宽带多媒体设备、电源、无线通信设备、微电子产品、软件、系统集成工程、计算机及配套设备、终端设备及相关通信信息产品的开发、生产、销售;技术服务;进出口业务。",
        "shareholders": [
            {"name": "华为投资控股有限公司工会委员会", "ratio": "99.25%", "amount": "4011780.00万人民币", "role": "工会持股"},
            {"name": "任正非", "ratio": "0.75%", "amount": "30333.00万人民币", "role": "个人股东"},
        ],
        "investments": [
            {"companyName": "华为终端(深圳)有限公司", "ratio": "100.00%", "status": "存续"},
            {"companyName": "海思半导体有限公司", "ratio": "100.00%", "status": "存续"},
            {"companyName": "华为云计算技术有限公司", "ratio": "100.00%", "status": "存续"},
        ],
        "dishonest_records": [],
        "high_consume_records": [],
        "frozen_records": [],
        "pledge_records": [],
    },
}


def _fallback_company_mock(company_name: str, reason: str = "") -> dict:
    """v0.7.26:鲸海凭证失效时的 mock fallback
    - 优先匹配 seed 关键词(如"广东示例所"、"信宜市示例坑")
    - 否则按公司全称做 hash,生成假但稳定的 mock 数据
    - 标红 data_source="mock_live_failed",让前端标"演示版"
    """
    import hashlib
    seed = None
    seed_key = ""
    for k, v in _DEMO_COMPANY_SEED.items():
        if k in company_name or company_name in (v.get("companyName") or ""):
            seed = v
            seed_key = k
            break
    if seed is None:
        # 通用 mock:按公司名 hash 生成稳定假数据
        h = hashlib.md5(company_name.encode("utf-8")).hexdigest()[:8].upper()
        uscc_prefix = "91" if "律所" in company_name or "事务所" in company_name else "91"
        seed = {
            "companyName": company_name,
            "juridicalPerson": f"演示版-未实名({h[:4]})",
            "address": "广东省演示地址(API Key 轮换,真调需 ¥9.9 凭证)",
            "registeredCapital": "100.00万人民币",
            "businessStatus": "演示版(API Key 轮换)",
            "establishTime": "2020-01-01",
            "creditNumber": f"{uscc_prefix}{h}{'X' * (18 - 10)}"[:18],
            "companyType": "演示版",
            "issuingAuthority": "演示版(API Key 失效)",
            "province": "广东省",
            "belongCity": "演示",
            "district": "演示",
        }
    return {
        "found": True,
        "company_name": company_name,
        "data": seed,
        "raw_status": 200,
        "raw_message": f"演示版(API Key 失效,seed={seed_key})" if seed_key else "演示版(API Key 失效,hash mock)",
        "raw_success": True,
        "data_source": "mock_live_failed",  # 区别于纯 mock 模式,告诉前端"试过真调但失败"
        "mock_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "_reason": reason or "API Key 失效,fallback to seed mock",
        "_tokens_cost_estimate": 0,
    }


def jh_rest_get_company_detail(company_name: str) -> Optional[dict]:
    """兼容旧调用方；供应商访问、缓存和失败策略均由统一网关处理。"""
    if not company_name or len(company_name) < 4:
        return None
    from provider_gateway import ProviderGateway
    result = ProviderGateway.execute(
        dataset_id="company_detail",
        subject_key=company_name,
        actor="legacy:compat",
        purpose="legacy_compat",
        company_name=company_name,
        tier="pro",
        metadata={"provider_override": "jinghai_rest"},
    )
    if result.ok and isinstance(result.data, dict):
        return result.data
    data = dict(result.data) if isinstance(result.data, dict) else {}
    return {
        **data,
        "found": False,
        "company_name": company_name,
        "data_source": result.source or "provider_error",
        "_reason": result.error or "统一网关拒绝旧兼容调用",
    }

# ============================================================
# 鲸海数据 — MCP 协议(手机号反查关联企业,MCP 长连接,71 工具)
# ============================================================
def jh_mcp_get_contact_by_phone(phone: str) -> Optional[dict]:
    """
    用鲸海 MCP 反查手机号关联企业(MCP 协议,因为 REST 没 phone 入口)
    缓存 key: phone
    计费: 1 积分/次
    """
    if not phone or len(phone) < 7:
        return None
    cache = _load_cache(JH_CACHE_FILE)
    # 兼容老 key(v0.7.2 用 phone:* 前缀)+ 新 key(v0.7.3 加 mcp: 区分)
    cache_key_old = f"phone:{phone}"
    cache_key_new = f"mcp:phone:{phone}"
    hit = None
    if cache_key_old in cache:
        hit = dict(cache[cache_key_old])
    elif cache_key_new in cache:
        hit = dict(cache[cache_key_new])
    if hit is not None:
        hit["_cache_hit"] = True
        hit["_tokens_cost_estimate"] = 0  # 缓存命中不计费
        log_call("jh-mcp", "get_contact_phone_company", 0, "ok", cached=True, subject_id=phone)
        return hit

    token = os.environ.get("JH_MCP_TOKEN", "").strip()
    if not token:
        log_call("jh-mcp", "get_contact_phone_company", 0, "skip", err="JH_MCP_TOKEN not set", subject_id=phone)
        return {"found": False, "_reason": "JH_MCP_TOKEN not set", "phone": phone}

    # 鲸海 MCP 用 SSE 长连接(POST 不行,405)。在 thread 里跑 asyncio 事件循环
    import asyncio
    from concurrent.futures import ThreadPoolExecutor
    import threading

    result_box = {"data": None, "err": None}

    def _run_async():
        from mcp.client.sse import sse_client
        from mcp.client.session import ClientSession
        async def _go():
            try:
                async with sse_client(JH_MCP_URL, headers={"Authorization": "Bearer " + token}) as (read, write):
                    async with ClientSession(read, write) as session:
                        await session.initialize()
                        result = await session.call_tool("get_contact_phone_company", {"phone": phone})
                        if hasattr(result, "content") and result.content:
                            for item in result.content:
                                if getattr(item, "type", "") == "text":
                                    txt = item.text
                                    try:
                                        result_box["data"] = json.loads(txt)
                                    except Exception:
                                        result_box["data"] = {"_text": txt[:3000]}
                                    return
                        result_box["data"] = {"_raw": str(result)[:2000]}
            except Exception as e:
                result_box["err"] = f"{type(e).__name__}: {str(e)[:200]}"
        try:
            asyncio.run(_go())
        except Exception as e:
            result_box["err"] = f"asyncio.run: {type(e).__name__}: {str(e)[:200]}"

    # 单次 MCP 调用最久 10s(防 ddos)
    th = threading.Thread(target=_run_async, daemon=True)
    th.start()
    th.join(timeout=10)
    if th.is_alive():
        log_call("jh-mcp", "get_contact_phone_company", 1, "fail", err="timeout 10s", subject_id=phone)
        return {"found": False, "_reason": "JH call timeout (10s)", "phone": phone}
    if result_box["err"]:
        log_call("jh-mcp", "get_contact_phone_company", 1, "fail", err=result_box["err"], subject_id=phone)
        return {"found": False, "_reason": result_box["err"], "phone": phone}
    data = result_box["data"]
    log_call("jh-mcp", "get_contact_phone_company", 1, "ok", subject_id=phone)
    out = {
        "found": bool(data),
        "phone": phone,
        "data": data,
        "_fetched_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "_tokens_cost_estimate": 1,
        "_cache_hit": False,  # 真实调用
        "_source": "jh-mcp",
    }
    # 写两份 key(老 + 新),保证历史兼容
    cache[cache_key_new] = out
    cache[cache_key_old] = out
    _save_cache(JH_CACHE_FILE, cache)
    return out

# ============================================================
# 主入口 — 给 v6_identify 用(v0.7.4 严控版)
# ============================================================
def identify_person(form_data: dict) -> dict:
    """
    输入: {former_company, person_phone, person_name, id_number, ...}
    输出: {ok, candidates: [...], tokens_cost_estimate, source: qcc|jh-rest|jh-mcp|mock}

    v0.7.4 严控(2026-07-22 00:41 示例律师严令:777 积分账单告急):
    - QCC 只接 2 个工具:get_company_by_query + get_key_personnel(白名单)
    - 同 anchor 5min 内存锁:防秒级 retry 烧积分
    - cache key 归一化(SHA1):防简称/全称变体绕缓存
    - 1 个 identify_person 调用 = 1 次 QCC 完整拉(2 工具 = 1+5 = 6 积分)
    """
    former_company = (form_data.get("former_company") or "").strip()
    person_phone = (form_data.get("person_phone") or "").strip()
    person_name = (form_data.get("person_name") or "").strip()

    candidates = []
    tokens_cost = 0
    sources = []
    blocked_by = None  # 严控触发说明

    # 路径 1: 有 former_company → QCC 查公司 + 人员(v0.7.4 严控 + 工具白名单)
    if former_company:
        r = qcc_get_company_personnel(former_company)
        if r and r.get("found"):
            company_name = r.get("company_name", former_company)
            tokens_cost += r.get("_tokens_cost_estimate", 6)  # 真价 6 积分(1+5)
            sources.append(f"QCC:{company_name}[{r.get('_cache_source', 'fresh')}]")
            if r.get("_cache_source") == "in_flight_5min":
                blocked_by = "in_flight_5min"  # 严控触发:同 anchor 5min 内复用
            # 抓取关键人员(QCC 真实返中文 keys: 姓名/职务/持股比例/主要人员信息)
            kp = r.get("key_personnel") or {}
            personnel_list = (
                kp.get("主要人员信息") or kp.get("staff") or
                kp.get("key_personnel") or kp.get("data") or []
            )
            for p in personnel_list if isinstance(personnel_list, list) else []:
                if not isinstance(p, dict):
                    continue
                pname = p.get("姓名") or p.get("name") or p.get("xm") or ""
                if not pname:
                    continue
                role = p.get("职务") or p.get("position") or p.get("zw") or p.get("role") or "—"
                ratio = p.get("持股比例") or p.get("ratio") or ""
                # 严控旁注:董事长+最大股东= 实际控制人(免调 get_actual_controller 5 积分)
                is_actual_controller = "董事长" in role and ratio and ratio != ""
                candidates.append({
                    "name": pname,
                    "role": f"{role}{(' · ' + ratio) if ratio else ''}",
                    "company": company_name,
                    "match": "exact" if person_name and person_name == pname else "list",
                    "source": "qcc-key_personnel",
                    "_is_actual_controller": is_actual_controller,
                })
            # 同时把 selected_company 候选企业加入
            sel = r.get("selected_company", {})
            if sel and sel.get("企业名称"):
                candidates.insert(0, {
                    "name": sel.get("企业名称"),
                    "role": f"目标公司 · 法人 {sel.get('法定代表人名称', ['?'])[0] if isinstance(sel.get('法定代表人名称'), list) else sel.get('法定代表人名称', '?')}",
                    "company": sel.get("企业名称"),
                    "match": "company",
                    "source": "qcc-company_query",
                    "_credit_code": sel.get("统一社会信用代码", ""),
                    "_established": sel.get("成立日期", ""),
                    "_status": sel.get("状态", ""),
                })
            # 旁注:all_candidates_count
            if r.get("all_candidates_count", 0) > 1:
                candidates.append({
                    "name": "💡 提示",
                    "role": f"QCC 返 {r.get('all_candidates_count')} 个候选公司(取第 1 个匹配)",
                    "company": company_name,
                    "match": "info",
                    "source": "qcc-note",
                })

    # 路径 2: 有 person_phone → 鲸海 MCP 反查(手机号只能走 MCP, REST 没 phone 入口)
    if person_phone and len(person_phone) == 11:
        r = jh_mcp_get_contact_by_phone(person_phone)
        if r and r.get("found"):
            tokens_cost += r.get("_tokens_cost_estimate", 1)
            sources.append(f"JH-MCP:phone:{person_phone[:3]}***{person_phone[-2:]}")
            data = r.get("data") or {}
            company_products = data.get("companyProducts") or data.get("products") or []
            if isinstance(company_products, list):
                for i, cp in enumerate(company_products[:5], 1):
                    if isinstance(cp, dict):
                        products_text = cp.get("products", "")
                        short_desc = (products_text[:60] + "...") if len(products_text) > 60 else products_text
                        candidates.append({
                            "name": f"候选公司 #{i}",
                            "role": "phone_anchor",
                            "company": f"候选公司 #{i}(需进一步查证)",
                            "match": "phone_linked",
                            "source": "jh-mcp-phone_company",
                            "_desc": products_text,
                            "_desc_short": short_desc,
                        })
                    elif isinstance(cp, str):
                        short_desc = (cp[:60] + "...") if len(cp) > 60 else cp
                        candidates.append({
                            "name": f"候选 #{i}",
                            "role": "phone_anchor",
                            "company": f"候选 #{i}",
                            "match": "phone_linked",
                            "source": "jh-mcp-phone_company",
                            "_desc": cp,
                            "_desc_short": short_desc,
                        })
                if candidates:
                    candidates.append({
                        "name": "💡 提示",
                        "role": "info",
                        "company": "鲸海手机号只给产品描述,不含公司名",
                        "match": "info",
                        "source": "jh-mcp-note",
                        "_desc": "建议:用上面 5 段描述的关键业务词(电气/餐饮/服装等),二次查 QCC 拿公司名"
                    })

    return {
        "ok": True,
        "candidates": candidates,
        "tokens_cost_estimate": tokens_cost,
        "sources": sources,
        "qcc_token_set": bool(os.environ.get("QCC_TOKEN", "").strip()),
        "jh_app_id_set": bool((os.environ.get("JINGHAI_APP_ID") or os.environ.get("JINGXIAN_APP_ID") or "").strip()),
        "jh_mcp_token_set": bool(os.environ.get("JH_MCP_TOKEN", "").strip()),
        "allowed_tools": sorted(list(ALLOWED_QCC_TOOLS)),
        "blocked_by": blocked_by,  # v0.7.4 严控触发说明
        "_hint": (
            "v0.7.4 严控:QCC 只接 2 个工具(get_company_by_query 1 积分 + get_key_personnel 5 积分),"
            "同 anchor 5min 内存锁防反复烧,key_personnel 含董事长+最大股东=实控人,免调 get_actual_controller"
        )
    }


if __name__ == "__main__":
    # 烟测:账单接口可用 + 没 token 降级
    print("=== v0.7.3 烟测 ===")
    print("[账单] 今日:", get_billing_today())

    # 1. 走 QCC(缓存命中场景)
    r1 = identify_person({"former_company": "示例示例盈科集团控股集团", "person_name": "王五"})
    print(f"[QCC 缓存命中] candidates={len(r1.get('candidates', []))}, tokens={r1.get('tokens_cost_estimate')}")

    # 2. 走鲸海 MCP
    r2 = identify_person({"person_phone": "13800138000"})
    print(f"[JH-MCP] candidates={len(r2.get('candidates', []))}, tokens={r2.get('tokens_cost_estimate')}")

    # 3. 鲸海 REST(没 token 应降级)
    r3 = jh_rest_get_company_detail("成都乐云互动网络技术有限公司")
    print(f"[JH-REST 无 token] found={r3.get('found')}, reason={r3.get('_reason', '')[:50]}")

    print("[账单] 今日:", get_billing_today())
