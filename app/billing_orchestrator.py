# -*- coding: utf-8 -*-
"""
执行宝 v0.7.6 积分路由 + QueryOrchestrator 骨架
示例律师 2026-07-22 08:37 严令(项目生死环节):
  1. 免费档 0 供应商成本(硬约束,绝不调)
  2. 主体锁定:企业必须完整名称+18位统一社会信用代码;自然人必须姓名+关联企业
  3. 4 档收费 + 预算上限:Free 0 / Basic 10 / Pro 35 / Consult 100
  4. Agent 不能直连 QCC/鲸海,只能提交结构化意图
  5. 6 道闸门:鉴权 → 支付 → 主体 → 套餐 → 缓存 → 幂等 → 预算
  6. 名称错时让用户自己改,绝不替用户模糊匹配
"""
import json
import os
import re
import time
from pathlib import Path
from runtime_paths import runtime_data_dir
from typing import Optional

# ---------- 4 档预算配置(2026-07-22 示例律师严令) ----------
TIER_BUDGETS = {
    "free": 5,          # 免费主体确认:最多 1 次企业身份三要素查询
    "identity": 20,     # 1 元初步报告:经营/司法计数各 1 次 + 最新年报列表及详情
    "basic": 35,        # 49 元报告:7 个已核验列表/总览,每项最多 5 积分
    "pro": 55,          # 完整报告:11 个已核验列表/总览,每项最多 5 积分
    "consult": 100,     # 399 元律师解读:≤100 QCC 积分(默认 99 元档)
}
TIER_LABELS = {
    "free": "免费预览",
    "identity": "1 元企业身份确认",
    "basic": "49 元基础报告",
    "pro": "99 元完整报告",
    "consult": "399 元律师解读",
}

# ---------- 每档允许的工具集(白名单,G2 阶段实施) ----------
# 严控:绝不允许散弹枪式全调
TIER_ALLOWED_TOOLS = {
    "free": [],  # 免费档:0 个工具
    "identity": [],  # 只允许 ProviderGateway 的企业精确搜索
    "basic": [
        # 1 次 risk_scan(5 积分)+ 1 个命中明细(5 积分)
        ("qcc-executive", "get_executive_risk_scan", 5),
        ("qcc-executive", "get_executive_terminated_cases", 5),
        ("qcc-executive", "get_executive_dishonest", 5),
        ("qcc-executive", "get_executive_judgment_debtor", 5),
        ("qcc-executive", "get_executive_high_consumption_ban", 5),
        ("qcc-executive", "get_executive_equity_freeze", 5),
    ],
    "pro": [
        # 复用 basic + 1 次股东(20 积分)+ 1 次风险扫描(5 积分)+ 2 个命中明细(5×2=10 积分)= 35
        ("qcc-company", "get_company_by_query", 1),
        ("qcc-company", "get_key_personnel", 5),
        ("qcc-company", "get_shareholder_info", 20),
        ("qcc-executive", "get_executive_risk_scan", 5),
    ],
    "consult": [
        # 律师勾选专项后才允许追加,默认不加
        ("qcc-company", "get_company_by_query", 1),
        ("qcc-company", "get_key_personnel", 5),
        ("qcc-company", "get_shareholder_info", 20),
        ("qcc-executive", "get_executive_risk_scan", 5),
        ("qcc-executive", "get_executive_related_companies", 5),
        ("qcc-executive", "get_executive_equity_freeze", 5),
    ],
}

# ---------- 错误码(标准化 7 类) ----------
ERR_CODES = {
    "SUBJECT_INPUT_INVALID": "主体输入无效,请补全企业名称+统一社会信用代码,或自然人姓名+关联企业",
    "ANCHOR_REQUIRED": "自然人查询必须补充关联企业及其统一社会信用代码",
    "NO_PAID_PROVIDER_CALL": "免费档不可调用付费数据库,请升级套餐或联系律师",
    "TIER_BUDGET_EXCEEDED": "本档位积分预算已用完,请升级或重新下单",
    "PAYMENT_NOT_VERIFIED": "订单未验签通过,不可调用付费接口",
    "BLOCKED_EXTERNAL_CREDENTIAL": "无鲸海正式凭证,接口被外部阻塞",
    "AGENT_DIRECT_CALL_FORBIDDEN": "Agent 不得直连供应商,请通过 QueryOrchestrator 提交结构化意图",
    "CANDIDATE_CONFIRMATION_REQUIRED": "请先确认候选主体；确认前不会调用详情接口或扣减套餐预算",
    "NO_CONFIRMED_PERSON": "现有信息无法确认唯一自然人，请补充关联企业或联系律师评估",
}

# ---------- 主体锁定(示例律师 8:37 严令:必须完整名称+统一代码) ----------
# 18 位统一社会信用代码:9-1-9 开头数字 + 大写字母 + 数字(GB 32100-2015)
USCC_PATTERN = re.compile(r"^[0-9A-HJ-NPQRTUWXY]{2}[0-9]{6}[0-9A-HJ-NPQRTUWXY]{10}$")
PHONE_PATTERN = re.compile(r"^1[3-9]\d{9}$")
ID_PATTERN = re.compile(r"^\d{17}[\dXx]$")

# 企业全称关键词(防简称/字号过线,示例律师 8:37 严令:必须全称)
COMPANY_KEYWORDS = ("公司", "集团", "有限", "股份", "责任", "合伙", "企业", "中心", "事务所", "厂", "店", "院", "社", "会")

def validate_subject(subject: dict) -> tuple[bool, str]:
    """
    主体锁定校验(示例律师 8:37 严令)
    返回 (ok, error_code)
    输入: {subject_type, full_name, uscc, person_name, related_company_uscc, ...}
    """
    subject_type = (subject.get("subject_type") or "").strip().lower()
    if subject_type == "company":
        full_name = (subject.get("full_name") or "").strip()
        uscc = (subject.get("uscc") or "").strip().upper()
        # 严令:企业全称长度必须 ≥ 8 字符,必须含企业关键词(防"盈科"这种简称)
        if not full_name or len(full_name) < 8:
            return False, "SUBJECT_INPUT_INVALID"
        if not any(kw in full_name for kw in COMPANY_KEYWORDS):
            return False, "SUBJECT_INPUT_INVALID"
        if not uscc or not USCC_PATTERN.match(uscc):
            return False, "SUBJECT_INPUT_INVALID"
        return True, ""
    elif subject_type == "person":
        person_name = (subject.get("person_name") or "").strip()
        related_company_uscc = (subject.get("related_company_uscc") or "").strip().upper()
        related_company_name = (subject.get("related_company_name") or "").strip()
        if not person_name:
            return False, "SUBJECT_INPUT_INVALID"
        # 严令:自然人必须有"姓名+关联企业"两要素
        if not related_company_name or len(related_company_name) < 8:
            return False, "ANCHOR_REQUIRED"
        if not any(kw in related_company_name for kw in COMPANY_KEYWORDS):
            return False, "ANCHOR_REQUIRED"
        if not related_company_uscc or not USCC_PATTERN.match(related_company_uscc):
            return False, "ANCHOR_REQUIRED"
        return True, ""
    else:
        return False, "SUBJECT_INPUT_INVALID"

def normalize_subject(subject: dict) -> dict:
    """
    主体标准化(只允许:全半角 + 首尾空格 + USCC 大小写 + 合法括号转换)
    严令:不得删除"市/集团/有限责任"等语义字符
    """
    out = dict(subject)
    for k in ("full_name", "person_name", "related_company_name"):
        v = out.get(k)
        if isinstance(v, str):
            # 全半角统一(NFKC)+ 去首尾空格
            import unicodedata
            out[k] = unicodedata.normalize("NFKC", v).strip()
    for k in ("uscc", "related_company_uscc"):
        v = out.get(k)
        if isinstance(v, str):
            out[k] = v.strip().upper()
    return out


def build_confirmation_prompt(candidates: list, person_name: str = "") -> dict:
    """只把已经取得的候选转换成确认卡；本函数本身绝不发起供应商查询。"""
    safe_candidates = []
    for item in (candidates or [])[:5]:
        if not isinstance(item, dict):
            continue
        company_name = str(item.get("company_name") or item.get("companyName") or "").strip()
        if not company_name:
            continue
        safe_candidates.append({
            "candidate_id": str(item.get("candidate_id") or item.get("id") or ""),
            "company_name": company_name,
            "credit_number_masked": str(item.get("credit_number_masked") or item.get("creditNumber") or ""),
            "legal_representative": str(item.get("legal_representative") or item.get("juridicalPerson") or ""),
            "source": str(item.get("source") or "cache_or_paid_search"),
            "data_date": str(item.get("data_date") or ""),
        })
    if not safe_candidates:
        return {"confirmed": False, "error_code": "NO_CONFIRMED_PERSON", "candidates": []}
    prefix = f"你是否要找以下企业中的{person_name}？" if person_name else "请选择你要查询的企业："
    return {
        "confirmed": False,
        "error_code": "CANDIDATE_CONFIRMATION_REQUIRED",
        "prompt": prefix,
        "candidates": safe_candidates,
        "max_candidates": 5,
        "provider_calls_allowed": False,
        "payment_allowed_after_selection": True,
    }

# ---------- QueryOrchestrator 骨架(6 道闸门) ----------
class QueryOrchestrator:
    """
    v0.7.6 骨架:G2 阶段完整实现,G0/G1 阶段先做免费档硬 0 + 主体锁定
    严令:Agent 不得直连供应商,只能通过本 orchestrator 提交结构化意图
    """

    def __init__(self, tier: str, order_id: str = "", subject: dict = None):
        self.tier = tier
        self.order_id = order_id
        self.subject = normalize_subject(subject or {})
        self.budget = TIER_BUDGETS.get(tier, 0)
        self.allowed_tools = TIER_ALLOWED_TOOLS.get(tier, [])
        self.tier_label = TIER_LABELS.get(tier, "未知档位")
        self.calls_log = []  # 每次调供应商记一行,严控不超预算

    def gate1_auth(self) -> tuple[bool, str]:
        """闸门 1:鉴权(占位,G2 阶段对接微信支付)"""
        if self.tier in ("free",):
            return True, ""
        # paid tiers:必须 order_id 非空
        if not self.order_id:
            return False, "PAYMENT_NOT_VERIFIED"
        return True, ""

    def gate2_payment(self) -> tuple[bool, str]:
        """闸门 2:支付验签(占位,G2 阶段接微信支付沙箱)"""
        if self.tier == "free":
            return True, ""
        # TODO G2: 调微信支付 API 验签 order_id
        # 目前 v0.7.6 骨架:order_id 必须以 CONSULT_ 开头(示例律师 23:55 占位约定)
        if not self.order_id.startswith("CONSULT_"):
            return False, "PAYMENT_NOT_VERIFIED"
        return True, ""

    def gate3_subject(self) -> tuple[bool, str]:
        """闸门 3:主体锁定(已实现,示例律师 8:37 严令)"""
        return validate_subject(self.subject)

    def gate4_tier_allowlist(self, tool_name: str) -> tuple[bool, str]:
        """闸门 4:套餐白名单(严控,工具必须在 tier 的白名单内)"""
        if not self.allowed_tools:
            return False, "NO_PAID_PROVIDER_CALL"
        for ep, tool, cost in self.allowed_tools:
            if tool == tool_name:
                return True, ""
        return False, "AGENT_DIRECT_CALL_FORBIDDEN"

    def gate5_cache_and_idempotency(self, cache_key: str) -> tuple[bool, Optional[dict]]:
        """
        闸门 5:缓存 + 幂等(同订单+同数据集+同版本只 1 次真实调用)
        G3 阶段实现完整版(Redis 分布式锁 + 负缓存)
        """
        cache_file = CACHE_DIR / f"_orchestrator_cache.json"
        if not cache_file.exists():
            return True, None
        try:
            cache = json.loads(cache_file.read_text(encoding="utf-8"))
        except Exception:
            return True, None
        if cache_key in cache:
            return False, cache[cache_key]  # 命中缓存,返数据,不调
        return True, None

    def gate6_budget(self, cost_estimate: int) -> tuple[bool, str]:
        """
        闸门 6:预算预留(调用前预留,不足即停,严令绝不允许先扣后补)
        """
        used = sum(c["cost"] for c in self.calls_log)
        if used + cost_estimate > self.budget:
            return False, "TIER_BUDGET_EXCEEDED"
        return True, ""

    def check_all_gates(self, tool_name: str, cost_estimate: int, cache_key: str) -> tuple[bool, str]:
        """
        6 道闸门依次执行(任一失败即停,严控)
        """
        # 闸门 1:鉴权
        ok, err = self.gate1_auth()
        if not ok: return False, err
        # 闸门 2:支付验签
        ok, err = self.gate2_payment()
        if not ok: return False, err
        # 闸门 3:主体锁定
        ok, err = self.gate3_subject()
        if not ok: return False, err
        # 闸门 4:白名单
        ok, err = self.gate4_tier_allowlist(tool_name)
        if not ok: return False, err
        # 闸门 5:缓存 + 幂等
        ok, cached = self.gate5_cache_and_idempotency(cache_key)
        if not ok:
            return False, "_CACHE_HIT"  # 特殊:命中缓存,上层返 cached 数据
        # 闸门 6:预算预留
        ok, err = self.gate6_budget(cost_estimate)
        if not ok: return False, err
        return True, ""

    def record_call(self, tool_name: str, cost: int, status: str, cache_hit: bool = False):
        """记录一次调用(用于预算审计)"""
        self.calls_log.append({
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "tool": tool_name,
            "cost": cost,
            "status": status,
            "cache_hit": cache_hit,
        })

    def get_summary(self) -> dict:
        """返回本次 orchestrator 会话摘要(给前端/账单)"""
        used = sum(c["cost"] for c in self.calls_log)
        return {
            "tier": self.tier,
            "tier_label": self.tier_label,
            "budget": self.budget,
            "used": used,
            "remaining": max(0, self.budget - used),
            "calls_count": len(self.calls_log),
            "calls_log": self.calls_log,
            "subject_locked": validate_subject(self.subject)[0],
        }


# ---------- 缓存目录 ----------
CACHE_DIR = runtime_data_dir()
CACHE_DIR.mkdir(parents=True, exist_ok=True)


# ---------- 顶层入口:Orchestrator 预检 ----------
def precheck(form_data: dict) -> dict:
    """
    G1/G2 阶段预检入口:6 道闸门依次校验
    返回: {ok, tier, budget, subject_locked, error_code, error_msg, summary}
    示例律师 8:37 严令:免费档真实扣费必须为 0;名称错时让用户自己改,不替他模糊匹配
    """
    tier = (form_data.get("tier") or "free").strip().lower()
    order_id = (form_data.get("order_id") or "").strip()
    orch = QueryOrchestrator(tier=tier, order_id=order_id, subject=form_data)
    # 闸门 1+2+3 依次校验(任一失败即停,error_code 取首个失败)
    ok1, err1 = orch.gate1_auth()
    if not ok1:
        return _build_result(orch, False, err1, ok1, ok1, False, False)
    ok2, err2 = orch.gate2_payment()
    if not ok2:
        return _build_result(orch, False, err2, ok1, ok2, False, False)
    ok3, err3 = orch.gate3_subject()
    # ok3 失败也算整体失败
    return _build_result(orch, ok1 and ok2 and ok3, err3, ok1, ok2, ok3, ok3)


def _build_result(orch, overall_ok, primary_err, ok1, ok2, ok3, subject_locked):
    summary = orch.get_summary()
    return {
        "ok": overall_ok,
        "tier": orch.tier,
        "tier_label": orch.tier_label,
        "budget": orch.budget,
        "subject_locked": subject_locked,
        "gate1_auth": ok1,
        "gate2_payment": ok2,
        "gate3_subject": ok3,
        "error_code": primary_err or "",
        "error_msg": ERR_CODES.get(primary_err, ""),
        "summary": summary,
    }


# 兼容旧名(老代码可能引用)
precheck_free_tier = precheck


if __name__ == "__main__":
    # 烟测:免费档 + 主体锁定 + 4 档预算
    print("=== v0.7.6 QueryOrchestrator 烟测 ===")
    # Case 1:免费档 + 完整主体 → 应 OK, budget=0
    r = precheck_free_tier({
        "tier": "free",
        "subject_type": "company",
        "full_name": "示例示例盈科集团控股集团",
        "uscc": "91440300MA5EXAMPL1",
    })
    print(f"Case 1 [free + 完整企业]: ok={r['ok']}, budget={r['budget']}, locked={r['subject_locked']}")

    # Case 2:免费档 + 简称 → 应 SUBJECT_INPUT_INVALID
    r = precheck_free_tier({
        "tier": "free",
        "subject_type": "company",
        "full_name": "示例盈科集团",  # 简称
        "uscc": "91440300MA5EXAMPL1",
    })
    print(f"Case 2 [free + 简称]: ok={r['ok']}, err={r['error_code']}")

    # Case 3:免费档 + 只填姓名 → 应 ANCHOR_REQUIRED
    r = precheck_free_tier({
        "tier": "free",
        "subject_type": "person",
        "person_name": "王五",
    })
    print(f"Case 3 [free + 只有姓名]: ok={r['ok']}, err={r['error_code']}")

    # Case 4:49 元档 + 完整主体 + 订单 → 应 OK, budget=10
    r = precheck_free_tier({
        "tier": "basic",
        "subject_type": "company",
        "full_name": "示例示例盈科集团控股集团有限公司",
        "uscc": "91440300MA5EXAMPL1",
        "order_id": "CONSULT_20260722_ABC123",
    })
    print(f"Case 4 [basic + 完整主体 + order]: ok={r['ok']}, budget={r['budget']}, err={r['error_code']}")

    # Case 5:49 元档 + 没 order_id → 应 PAYMENT_NOT_VERIFIED
    r = precheck_free_tier({
        "tier": "basic",
        "subject_type": "company",
        "full_name": "示例示例盈科集团控股集团有限公司",
        "uscc": "91440300MA5EXAMPL1",
    })
    print(f"Case 5 [basic + 无 order_id]: ok={r['ok']}, err={r['error_code']}")

    # Case 6:99 元档 → budget=35
    r = precheck_free_tier({
        "tier": "pro",
        "subject_type": "company",
        "full_name": "示例示例盈科集团控股集团有限公司",
        "uscc": "91440300MA5EXAMPL1",
        "order_id": "CONSULT_20260722_XYZ",
    })
    print(f"Case 6 [pro + 完整]: ok={r['ok']}, budget={r['budget']}")
