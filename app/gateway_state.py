"""Durable, transactional provider-gateway claims and budget accounting."""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from runtime_paths import runtime_path


_SCHEMA_LOCK = threading.Lock()
_INITIALIZED_PATHS: set[str] = set()


def _db_path() -> Path:
    configured = os.environ.get("ZHXB_GATEWAY_STATE_DB", "").strip()
    return Path(configured) if configured else runtime_path("provider_gateway_state.db")


@contextmanager
def _connect():
    path = _db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout=30000")
        resolved = str(path.resolve())
        with _SCHEMA_LOCK:
            if resolved not in _INITIALIZED_PATHS:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA synchronous=FULL")
                conn.executescript("""
                CREATE TABLE IF NOT EXISTS gateway_claims (
                    idempotency_key TEXT PRIMARY KEY,
                    authorization_reference TEXT NOT NULL,
                    order_id TEXT NOT NULL DEFAULT '',
                    case_id TEXT NOT NULL DEFAULT '',
                    plan TEXT NOT NULL,
                    budget_day TEXT NOT NULL,
                    status TEXT NOT NULL,
                    reserved_points INTEGER NOT NULL DEFAULT 0,
                    actual_points INTEGER,
                    result_json TEXT,
                    error_code TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_gateway_budget
                  ON gateway_claims(authorization_reference, budget_day, status);
                CREATE TABLE IF NOT EXISTS gateway_events (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    idempotency_key TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    points INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    metadata_json TEXT NOT NULL DEFAULT '{}'
                );
                """)
                _INITIALIZED_PATHS.add(resolved)
        yield conn
    finally:
        conn.close()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def claim_gateway(
    *,
    idempotency_key: str,
    authorization_reference: str,
    order_id: str,
    case_id: str,
    plan: str,
    cost: int,
    budget: int,
) -> dict:
    """Atomically claim a request and reserve its maximum supplier cost."""
    now = _now()
    today = datetime.now(timezone.utc).date().isoformat()
    with _connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        existing = conn.execute(
            "SELECT * FROM gateway_claims WHERE idempotency_key=?",
            (idempotency_key,),
        ).fetchone()
        if existing:
            status = existing["status"]
            if status == "completed" and existing["result_json"]:
                conn.commit()
                return {"action": "reused", "result": json.loads(existing["result_json"])}
            if status == "completed":
                conn.commit()
                return {"action": "completed", "status": status}
            if status in {"reserved", "inflight", "failed_billed", "uncertain"}:
                conn.commit()
                return {"action": "uncertain", "status": status}
            if status == "budget_denied":
                conn.commit()
                return {"action": "denied"}

        used = conn.execute("""
            SELECT COALESCE(SUM(
                CASE
                    WHEN status IN ('reserved','inflight','uncertain') THEN reserved_points
                    WHEN status IN ('completed','failed_billed') THEN COALESCE(actual_points,reserved_points)
                    ELSE 0
                END
            ),0) AS used
            FROM gateway_claims
            WHERE authorization_reference=? AND budget_day=?
        """, (authorization_reference, today)).fetchone()["used"]
        if int(used) + int(cost) > int(budget):
            conn.execute("""
                INSERT INTO gateway_claims (
                    idempotency_key,authorization_reference,order_id,case_id,plan,budget_day,
                    status,reserved_points,actual_points,result_json,error_code,created_at,updated_at
                ) VALUES (?,?,?,?,?,?, 'budget_denied',0,0,NULL,'TIER_BUDGET_EXCEEDED',?,?)
                ON CONFLICT(idempotency_key) DO UPDATE SET
                    status='budget_denied', reserved_points=0, actual_points=0,
                    error_code='TIER_BUDGET_EXCEEDED', updated_at=excluded.updated_at
            """, (
                idempotency_key, authorization_reference, order_id, case_id, plan, today, now, now,
            ))
            conn.commit()
            return {"action": "denied", "used": int(used)}

        conn.execute("""
            INSERT INTO gateway_claims (
                idempotency_key,authorization_reference,order_id,case_id,plan,budget_day,
                status,reserved_points,actual_points,result_json,error_code,created_at,updated_at
            ) VALUES (?,?,?,?,?,?, 'reserved',?,NULL,NULL,'',?,?)
            ON CONFLICT(idempotency_key) DO UPDATE SET
                status='reserved', reserved_points=excluded.reserved_points, actual_points=NULL,
                result_json=NULL, error_code='', updated_at=excluded.updated_at
        """, (
            idempotency_key, authorization_reference, order_id, case_id, plan, today,
            int(cost), now, now,
        ))
        conn.commit()
    return {"action": "execute", "used": int(used), "reserved": int(cost)}


def mark_gateway_inflight(idempotency_key: str) -> None:
    with _connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        changed = conn.execute(
            "UPDATE gateway_claims SET status='inflight',updated_at=? "
            "WHERE idempotency_key=? AND status='reserved'",
            (_now(), idempotency_key),
        ).rowcount
        if changed != 1:
            conn.rollback()
            raise RuntimeError("gateway claim is not reserved")
        conn.commit()


def finalize_gateway(
    idempotency_key: str,
    *,
    ok: bool,
    actual_points: int,
    result: Optional[dict],
    error_code: str = "",
) -> None:
    status = "completed" if ok else ("failed_billed" if actual_points > 0 else "failed_released")
    result_json = json.dumps(result, ensure_ascii=False, sort_keys=True) if ok and result else None
    with _connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        changed = conn.execute("""
            UPDATE gateway_claims
            SET status=?,actual_points=?,result_json=?,error_code=?,updated_at=?
            WHERE idempotency_key=? AND status IN ('reserved','inflight')
        """, (
            status, int(actual_points), result_json, error_code or "", _now(), idempotency_key,
        )).rowcount
        if changed != 1:
            conn.rollback()
            raise RuntimeError("gateway claim cannot be finalized")
        conn.commit()


def record_gateway_event(
    idempotency_key: str, event_type: str, *, points: int = 0, metadata: Optional[dict] = None
) -> None:
    with _connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT INTO gateway_events(idempotency_key,event_type,points,created_at,metadata_json) "
            "VALUES(?,?,?,?,?)",
            (
                idempotency_key, event_type, int(points), time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                json.dumps(metadata or {}, ensure_ascii=False, sort_keys=True),
            ),
        )
        conn.commit()
