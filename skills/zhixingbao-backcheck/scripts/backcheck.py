#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
执行宝 · 背调 Skill 核心脚本（zhixingbao-backcheck）

设计目标：让任何律师或团队，把自己的 MCP / REST 凭证接进来，做一次
"主体背调 + 执行中心分析"，并把每一次外部调取写进不可变台账。

四条硬规则（与执行宝策略文件 API_COST_POLICY_v1.yaml 一致）：
1. 主体不锁定就不调（企业要全称 + 18 位统一社会信用代码）。
2. 缓存优先，90 天内不重复付费。
3. 凭证只从 .env 或环境变量读，绝不写进代码、输出、日志。
4. 每次调取都写台账（append-only JSONL），原始记录永不修改。

纯标准库实现，Python 3.9+ 可直接跑，不需要 pip install 任何东西。

用法：
    # 1) 离线读本地缓存做背调（不花钱）
    python backcheck.py --name "某某科技有限公司" --cache cache.json --out ./out

    # 2) 连鲸海 REST 真调（需要 .env 里有 JINGXIAN_APP_ID / JINGXIAN_API_SECRET）
    python backcheck.py --name "某某科技有限公司" --uscc 91440300MA5EXAMPL1 --live --out ./out

    # 3) 连企查查 MCP SSE
    python backcheck.py --name "某某科技有限公司" --live --qcc --out ./out

    # 4) 只看会调什么，不真调
    python backcheck.py --name "某某科技有限公司" --uscc 91440300MA5EXAMPL1 --live --dry-run
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import ssl
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

VERSION = "1.0.0"

# ---------------------------------------------------------------- 配置常量
SNAPSHOT_TTL_DAYS = 90
EST_POINTS_PER_CALL = 5           # 内部积分（1 积分 = 0.01 元）
EST_CNY_PER_CALL = 0.05           # 供应商计价预估，实际以供应商账单为准
JINGHAI_API_BASE = os.environ.get("JINGXIAN_API_BASE", "https://www.kqdaas.com").rstrip("/")
JINGHAI_COMPANY_PATH = "/DataService/api/v3/company/detail"
QCC_COMPANY_URL = "https://agent.qcc.com/mcp/company/stream"

# dataset_id -> 中文名，用于报告分组
DATASET_LABELS = {
    "jh_10029_case_list": "立案信息",
    "jh_10031_termination_overview": "终本概览",
    "jh_10034_execution_list": "被执行记录",
    "jh_10035_dishonest_list": "失信记录",
    "jh_10036_high_spending_list": "限制高消费",
    "jh_10037_chattel_mortgage_list": "动产抵押",
    "jh_10004_shareholder_list": "股东出资",
    "jh_10006_key_person_list": "主要人员",
    "jh_10028_court_trial_list": "开庭公告",
    "jh_court_notice_list": "法院公告",
}

# 前端报告允许的 dataset 类别（与策略 front_report.allowed_dataset_kinds 对齐）
FRONT_ALLOWED = {"subject_base", "overview", "list"}
FRONT_FORBIDDEN = {"record_detail"}

COMPANY_KEYWORDS = ("公司", "集团", "有限", "责任", "股份", "合伙", "厂", "店", "中心")
USCC_RE = re.compile(r"^[0-9A-HJ-NPQRTUWXY]{18}$")


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def mask(value: str) -> str:
    v = (value or "").strip()
    if not v:
        return ""
    return "****" + v[-4:] if len(v) >= 4 else "****"


def load_dotenv(path: Path) -> dict:
    """读 .env，只取我们关心的键。凭证永远不回显。"""
    vals: dict[str, str] = {}
    if not path.exists():
        return vals
    try:
        text = path.read_bytes().decode("utf-8-sig", errors="replace")
    except OSError:
        return vals
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        v = v.strip().strip('"').strip("'")
        if " #" in v:
            v = v.split(" #", 1)[0].rstrip()
        vals[k.strip()] = v
    return vals


def read_secret(env: dict, key: str) -> str:
    """环境变量优先，其次 .env。"""
    return (os.environ.get(key) or env.get(key) or "").strip()


# ---------------------------------------------------------------- 闸门
def gate3_subject(name: str, uscc: str) -> tuple[bool, str, dict]:
    """主体锁定：企业必须全称 + 关键词 + 18 位 USCC。自然人走另外的入口。"""
    subject = {"type": "company", "name": name.strip(), "uscc": uscc.strip()}
    if len(name.strip()) < 8:
        return False, "SUBJECT_INPUT_INVALID", subject
    if not any(k in name for k in COMPANY_KEYWORDS):
        return False, "SUBJECT_INPUT_INVALID", subject
    if not uscc.strip():
        return False, "SUBJECT_INPUT_INVALID", subject
    if not USCC_RE.match(uscc.strip()):
        return False, "SUBJECT_INPUT_INVALID", subject
    subject["subject_key"] = f"company:{uscc.strip()}"
    return True, "", subject


def gate4_datasets(dataset_ids: list[str]) -> tuple[bool, str]:
    """前端可见的 dataset 类别必须是 list / overview / subject_base。"""
    for did in dataset_ids:
        kind = "list" if did.endswith("_list") else "overview"
        if kind in FRONT_FORBIDDEN:
            return False, "DETAIL_FRONTEND_FORBIDDEN"
        if kind not in FRONT_ALLOWED:
            return False, "DATASET_NOT_ALLOWED"
    return True, ""


# ---------------------------------------------------------------- 缓存
def load_cache(path: Optional[Path]) -> dict:
    if not path or not path.exists():
        return {}
    try:
        data = json.loads(path.read_bytes().decode("utf-8-sig", errors="replace"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def cache_lookup(cache: dict, name: str, uscc: str, ttl_days: int = SNAPSHOT_TTL_DAYS) -> dict:
    """按主体在缓存里找company detail + 全部 dataset 列表。"""
    out: dict[str, Any] = {"company": None, "datasets": {}, "hits": [], "stale": False}
    if not cache:
        return out

    uscc = (uscc or "").strip()
    matched_uscc = uscc
    for key, entry in cache.items():
        if not isinstance(entry, dict):
            continue
        if entry.get("company_name") == name and isinstance(entry.get("data"), dict):
            if out["company"] is None:
                out["company"] = entry
            cn = str(entry["data"].get("creditNumber") or entry["data"].get("uscc") or "")
            if cn and not matched_uscc:
                matched_uscc = cn

    if not matched_uscc:
        return out

    prefix = f"company:{matched_uscc}:"
    cutoff = datetime.now(timezone.utc) - timedelta(days=ttl_days)
    for key, entry in cache.items():
        if not isinstance(entry, dict):
            continue
        sk = str(entry.get("subject_key") or "")
        if not sk.startswith(prefix):
            continue
        did = str(entry.get("dataset_id") or "")
        if not did:
            continue
        recs = entry.get("records")
        if recs is None and isinstance(entry.get("data"), dict):
            recs = entry["data"].get("records")
        out["datasets"][did] = {
            "dataset_id": did,
            "label": DATASET_LABELS.get(did, did),
            "queried_at": entry.get("queried_at"),
            "count": len(recs or []),
            "records": recs or [],
            "response_sha256": entry.get("response_sha256"),
            "cache_key": key,
        }
        out["hits"].append(did)
        qa = entry.get("queried_at")
        if qa:
            try:
                dt = datetime.fromisoformat(str(qa))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                if dt < cutoff:
                    out["stale"] = True
            except ValueError:
                pass
    out["uscc"] = matched_uscc
    return out


# ---------------------------------------------------------------- 外部调取
def http_json(url: str, payload: dict, headers: dict, timeout: int = 10) -> tuple[int, bytes]:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST", headers=headers)
    ctx = ssl.create_default_context()
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except Exception:
        return 0, b""


def call_jinghai_rest(name: str, app_id: str, secret: str) -> tuple[int, dict]:
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "X-Jinghai-App-Id": app_id,
        "X-Jinghai-Api-Key": secret,
    }
    status, raw = http_json(JINGHAI_API_BASE + JINGHAI_COMPANY_PATH, {"name": name}, headers)
    try:
        return status, json.loads(raw.decode("utf-8", errors="replace"))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return status, {"_raw_len": len(raw)}


def call_qcc_sse(name: str, token: str, tool: str = "get_company_by_query") -> tuple[int, Optional[dict]]:
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "Authorization": "Bearer " + token,
    }
    payload = {"jsonrpc": "2.0", "id": "zhixingbao-backcheck", "method": "tools/call",
               "params": {"name": tool, "arguments": {"query": name}}}
    status, raw = http_json(QCC_COMPANY_URL, payload, headers, timeout=12)
    if status != 200:
        return status, None
    text = raw.decode("utf-8", errors="replace")
    for chunk in text.split("data: ")[1:]:
        c = chunk.strip().split("\n\nevent", 1)[0].strip()
        if c.startswith("{"):
            try:
                obj = json.loads(c)
            except json.JSONDecodeError:
                continue
            if "error" in obj:
                return status, {"_error": obj["error"]}
            content = (obj.get("result") or {}).get("content") or []
            for item in content:
                if isinstance(item, dict) and item.get("type") == "text":
                    try:
                        return status, json.loads(item.get("text", "{}"))
                    except json.JSONDecodeError:
                        return status, {"_text": str(item.get("text", ""))[:2000]}
    return status, None


# ---------------------------------------------------------------- 台账
LEDGER_FIELDS = [
    "subject_key", "subject_name", "order_id", "case_id", "dataset_id", "dataset_kind",
    "provider", "estimated_points", "estimated_cny", "actual_points", "actual_cny",
    "cache_status", "snapshot_id", "actor", "purpose",
]


def write_ledger(path: Path, row: dict) -> None:
    """append-only。原始记录永不修改，纠错只能新增行。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    full = {k: row.get(k, "") for k in LEDGER_FIELDS}
    full["logged_at"] = now_iso()
    full["event_type"] = row.get("event_type", "provider_call")
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(full, ensure_ascii=False) + "\n")


# ---------------------------------------------------------------- 归类与分析
def build_clues(subject: dict, found: dict) -> dict:
    """把原始数据归成执行中心分析的四组线索。"""
    company = (found.get("company") or {}).get("data") or {}
    ds = found.get("datasets") or {}

    clues: dict[str, list] = {"主体与股权": [], "司法与执行": [], "信用惩戒": [], "财产线索": []}

    if company:
        base = f"{company.get('companyName') or company.get('name') or subject['name']}"
        clues["主体与股权"].append({
            "type": "工商登记",
            "detail": (f"统一社会信用代码 {company.get('creditNumber') or subject.get('uscc') or '未取得'}；"
                       f"法定代表人 {company.get('juridicalPerson') or '未取得'}；"
                       f"注册资本 {company.get('registeredCapital') or '未取得'}；"
                       f"经营状态 {company.get('companyStatus') or company.get('businessStatus') or '未取得'}；"
                       f"成立 {company.get('establishTime') or '未取得'}；"
                       f"地址 {company.get('address') or company.get('regitAddress') or '未取得'}"),
            "source": "company_detail",
        })

    for r in ds.get("jh_10004_shareholder_list", {}).get("records", []) or []:
        clues["主体与股权"].append({
            "type": "股东出资",
            "detail": (f"{r.get('name') or '未取得'}（{r.get('type') or '类型未知'}），"
                       f"持股 {r.get('shareholdingRatio') or '未取得'}，"
                       f"认缴 {r.get('planPayedNumber') or '未取得'}，"
                       f"实缴 {r.get('payedNumber') if r.get('payedNumber') is not None else '未取得'}"),
            "source": "jh_10004_shareholder_list",
        })

    for r in ds.get("jh_10006_key_person_list", {}).get("records", []) or []:
        clues["主体与股权"].append({
            "type": "主要人员",
            "detail": f"{r.get('name') or '未取得'}，职务 {r.get('position') or '未取得'}",
            "source": "jh_10006_key_person_list",
        })

    for did, label, formatter in (
        ("jh_10029_case_list", "立案信息",
         lambda r: f"{r.get('caseNo') or '案号未取得'}｜{r.get('caseCause') or '案由未取得'}｜"
                   f"{r.get('caseStatus') or '状态未取得'}｜当事人 {'、'.join(r.get('parties') or []) or '未取得'}"),
        ("jh_10034_execution_list", "被执行记录",
         lambda r: f"{r.get('caseNumber') or '案号未取得'}｜{r.get('amount') or '金额未取得'}｜"
                   f"{r.get('court') or '法院未取得'}"),
        ("jh_10031_termination_overview", "终本概览",
         lambda r: json.dumps(r, ensure_ascii=False)[:300]),
        ("jh_10028_court_trial_list", "开庭公告",
         lambda r: f"{r.get('caseNo') or '案号未取得'}｜{r.get('causeAction') or '案由未取得'}｜"
                   f"{r.get('court') or '法院未取得'}"),
    ):
        for r in ds.get(did, {}).get("records", []) or []:
            clues["司法与执行"].append({"type": label, "detail": formatter(r), "source": did})

    for did, label, formatter in (
        ("jh_10035_dishonest_list", "失信被执行人",
         lambda r: f"{r.get('caseNumber') or '案号未取得'}｜{r.get('executionStatus') or '状态未取得'}｜"
                   f"{r.get('executionDesc') or '情形未取得'}｜{r.get('court') or '法院未取得'}"),
        ("jh_10036_high_spending_list", "限制高消费",
         lambda r: f"{r.get('caseNumber') or '案号未取得'}｜{r.get('name') or '姓名未取得'}｜"
                   f"{r.get('court') or '法院未取得'}"),
    ):
        for r in ds.get(did, {}).get("records", []) or []:
            clues["信用惩戒"].append({"type": label, "detail": formatter(r), "source": did})

    for r in ds.get("jh_10037_chattel_mortgage_list", {}).get("records", []) or []:
        holders = "、".join(
            str(m.get("name")) for m in (r.get("mortgagees") or []) if isinstance(m, dict) and m.get("name")
        ) or "未取得"
        clues["财产线索"].append({
            "type": "动产抵押",
            "detail": (f"抵押权人 {holders}；类型 {r.get('type') or '未取得'}；"
                       f"金额 {r.get('amount') or '未取得'}；期间 {r.get('period') or '未取得'}；"
                       f"编号 {r.get('number') or '未取得'}"),
            "source": "jh_10037_chattel_mortgage_list",
        })
    return clues


def next_steps(clues: dict, subject: dict) -> list[str]:
    """执行中心分析：把线索翻译成下一步动作。动作对应方法论里的调查轮次。"""
    steps: list[str] = []
    n_credit = len(clues["信用惩戒"])
    n_exec = len(clues["司法与执行"])
    n_asset = len(clues["财产线索"])

    if n_credit:
        steps.append(f"第 1 轮 公开渠道已命中 {n_credit} 条信用惩戒记录：把这些案号逐个回源到裁判文书网，"
                     f"确认是否属于“有履行能力而拒不履行”或“违反财产报告制度”，两条都可能构成拒执罪情形。")
    if n_exec:
        steps.append(f"第 1 轮 命中 {n_exec} 条司法执行记录：按金额排序，把大额案件的申请执行人、法院、"
                     f"标的金额拉成一张表，判断本案的清偿顺位与参与分配可能性。")
    if n_asset:
        steps.append(f"第 3 轮 律师调查令：动产抵押记录指向具体标的（多为车辆或设备），"
                     f"用调查令调车辆登记档案与不动产抵押档案，拿到 VIN、登记号、查封状态，"
                     f"确认能不能实际扣押变现——查得到扣不到是常态。")
    steps.append("第 3 轮 银行流水调查令：对在执行案件中出现过的每个银行账号调过去 5 年流水，"
                 "看转移路径与回流时间点，这是拒执罪最关键的证据。")
    steps.append("第 3 轮 不动产登记调查令：调完整登记簿（含抵押、查封、变更历史），"
                 "查被执行人名下及关联公司名下不动产。")
    steps.append("第 4 轮 拒执罪：以“有履行能力而拒不履行 + 财产报告制度违规 + 财产转移痕迹”三线并行，"
                 "先出拒签证据卡，再决定是否控告。")
    if not steps:
        steps.append("本轮公开渠道无命中，先做第 2 轮卷宗挖掘：终本裁定、财产查询反馈表、"
                     "财产申报表、送达地址确认书、判决书五样材料先定位。")
    return steps


def render_markdown(result: dict) -> str:
    s = result["subject"]
    lines = [
        f"# 背调与执行中心分析 · {s['name']}",
        "",
        f"- 生成时间：{result['generated_at']}",
        f"- 主体锁定：{'通过' if result['gate_trace'][0]['ok'] else '未通过'}（主体键 {s.get('subject_key', '未生成')}）",
        f"- 数据来源：{'、'.join(result['providers']) or '无'}",
        f"- 缓存命中：{'是' if result['cache_hit'] else '否'}；数据是否超期：{'是' if result['stale'] else '否'}",
        f"- 外部调取次数：{result['provider_calls_count']}；预估费用：{result['estimated_cny']:.2f} 元",
        "",
        "## 一、企业基本信息",
        "",
    ]
    for c in result["clues"]["主体与股权"]:
        lines.append(f"- **{c['type']}**：{c['detail']}（信源 {c['source']}）")
    lines += ["", "## 二、司法与执行", ""]
    if result["clues"]["司法与执行"]:
        for c in result["clues"]["司法与执行"]:
            lines.append(f"- **{c['type']}**：{c['detail']}（信源 {c['source']}）")
    else:
        lines.append("- 本轮无命中")
    lines += ["", "## 三、信用惩戒", ""]
    if result["clues"]["信用惩戒"]:
        for c in result["clues"]["信用惩戒"]:
            lines.append(f"- **{c['type']}**：{c['detail']}（信源 {c['source']}）")
    else:
        lines.append("- 本轮无命中")
    lines += ["", "## 四、财产线索", ""]
    if result["clues"]["财产线索"]:
        for c in result["clues"]["财产线索"]:
            lines.append(f"- **{c['type']}**：{c['detail']}（信源 {c['source']}）")
    else:
        lines.append("- 本轮无命中")
    lines += ["", "## 五、下一步动作", ""]
    for i, st in enumerate(result["next_steps"], 1):
        lines.append(f"{i}. {st}")
    lines += ["", "## 六、闸门轨迹", "", "| 闸门 | 结果 | 说明 |", "|:--|:--|:--|"]
    for g in result["gate_trace"]:
        lines.append(f"| {g['gate']} | {'通过' if g['ok'] else '拒绝'} | {g.get('note', '')} |")
    lines += ["", "## 七、这次没做到什么", ""]
    for lim in result["limits"]:
        lines.append(f"- {lim}")
    lines += ["", "---", "",
              "*本报告由 zhixingbao-backcheck Skill 生成。原始数据来自外部工商与司法数据源，",
              "属公开信息整理，不构成对事实或责任的认定。用于执行案件线索筛查时，每一条都要回到原件核对。*"]
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------- 主流程
def main() -> int:
    ap = argparse.ArgumentParser(description="执行宝背调 Skill 核心脚本")
    ap.add_argument("--name", required=True, help="企业全称")
    ap.add_argument("--uscc", default="", help="18 位统一社会信用代码")
    ap.add_argument("--cache", default="", help="本地缓存 JSON 路径（鲸海/QCC 缓存）")
    ap.add_argument("--live", action="store_true", help="允许真实调取外部数据源")
    ap.add_argument("--qcc", action="store_true", help="额外调用企查查 MCP SSE")
    ap.add_argument("--dry-run", action="store_true", help="只展示将要调什么，不真调")
    ap.add_argument("--out", default="", help="输出目录")
    ap.add_argument("--ledger", default="", help="台账 JSONL 路径")
    ap.add_argument("--actor", default="", help="操作人标识")
    ap.add_argument("--purpose", default="", help="调取目的，写进台账")
    ap.add_argument("--env", default=".env", help="凭证文件路径")
    ap.add_argument("--max-calls", type=int, default=1, help="本次最多真实调取次数")
    args = ap.parse_args()

    gate_trace: list[dict] = []
    providers: list[str] = []
    provider_calls = 0
    est_cny = 0.0

    # gate 1 鉴权
    env = load_dotenv(Path(args.env))
    jh_id = read_secret(env, "JINGXIAN_APP_ID")
    jh_secret = read_secret(env, "JINGXIAN_API_SECRET")
    qcc_token = read_secret(env, "QCC_TOKEN")
    have_cred = bool((jh_id and jh_secret) or qcc_token)
    gate_trace.append({
        "gate": "gate1_auth",
        "ok": True,
        "note": (f"凭证可用（鲸海 {mask(jh_id)} / 企查查 {mask(qcc_token)}）" if have_cred
                 else "未配置凭证，只能走缓存（--live 会直接拒绝）"),
    })

    # 缓存预读（只读本地文件，不产生费用），用于反查统一社会信用代码
    cache_path = Path(args.cache) if args.cache else None
    cache = load_cache(cache_path)
    probe = cache_lookup(cache, args.name, args.uscc)
    resolved_uscc = (args.uscc or "").strip() or (probe.get("uscc") or "")

    # gate 3 主体锁定
    ok3, err3, subject = gate3_subject(args.name, resolved_uscc)
    gate_trace.append({"gate": "gate3_subject", "ok": ok3, "note": err3 or "主体已锁定"})
    if not ok3:
        print(f"[拒绝] {err3}：企业主体需要全称 + 18 位统一社会信用代码。"
              f"不要用简称，不要用近似公司名绕过。", file=sys.stderr)
        return 2

    # gate 4 数据集白名单
    ok4, err4 = gate4_datasets(list(DATASET_LABELS.keys()))
    gate_trace.append({"gate": "gate4_dataset_allowlist", "ok": ok4, "note": err4 or "只读 list / overview 类"})

    # gate 5 缓存优先
    found = cache_lookup(cache, args.name, subject.get("uscc", ""))
    cache_hit = bool(found.get("company") or found.get("datasets"))
    gate_trace.append({
        "gate": "gate5_cache_and_idempotency",
        "ok": True,
        "note": (f"缓存命中 {len(found.get('datasets', {}))} 个数据集"
                 + ("（数据已超 90 天，建议付费刷新）" if found.get("stale") else "")
                 if cache_hit else "缓存无命中"),
    })

    # gate 6 预算
    planned = 0
    if args.live and not cache_hit:
        planned = 1 + (1 if args.qcc and qcc_token else 0)
    if planned > args.max_calls:
        planned = args.max_calls
    est_cny = planned * EST_CNY_PER_CALL
    gate_trace.append({
        "gate": "gate6_budget",
        "ok": True,
        "note": f"本次最多真实调取 {planned} 次，预估 {planned} × {EST_POINTS_PER_CALL} 积分 ≈ {est_cny:.2f} 元",
    })

    if args.live and not cache_hit:
        if not have_cred:
            gate_trace.append({"gate": "gate0_provider_access", "ok": False,
                               "note": "未配置凭证，DIRECT_PROVIDER_CALL_FORBIDDEN"})
            print("[拒绝] 未配置凭证。请在 .env 里放 JINGXIAN_APP_ID / JINGXIAN_API_SECRET 或 QCC_TOKEN。",
                  file=sys.stderr)
            return 3
        if args.dry_run:
            gate_trace.append({"gate": "gate0_provider_access", "ok": True,
                               "note": f"dry-run：计划调取 {planned} 次，未真实发起"})
        else:
            if jh_id and jh_secret:
                status, payload = call_jinghai_rest(args.name, jh_id, jh_secret)
                providers.append("jinghai_rest")
                provider_calls += 1
                if status == 200 and isinstance(payload, dict):
                    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
                    ck = "rest:v2:" + hashlib.sha256(
                        json.dumps({"n": args.name, "t": now_iso()}, ensure_ascii=False).encode()
                    ).hexdigest()
                    cache[ck] = {
                        "found": True,
                        "company_name": args.name,
                        "data": data,
                        "raw_status": status,
                        "queried_at": now_iso(),
                        "response_sha256": hashlib.sha256(
                            json.dumps(data, ensure_ascii=False).encode()).hexdigest(),
                        "subject_key": subject["subject_key"],
                        "_source": "jinghai_rest",
                        "_tokens_cost_estimate": EST_POINTS_PER_CALL,
                    }
                    if cache_path:
                        cache_path.parent.mkdir(parents=True, exist_ok=True)
                        cache_path.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")
                    found = cache_lookup(cache, args.name, args.uscc)
                    gate_trace.append({"gate": "gate0_provider_access", "ok": True,
                                       "note": f"鲸海 REST 真实调取成功 HTTP {status}"})
                else:
                    gate_trace.append({"gate": "gate0_provider_access", "ok": False,
                                       "note": f"鲸海 REST 返回 HTTP {status}"})
            if args.qcc and qcc_token and provider_calls < args.max_calls:
                status, payload = call_qcc_sse(args.name, qcc_token)
                providers.append("qcc_mcp_sse")
                provider_calls += 1
                gate_trace.append({
                    "gate": "gate0_provider_access",
                    "ok": bool(payload),
                    "note": f"企查查 MCP SSE 返回 HTTP {status}",
                })
    elif args.live and cache_hit:
        providers.append("cache")
        gate_trace.append({"gate": "gate0_provider_access", "ok": True,
                           "note": "缓存已命中，未发起任何外部调取，未产生费用"})
    elif cache_hit:
        providers.append("cache")

    clues = build_clues(subject, found)
    steps = next_steps(clues, subject)

    result = {
        "tool": "zhixingbao-backcheck",
        "version": VERSION,
        "generated_at": now_iso(),
        "subject": subject,
        "providers": providers or ["cache"],
        "cache_hit": cache_hit,
        "stale": bool(found.get("stale")),
        "provider_calls_count": provider_calls,
        "estimated_cny": est_cny,
        "gate_trace": gate_trace,
        "clues": clues,
        "next_steps": steps,
        "datasets_covered": sorted((found.get("datasets") or {}).keys()),
        "limits": [
            "本轮只覆盖公开渠道（工商 + 司法 + 失信 + 限高 + 抵押 + 股东 + 主要人员 + 开庭），"
            "不等于被执行人全部财产。",
            "银行流水、不动产登记档案、车辆登记档案、保险保单、证券持仓需要律师调查令或律师函，"
            "本脚本不覆盖。",
            "失信 / 限高 / 抵押记录反映的是登记口径，登记滞后与注销都可能造成遗漏，"
            "每条都要回裁判文书网、法院或登记中心核对原件。",
            "股权结构来自公开登记，实控人判断规则是“董事长 + 持股比例最大”，"
            "存在代持情形时结论不成立。",
            "本工具不产出法律意见，只产出线索与下一步动作清单。",
        ],
    }

    # 台账
    if args.ledger:
        lp = Path(args.ledger)
        for did in result["datasets_covered"]:
            write_ledger(lp, {
                "subject_key": subject.get("subject_key", ""),
                "subject_name": subject["name"],
                "order_id": "",
                "case_id": "",
                "dataset_id": did,
                "dataset_kind": "list",
                "provider": "cache" if not provider_calls else "jinghai_rest",
                "estimated_points": 0 if not provider_calls else EST_POINTS_PER_CALL,
                "estimated_cny": 0 if not provider_calls else EST_CNY_PER_CALL,
                "actual_points": 0 if not provider_calls else EST_POINTS_PER_CALL,
                "actual_cny": 0 if not provider_calls else EST_CNY_PER_CALL,
                "cache_status": "hit",
                "snapshot_id": (found.get("datasets") or {}).get(did, {}).get("response_sha256", ""),
                "actor": args.actor or os.environ.get("USERNAME", ""),
                "purpose": args.purpose,
            })
        if provider_calls:
            write_ledger(lp, {
                "subject_key": subject.get("subject_key", ""),
                "subject_name": subject["name"],
                "dataset_id": "company_detail",
                "dataset_kind": "subject_base",
                "provider": "+".join(providers),
                "estimated_points": EST_POINTS_PER_CALL * provider_calls,
                "estimated_cny": EST_CNY_PER_CALL * provider_calls,
                "actual_points": EST_POINTS_PER_CALL * provider_calls,
                "actual_cny": EST_CNY_PER_CALL * provider_calls,
                "cache_status": "miss",
                "actor": args.actor or os.environ.get("USERNAME", ""),
                "purpose": args.purpose,
            })

    # 输出
    out_dir = Path(args.out) if args.out else Path.cwd()
    out_dir.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r"[^\w一-鿿-]+", "_", subject["name"])[:40]
    json_path = out_dir / f"backcheck_{safe}.json"
    md_path = out_dir / f"backcheck_{safe}.md"
    json_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    md_path.write_text(render_markdown(result), encoding="utf-8")
    print(f"[完成] {json_path}")
    print(f"[完成] {md_path}")
    print(f"[统计] 数据集 {len(result['datasets_covered'])} 个；线索 "
          f"{sum(len(v) for v in clues.values())} 条；外部调取 {provider_calls} 次；"
          f"预估 {est_cny:.2f} 元")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
