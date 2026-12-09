# -*- coding: utf-8 -*-
"""
v0.7.1 成本闸门 — 防止 ddos 烧光积分/被 PII 泄露
设计原则(示例律师 23:55 严令):
  1. 身份证号本地解析: 0 积分,但 防 PII 泄露 — IP 限流 60s/10 次
  2. 完整查(原"试探"): 1 积分起步,IP+日双重限流 — 1 天/IP 3 次免费,超限要求 ¥9.9 凭证
  3. 9.9 元咨询凭证: 生成不烧钱,但 防刷 — IP 限流 1 天 5 次
  4. 真 MCP 调取前必查 token 余额,不够直接拒
"""
import json
import ipaddress
import os
import time
from collections import defaultdict
from datetime import datetime, timezone, timedelta
from pathlib import Path
from runtime_paths import runtime_path
from threading import Lock
from typing import Optional

# ---------- 配置 ----------
RATE_FILE = runtime_path("_rate_limit.json")
RATE_FILE.parent.mkdir(parents=True, exist_ok=True)

# 身份证解析: 1 个 IP 60 秒 10 次(纯本地 0 积分, 防 PII 泄露)
ID_LIMIT_PER_MIN = 10
# 完整查(原"试探"): 1 个 IP 1 天 3 次免费, 超限要求 ¥9.9 凭证
TRIAL_LIMIT_PER_DAY = 3
# 9.9 元凭证生成: 1 个 IP 1 天 5 次(防刷)
CONSULT_LIMIT_PER_DAY = 5
# 鲸海数据 REST(0.05 元/次): 1 个 IP 1 天 10 次(Codex 漏点 L1,防 ddos 烧钱)
JH_QUERY_LIMIT_PER_DAY = 10
# 内部白名单(示例律师 + 团队,Codex 漏点 L4):INTERNAL_USER=1 时所有闸门不拦截
INTERNAL_USER = os.environ.get("INTERNAL_USER", "").strip() in ("1", "true", "yes", "on")

# ---------- 状态文件 ----------
_state_lock = Lock()
_state_cache = {"buckets": {}, "day_counters": {}, "last_flush": 0.0}

def _now_ts() -> float:
    return time.time()

def _today_key() -> str:
    """返回 UTC 当天的 YYYY-MM-DD"""
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")

# ---------- 纯内存 state(关键路径不能节流) ----------
_mem_state = {"buckets": {}, "day_counters": {}}

def _load_state() -> dict:
    """读内存 state(权威)"""
    return _mem_state

def _save_state(state: dict) -> None:
    """内存已 in-place,这里只做落盘(节流)"""
    with _state_lock:
        ts = _now_ts()
        if ts - _state_cache["last_flush"] < 5:
            return
        _state_cache["last_flush"] = ts
    try:
        RATE_FILE.write_text(json.dumps(_mem_state, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass

# ---------- 滑动窗口限流(按 IP, 60s) ----------
def check_sliding_window(ip: str, key_prefix: str, max_count: int, window_sec: int = 60) -> tuple[bool, int]:
    """
    返回 (allowed, remaining)
    allowed: True=允许, False=超限
    remaining: 本窗口还剩几次
    """
    state = _load_state()
    buckets = state.setdefault("buckets", {})
    bucket_key = f"{key_prefix}:{ip}"
    now = _now_ts()
    # 取当前窗口
    bucket = list(buckets.get(bucket_key, []))  # 复制避免引用问题
    # 过滤出窗口内的
    bucket = [t for t in bucket if now - t < window_sec]
    if len(bucket) >= max_count:
        buckets[bucket_key] = bucket
        return False, 0
    bucket.append(now)
    buckets[bucket_key] = bucket
    _save_state(state)
    return True, max_count - len(bucket)

# ---------- 按日计数限流(按 IP) ----------
def check_daily_counter(ip: str, key_prefix: str, max_per_day: int) -> tuple[bool, int]:
    """
    返回 (allowed, remaining_today)
    remaining_today: 今日还剩几次
    内部白名单(Codex 漏点 L4):INTERNAL_USER=1 时,所有闸门直接放行
    """
    # 内部白名单: 示例律师 + 团队(Codex 漏点 L4:防止 P2/P3 案件烧光成本)
    if INTERNAL_USER:
        return True, 999  # 内部用户不限制,不计成本
    state = _load_state()
    counters = state.setdefault("day_counters", {})
    today = _today_key()
    counter_key = f"{key_prefix}:{ip}:{today}"
    current = counters.get(counter_key, 0)
    if current >= max_per_day:
        return False, 0
    # 通过(立即更新内存,落盘节流)
    counters[counter_key] = current + 1
    _save_state(state)
    return True, max_per_day - current - 1

def refund_daily_counter(ip: str, key_prefix: str) -> None:
    """当一次完整查失败时,退掉那次计数(让用户不白扣)"""
    state = _load_state()
    counters = state.setdefault("day_counters", {})
    today = _today_key()
    counter_key = f"{key_prefix}:{ip}:{today}"
    current = counters.get(counter_key, 0)
    if current > 0:
        counters[counter_key] = current - 1
        state["day_counters"] = counters
        _save_state(state)

# ---------- IP 提取 ----------
def get_real_ip(request) -> str:
    """从 FastAPI Request 取真实 IP，优先采用 Cloudflare 注入的来源地址。"""
    candidates = [
        request.headers.get("cf-connecting-ip"),
        (request.headers.get("x-forwarded-for") or "").split(",", 1)[0],
        request.headers.get("x-real-ip"),
        request.client.host if request.client and request.client.host else None,
    ]
    for candidate in candidates:
        value = str(candidate or "").strip()
        if not value:
            continue
        try:
            return str(ipaddress.ip_address(value))
        except ValueError:
            continue
    return "0.0.0.0"

# ---------- 状态查询(只读) ----------
def get_usage_stats(ip: str) -> dict:
    """返回当前 IP 的额度状态(给前端展示)"""
    state = _load_state()
    today = _today_key()
    counters = state.get("day_counters", {})
    return {
        "ip": ip,
        "trial_used_today": counters.get(f"trial:{ip}:{today}", 0),
        "trial_remaining_today": max(0, TRIAL_LIMIT_PER_DAY - counters.get(f"trial:{ip}:{today}", 0)),
        "consult_used_today": counters.get(f"consult:{ip}:{today}", 0),
        "consult_remaining_today": max(0, CONSULT_LIMIT_PER_DAY - counters.get(f"consult:{ip}:{today}", 0)),
        "trial_limit": TRIAL_LIMIT_PER_DAY,
        "consult_limit": CONSULT_LIMIT_PER_DAY,
        "id_per_minute_limit": ID_LIMIT_PER_MIN,
    }

# ---------- 每日清理过期计数 ----------
def cleanup_expired() -> int:
    """清理 7 天前的日计数 + 1 小时前的滑动窗口"""
    state = _load_state()
    today = datetime.now(timezone.utc).date()
    cleaned = 0
    # 清理日计数
    new_counters = {}
    for k, v in state.get("day_counters", {}).items():
        if ":v6:" in k or ":trial:" in k or ":consult:" in k or k.startswith("name-free:") or k.startswith("free-check:"):
            date_str = k.rsplit(":", 1)[-1]
            try:
                d = datetime.strptime(date_str, "%Y-%m-%d").date()
                if (today - d).days < 7:
                    new_counters[k] = v
                else:
                    cleaned += 1
            except Exception:
                pass
    state["day_counters"] = new_counters
    # 清理滑动窗口
    now = _now_ts()
    new_buckets = {}
    for k, arr in state.get("buckets", {}).items():
        new_arr = [t for t in arr if now - t < 3600]
        if new_arr:
            new_buckets[k] = new_arr
        else:
            cleaned += 1
    state["buckets"] = new_buckets
    if cleaned:
        _save_state(state)
    return cleaned
