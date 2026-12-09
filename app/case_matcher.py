# -*- coding: utf-8 -*-
"""v0.9.0 类案匹配模块 — 从 case_library.json(317 条真实案例库)规则匹配 top N

匹配规则(全部写在明处,可审计):
- 同省份(广东)                                   +3 分
- 案件类型=终结本次执行程序 且本案有终本记录       +2 分
- 案件类型=拒执罪 且本案拒执矩阵有触发项          +2 分
- 案件类型=追加当事人 且本案有股东未足额实缴       +2 分
- 评级为最高人民法院指导/审理                     +1 分
按得分降序,得分相同按评级星级降序、判决日期降序,取 top N。

铁律:类案只能来自 case_library.json,不编造案号。
"""
from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any, Optional

DATA_DIR = Path(__file__).resolve().parent / "data"


@lru_cache(maxsize=1)
def load_case_library() -> list[dict]:
    path = DATA_DIR / "case_library.json"
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return []
    cases = data.get("cases", [])
    return cases if isinstance(cases, list) else []


# ── v1.0.0 R4:章节 MD 结构化详情(核心情形/裁判要旨/律师可借鉴点) ──
@lru_cache(maxsize=1)
def load_case_details() -> list[dict]:
    path = DATA_DIR / "case_details.json"
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return []
    details = data.get("details", [])
    return details if isinstance(details, list) else []


def norm_case_title(title: str) -> str:
    """归一化:去 无案号_ 前缀、下划线、空白、全角冒号 → 包含匹配键"""
    t = str(title or "")
    t = re.sub(r"^无案号[_\-]?", "", t)
    t = t.lstrip("_")
    t = re.sub(r"[_\s　]+", "", t)
    return t.replace("：", ":")


def clean_case_title(title: str) -> str:
    """展示用清洗:去 无案号_ 前缀与下划线,保留可读标题"""
    t = re.sub(r"^无案号[_\-]?", "", str(title or ""))
    t = t.lstrip("_")
    return re.sub(r"[_]+", " ", t).strip()


def find_case_detail(title: str) -> Optional[dict]:
    """按标题归一化包含匹配章节详情;无命中返回 None"""
    key = norm_case_title(title)
    if not key:
        return None
    for d in load_case_details():
        dk = d.get("norm_key", "")
        if dk and (key in dk or dk in key):
            return d
    return None


def _stars(rating: str) -> int:
    return rating.count("★")


def _exec_records(snap: Optional[dict]) -> list[dict]:
    """两快照字段名不同:示例盈科集团 execution_records / 幸运印花 executive_records"""
    if not snap:
        return []
    recs = snap.get("execution_records") or snap.get("executive_records") or []
    return recs if isinstance(recs, list) else []


def has_terminal_record(snap: Optional[dict]) -> bool:
    """本案是否存在终本记录"""
    return any("终本" in str(r.get("status", "")) for r in _exec_records(snap))


def _parse_wan(text: Any) -> Optional[float]:
    """从 '170万元' / '60万元' 解析万元数;无法解析返回 None"""
    if text is None:
        return None
    m = re.search(r"([\d.]+)\s*万", str(text))
    if not m:
        return None
    try:
        return float(m.group(1))
    except ValueError:
        return None


def find_unpaid_shareholders(snap: Optional[dict]) -> list[dict]:
    """股东认缴>实缴的追责线索(认缴/实缴均为快照原值,差额由解析得出)"""
    out = []
    if not snap:
        return out
    for s in snap.get("shareholders", []) or []:
        sub = _parse_wan(s.get("subscribed"))
        paid = _parse_wan(s.get("paid_in"))
        if sub is not None and paid is not None and sub > paid:
            out.append({
                "name": s.get("name", ""),
                "holding": s.get("holding", ""),
                "subscribed": s.get("subscribed", ""),
                "paid_in": s.get("paid_in", ""),
                "gap_wan": round(sub - paid, 4),
                "source_ref": s.get("source_ref", ""),
            })
    return out


def crime_matrix_triggered(crime_matrix: list[dict]) -> bool:
    """拒执矩阵是否有触发项:signal 含'重点'或 hits 解析 >=1(兼容 '2/4' 与 int)"""
    for c in crime_matrix or []:
        signal = str(c.get("signal", ""))
        if "重点" in signal:
            return True
        hits = c.get("hits", 0)
        if isinstance(hits, int) and hits >= 1:
            return True
        m = re.match(r"(\d+)", str(hits))
        if m and int(m.group(1)) >= 1 and "暂不" not in signal:
            return True
    return False


def match_cases(snap: Optional[dict], crime_matrix: list[dict], top_n: int = 8) -> list[dict]:
    """按规则从案例库匹配 top N 条类案,每条附 match_score 与 match_reasons"""
    library = load_case_library()
    if not library or top_n <= 0:
        return []

    terminal = has_terminal_record(snap)
    crime_hit = crime_matrix_triggered(crime_matrix)
    unpaid = bool(find_unpaid_shareholders(snap))

    scored = []
    for c in library:
        score = 0
        reasons = []
        if c.get("province") == "广东":
            score += 3
            reasons.append("同省份(广东)+3")
        ctype = c.get("case_type", "")
        if ctype == "终结本次执行程序" and terminal:
            score += 2
            reasons.append("本案有终本记录,类案同类型+2")
        if ctype == "拒执罪" and crime_hit:
            score += 2
            reasons.append("本案拒执方向有触发项+2")
        if ctype == "追加当事人" and unpaid:
            score += 2
            reasons.append("本案有股东未足额实缴,追加路径相关+2")
        if "最高人民法院" in c.get("rating", ""):
            score += 1
            reasons.append("最高人民法院评级+1")
        # v1.0.0 R4:标杆案例集有全文详情(核心情形/裁判要旨)的类案优先,提升参考性
        detail = find_case_detail(c.get("title", ""))
        if detail:
            score += 2
            reasons.append("标杆案例集全文详情+2")
        if score > 0:
            scored.append((score, _stars(c.get("rating", "")), c.get("judgment_date", ""), c, reasons, detail))

    scored.sort(key=lambda t: (t[0], t[1], t[2]), reverse=True)
    out = []
    for score, _st, _dt, c, reasons, detail in scored[:top_n]:
        item = dict(c)
        item["match_score"] = score
        item["match_reasons"] = reasons
        # v1.0.0 R4:展示标题清洗 + 章节详情挂载(核心情形/裁判要旨/律师可借鉴点)
        item["display_title"] = clean_case_title(c.get("title", ""))
        if detail:
            item["detail"] = {
                "core_situation": detail.get("core_situation", ""),
                "holding": detail.get("holding", ""),
                "lawyer_points": detail.get("lawyer_points", ""),
                "source": f"标杆案例集 · {detail.get('chapter', '')}",
            }
        out.append(item)
    return out
