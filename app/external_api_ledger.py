# -*- coding: utf-8 -*-
"""执行宝外部 API 统一成本台账。

铁律：所有真实、失败、缓存、跳过调用都追加记录；原记录不可修改。
供应商账单核对或人工纠错只能新增 adjustment 行，保留完整审计链。
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from runtime_paths import runtime_path
from typing import Optional

DB_PATH = runtime_path("external_api_ledger.db")
DB_PATH.parent.mkdir(parents=True, exist_ok=True)
_LOCK = threading.RLock()


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(str(DB_PATH), timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=FULL")
    return conn


@contextmanager
def _managed_connection():
    conn = _connect()
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def init_ledger() -> None:
    with _LOCK, _managed_connection() as conn:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS external_api_calls (
            ledger_id TEXT PRIMARY KEY,
            event_type TEXT NOT NULL DEFAULT 'call',
            original_ledger_id TEXT,
            created_at TEXT NOT NULL,
            provider TEXT NOT NULL,
            endpoint TEXT NOT NULL,
            tool TEXT NOT NULL,
            http_method TEXT NOT NULL DEFAULT '',
            request_hash TEXT NOT NULL DEFAULT '',
            subject_hash TEXT NOT NULL DEFAULT '',
            idempotency_key TEXT NOT NULL DEFAULT '',
            order_id TEXT NOT NULL DEFAULT '',
            case_id TEXT NOT NULL DEFAULT '',
            operator TEXT NOT NULL DEFAULT 'system',
            environment TEXT NOT NULL DEFAULT 'unknown',
            status TEXT NOT NULL,
            http_status INTEGER,
            cached INTEGER NOT NULL DEFAULT 0,
            estimated_points REAL NOT NULL DEFAULT 0,
            actual_points REAL,
            estimated_cny REAL NOT NULL DEFAULT 0,
            actual_cny REAL,
            request_id TEXT NOT NULL DEFAULT '',
            duration_ms INTEGER,
            error_code TEXT NOT NULL DEFAULT '',
            error_message TEXT NOT NULL DEFAULT '',
            supplier_bill_ref TEXT NOT NULL DEFAULT '',
            reconciliation_status TEXT NOT NULL DEFAULT 'unreconciled',
            correction_reason TEXT NOT NULL DEFAULT '',
            metadata_json TEXT NOT NULL DEFAULT '{}'
        );
        CREATE INDEX IF NOT EXISTS idx_api_calls_created ON external_api_calls(created_at);
        CREATE INDEX IF NOT EXISTS idx_api_calls_provider ON external_api_calls(provider, tool);
        CREATE INDEX IF NOT EXISTS idx_api_calls_order ON external_api_calls(order_id);
        CREATE INDEX IF NOT EXISTS idx_api_calls_reconcile ON external_api_calls(reconciliation_status);
        """)


def stable_hash(value: str) -> str:
    if not value:
        return ""
    return hashlib.sha256(value.strip().encode("utf-8")).hexdigest()


def append_call(
    *, provider: str, endpoint: str, tool: str, status: str,
    estimated_points: float = 0, actual_points: Optional[float] = None,
    estimated_cny: float = 0, actual_cny: Optional[float] = None,
    cached: bool = False, http_status: Optional[int] = None,
    request_id: str = "", duration_ms: Optional[int] = None,
    request_hash: str = "", subject_hash: str = "", idempotency_key: str = "",
    order_id: str = "", case_id: str = "", operator: str = "system",
    environment: str = "unknown", http_method: str = "",
    error_code: str = "", error_message: str = "", metadata: Optional[dict] = None,
) -> str:
    init_ledger()
    ledger_id = "API_" + uuid.uuid4().hex
    row = (
        ledger_id, "call", None, time.strftime("%Y-%m-%dT%H:%M:%S%z"), provider,
        endpoint, tool, http_method, request_hash, subject_hash, idempotency_key,
        order_id, case_id, operator, environment, status, http_status, int(cached),
        float(estimated_points or 0), actual_points, float(estimated_cny or 0), actual_cny,
        request_id, duration_ms, error_code, (error_message or "")[:500], "",
        "reconciled" if actual_points is not None or actual_cny is not None else "unreconciled",
        "", json.dumps(metadata or {}, ensure_ascii=False, sort_keys=True),
    )
    with _LOCK, _managed_connection() as conn:
        conn.execute("""INSERT INTO external_api_calls VALUES
        (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", row)
    return ledger_id


def append_adjustment(original_ledger_id: str, *, actual_points: Optional[float],
                      actual_cny: Optional[float], reason: str, operator: str,
                      supplier_bill_ref: str = "") -> str:
    if not reason.strip() or not operator.strip():
        raise ValueError("冲正必须填写原因和操作人")
    init_ledger()
    with _LOCK, _managed_connection() as conn:
        original = conn.execute(
            "SELECT * FROM external_api_calls WHERE ledger_id=? AND event_type='call'",
            (original_ledger_id,),
        ).fetchone()
        if not original:
            raise KeyError("原始台账记录不存在")
        ledger_id = "ADJ_" + uuid.uuid4().hex
        row = (
            ledger_id, "adjustment", original_ledger_id, time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            original["provider"], original["endpoint"], original["tool"], "", "", "", "",
            original["order_id"], original["case_id"], operator, original["environment"],
            "adjusted", None, 0, 0.0, actual_points, 0.0, actual_cny, "", None, "", "",
            supplier_bill_ref, "reconciled", reason.strip(), "{}",
        )
        conn.execute("INSERT INTO external_api_calls VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", row)
    return ledger_id


def list_rows(limit: int = 100, offset: int = 0, provider: str = "",
              reconciliation_status: str = "") -> list[dict]:
    init_ledger()
    where, args = [], []
    if provider:
        where.append("provider=?"); args.append(provider)
    if reconciliation_status:
        where.append("reconciliation_status=?"); args.append(reconciliation_status)
    sql = "SELECT * FROM external_api_calls"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY created_at DESC, ledger_id DESC LIMIT ? OFFSET ?"
    args.extend([min(max(limit, 1), 5000), max(offset, 0)])
    with _managed_connection() as conn:
        rows = [dict(r) for r in conn.execute(sql, args).fetchall()]
        for row in rows:
            if row["event_type"] == "call":
                adj = conn.execute("""SELECT actual_points,actual_cny,supplier_bill_ref,created_at
                  FROM external_api_calls WHERE event_type='adjustment' AND original_ledger_id=?
                  ORDER BY created_at DESC, rowid DESC LIMIT 1""", (row["ledger_id"],)).fetchone()
                if adj:
                    row["effective_actual_points"] = adj["actual_points"]
                    row["effective_actual_cny"] = adj["actual_cny"]
                    row["effective_supplier_bill_ref"] = adj["supplier_bill_ref"]
                    row["effective_reconciliation_status"] = "reconciled"
                else:
                    row["effective_actual_points"] = row["actual_points"]
                    row["effective_actual_cny"] = row["actual_cny"]
                    row["effective_supplier_bill_ref"] = row["supplier_bill_ref"]
                    row["effective_reconciliation_status"] = row["reconciliation_status"]
        return rows


def summary() -> dict:
    init_ledger()
    with _managed_connection() as conn:
        row = conn.execute("""WITH calls AS (
          SELECT * FROM external_api_calls WHERE event_type='call'
        ), latest AS (
          SELECT a.* FROM external_api_calls a WHERE a.event_type='adjustment' AND a.rowid=(
            SELECT b.rowid FROM external_api_calls b WHERE b.event_type='adjustment'
            AND b.original_ledger_id=a.original_ledger_id ORDER BY b.created_at DESC,b.rowid DESC LIMIT 1)
        ) SELECT (SELECT COUNT(*) FROM external_api_calls) calls,
          SUM(c.estimated_points) estimated_points,
          SUM(COALESCE(l.actual_points,c.actual_points,0)) reconciled_points,
          SUM(c.cached) cache_hits,
          SUM(CASE WHEN l.ledger_id IS NULL AND c.actual_points IS NULL THEN 1 ELSE 0 END) unreconciled
          FROM calls c LEFT JOIN latest l ON l.original_ledger_id=c.ledger_id""").fetchone()
        by_provider = [dict(r) for r in conn.execute("""SELECT provider, tool, COUNT(*) calls,
          SUM(estimated_points) estimated_points FROM external_api_calls
          WHERE event_type='call' GROUP BY provider,tool ORDER BY estimated_points DESC""").fetchall()]
    return {**dict(row), "by_provider_tool": by_provider}


def export_csv(provider: str = "", reconciliation_status: str = "") -> str:
    rows = list_rows(5000, 0, provider, reconciliation_status)
    output = io.StringIO()
    if not rows:
        return ""
    writer = csv.DictWriter(output, fieldnames=list(rows[0].keys()), extrasaction="ignore")
    writer.writeheader(); writer.writerows(rows)
    return "\ufeff" + output.getvalue()


def reconcile_qcc_csv(content: bytes, filename: str, operator: str) -> dict:
    """导入企查查消耗明细，按工具+主体哈希+时间邻近自动核销；不确定行留待人工。"""
    import csv as csv_module
    decoded = content.decode("gb18030", errors="replace")
    source_rows = list(csv_module.DictReader(decoded.splitlines()))
    candidates = [r for r in list_rows(5000, 0, "qcc", "") if r["event_type"] == "call"
                  and r.get("effective_reconciliation_status") != "reconciled"]
    matched, unmatched, skipped = [], [], []
    for idx, row in enumerate(source_rows, start=2):
        tool = (row.get("MCP Tool") or "").strip()
        cost_raw = (row.get("实际消耗积分") or "").strip()
        date_raw = (row.get("调用日期") or "").strip()
        params_raw = row.get("请求参数") or ""
        if not tool or cost_raw == "":
            skipped.append(idx); continue
        try:
            cost = float(cost_raw)
        except ValueError:
            skipped.append(idx); continue
        subject = ""
        try:
            params = json.loads(params_raw)
            subject = str(params.get("searchKey") or params.get("companyName") or "")
        except Exception:
            pass
        subject_digest = stable_hash(subject)
        try:
            supplier_dt = datetime.strptime(date_raw, "%Y/%m/%d %H:%M")
        except ValueError:
            supplier_dt = None
        pool = [c for c in candidates if c["tool"] == tool and
                (not subject_digest or not c["subject_hash"] or c["subject_hash"] == subject_digest)]
        if supplier_dt:
            def distance(c):
                try:
                    local = datetime.strptime(c["created_at"][:19], "%Y-%m-%dT%H:%M:%S")
                    return abs((local - supplier_dt).total_seconds())
                except Exception:
                    return 10**12
            pool.sort(key=distance)
            pool = [c for c in pool if distance(c) <= 180]
        if len(pool) != 1:
            unmatched.append({"row": idx, "tool": tool, "reason": "no_unique_ledger_match"})
            continue
        call = pool[0]
        ref = f"{filename}:row{idx}"
        adjustment_id = append_adjustment(call["ledger_id"], actual_points=cost, actual_cny=None,
                                          reason="企查查消耗明细自动核销", operator=operator,
                                          supplier_bill_ref=ref)
        matched.append({"row": idx, "ledger_id": call["ledger_id"], "adjustment_id": adjustment_id,
                        "actual_points": cost})
        candidates.remove(call)
    return {"source_rows": len(source_rows), "matched": matched, "unmatched": unmatched, "skipped": skipped}


init_ledger()
