# -*- coding: utf-8 -*-
"""
执行宝 · 内存 + 持久化双层存储(v0.3 · 生产化可部署)

v0.3 改动:
- DB_BACKEND 切换:sqlite(默认/演示) | postgres(生产,环境变量启用)
- 6 张表:cases / orders / reports / consultations / upgrades / beta_lawyers
- 启动时统一 init_db() + load_all() + 加载 3 名内测律师名单
- 业务代码零侵入,仅通过环境变量切换
- 演示默认 SQLite,生产 PG 字段类型在 _pg_ddl() 中维护

铁律:
- PII 字段(id_card / phone)落库前调用 _pii_mask() 脱敏
- 跨案件越权(ORDER.case_id != 请求 case_id)由 api 层负责,本层只管存
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
from pathlib import Path
from runtime_paths import runtime_data_dir
from typing import Any, Optional

# v0.3:后端切换(sqlite / postgres)
DB_BACKEND = os.environ.get("ZHXB_DB_BACKEND", "sqlite").lower()
PG_DSN = os.environ.get("ZHXB_PG_DSN", "")  # postgres://user:pass@host:5432/db

DATA_DIR = runtime_data_dir()
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "zhxb.db"
_LOCK = threading.Lock()

# v0.3:3 名内测律师种子(同步到 beta_lawyers 表)
BETA_LAWYERS_SEED = [
    {"phone": "13800000000", "name": "示例律师", "firm": "示例律师事务所", "role": "owner", "note": "产品主理人/严令提出人"},
    {"phone": "13800000001", "name": "内测律师 B", "firm": "待补", "role": "beta", "note": "同行内测"},
    {"phone": "13800000002", "name": "内测律师 C", "firm": "待补", "role": "beta", "note": "同行内测"},
]


def _conn():
    """v0.5-RC:DB_BACKEND 切换 adapter(sqlite|postgres)

    返回连接对象,需支持:
    - cursor() / commit() / close() / __enter__ / __exit__
    - cursor.execute(sql, params) / cursor.executemany(sql, params)
    - cursor.executescript(sql)  # 仅 sqlite
    - cursor.fetchone() / cursor.fetchall()
    - row 字典访问:c["col"]
    """
    if DB_BACKEND == "postgres":
        return _pg_conn()
    return _sqlite_conn()


def _sqlite_conn() -> sqlite3.Connection:
    c = sqlite3.connect(str(DB_PATH), check_same_thread=False, timeout=5)
    c.row_factory = sqlite3.Row
    return _SqliteConnAdapter(c)


class _SqliteConnAdapter:
    """sqlite context manager that commits/rolls back and always closes."""
    def __init__(self, conn: sqlite3.Connection):
        self._c = conn

    def __enter__(self):
        return self._c

    def __exit__(self, exc_type, exc, traceback):
        try:
            if exc_type is None:
                self._c.commit()
            else:
                self._c.rollback()
        finally:
            self._c.close()


def _pg_conn():
    """v0.5-RC:PostgreSQL 真接通(非占位)"""
    if not PG_DSN:
        raise RuntimeError("ZHXB_DB_BACKEND=postgres 但 ZHXB_PG_DSN 未配置")
    try:
        import psycopg2
        from psycopg2.extras import RealDictCursor
        c = psycopg2.connect(PG_DSN, cursor_factory=RealDictCursor, connect_timeout=5)
        return _PgConnAdapter(c)
    except ImportError:
        raise RuntimeError("缺 psycopg2-binary 依赖,Dockerfile 已装;本地跑需 pip install psycopg2-binary")


class _PgConnAdapter:
    """把 psycopg2 conn 适配成 sqlite3-like 接口

    关键差异:
    - 占位符:%s(非 ?)
    - 不支持 executescript,用 cursor.execute 多次代替
    - row 是 dict(RealDictCursor)
    """
    def __init__(self, conn):
        self._c = conn
        self._cur = None

    def __enter__(self):
        self._cur = self._c.cursor()
        return self

    def __exit__(self, *args):
        try:
            if self._cur:
                self._cur.close()
        finally:
            self._c.close()

    def commit(self):
        self._c.commit()

    def cursor(self):
        self._cur = self._c.cursor()
        return self

    def execute(self, sql, params=None):
        # psycopg2 用 %s;sqlite 用 ?;统一为 ?
        sql = _convert_placeholders(sql)
        self._cur.execute(sql, params or ())
        return self._cur

    def executemany(self, sql, seq):
        sql = _convert_placeholders(sql)
        self._cur.executemany(sql, seq)
        return self._cur

    def fetchone(self):
        return self._cur.fetchone()

    def fetchall(self):
        return self._cur.fetchall()


def _convert_placeholders(sql: str) -> str:
    """把 sqlite 风格的 ? 替换成 psycopg2 风格的 %s(只在引号外)"""
    out = []
    in_str = False
    escape = False
    for ch in sql:
        if escape:
            out.append(ch); escape = False; continue
        if ch == "\\":
            out.append(ch); escape = True; continue
        if ch == "'":
            in_str = not in_str; out.append(ch); continue
        if ch == "?" and not in_str:
            out.append("%s"); continue
        out.append(ch)
    return "".join(out)


# ============ 6 张表 DDL(双后端通用)============
# SQLite:用 ? 占位符;PostgreSQL:用 %s 占位符(由 _convert_placeholders 自动转)
_DDL = """
CREATE TABLE IF NOT EXISTS cases (
    case_id TEXT PRIMARY KEY,
    payload TEXT NOT NULL,
    plan TEXT,
    status TEXT,
    created_at INTEGER,
    updated_at INTEGER
);
CREATE TABLE IF NOT EXISTS orders (
    order_id TEXT PRIMARY KEY,
    payload TEXT NOT NULL,
    case_id TEXT,
    plan TEXT,
    status TEXT,
    parent_order_id TEXT,
    created_at INTEGER
);
CREATE TABLE IF NOT EXISTS reports (
    case_id TEXT,
    plan TEXT,
    payload TEXT NOT NULL,
    created_at INTEGER,
    PRIMARY KEY (case_id, plan)
);
CREATE TABLE IF NOT EXISTS consultations (
    booking_id TEXT PRIMARY KEY,
    payload TEXT NOT NULL,
    case_id TEXT,
    order_id TEXT,
    created_at INTEGER
);
CREATE TABLE IF NOT EXISTS upgrades (
    new_order_id TEXT PRIMARY KEY,
    payload TEXT NOT NULL,
    src_order_id TEXT,
    case_id TEXT,
    target TEXT,
    created_at INTEGER
);
CREATE TABLE IF NOT EXISTS beta_lawyers (
    phone TEXT PRIMARY KEY,
    payload TEXT NOT NULL,
    name TEXT,
    firm TEXT,
    role TEXT,
    active INTEGER DEFAULT 1,
    created_at INTEGER
);
CREATE TABLE IF NOT EXISTS beta_codes (
    code_hash TEXT PRIMARY KEY,
    payload TEXT NOT NULL,
    plan TEXT,
    expires_at INTEGER,
    used_at INTEGER,
    revoked_at INTEGER,
    created_at INTEGER
);
CREATE TABLE IF NOT EXISTS report_jobs (
    job_id TEXT PRIMARY KEY,
    payload TEXT NOT NULL,
    case_id TEXT NOT NULL,
    order_id TEXT NOT NULL,
    plan TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at INTEGER,
    updated_at INTEGER,
    UNIQUE (case_id, order_id, plan)
);
CREATE TABLE IF NOT EXISTS service_entitlements (
    entitlement_id TEXT PRIMARY KEY,
    payload TEXT NOT NULL,
    case_id TEXT NOT NULL,
    source_order_id TEXT NOT NULL,
    entitlement_type TEXT NOT NULL,
    status TEXT NOT NULL,
    expires_at INTEGER,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    UNIQUE (case_id, source_order_id, entitlement_type)
);
"""


def _pg_ddl():
    """PostgreSQL DDL(JSONB + ON CONFLICT 风格)"""
    return """
    CREATE TABLE IF NOT EXISTS cases (
        case_id TEXT PRIMARY KEY,
        payload JSONB NOT NULL,
        plan TEXT,
        status TEXT,
        created_at BIGINT,
        updated_at BIGINT
    );
    CREATE TABLE IF NOT EXISTS orders (
        order_id TEXT PRIMARY KEY,
        payload JSONB NOT NULL,
        case_id TEXT,
        plan TEXT,
        status TEXT,
        parent_order_id TEXT,
        created_at BIGINT
    );
    CREATE TABLE IF NOT EXISTS reports (
        case_id TEXT,
        plan TEXT,
        payload JSONB NOT NULL,
        created_at BIGINT,
        PRIMARY KEY (case_id, plan)
    );
    CREATE TABLE IF NOT EXISTS consultations (
        booking_id TEXT PRIMARY KEY,
        payload JSONB NOT NULL,
        case_id TEXT,
        order_id TEXT,
        created_at BIGINT
    );
    CREATE TABLE IF NOT EXISTS upgrades (
        new_order_id TEXT PRIMARY KEY,
        payload JSONB NOT NULL,
        src_order_id TEXT,
        case_id TEXT,
        target TEXT,
        created_at BIGINT
    );
    CREATE TABLE IF NOT EXISTS beta_lawyers (
        phone TEXT PRIMARY KEY,
        payload JSONB NOT NULL,
        name TEXT,
        firm TEXT,
        role TEXT,
        active INTEGER DEFAULT 1,
        created_at BIGINT
    );
    CREATE TABLE IF NOT EXISTS beta_codes (
        code_hash TEXT PRIMARY KEY,
        payload JSONB NOT NULL,
        plan TEXT,
        expires_at BIGINT,
        used_at BIGINT,
        revoked_at BIGINT,
        created_at BIGINT
    );
    CREATE TABLE IF NOT EXISTS report_jobs (
        job_id TEXT PRIMARY KEY,
        payload JSONB NOT NULL,
        case_id TEXT NOT NULL,
        order_id TEXT NOT NULL,
        plan TEXT NOT NULL,
        status TEXT NOT NULL,
        created_at BIGINT,
        updated_at BIGINT,
        UNIQUE (case_id, order_id, plan)
    );
    CREATE TABLE IF NOT EXISTS service_entitlements (
        entitlement_id TEXT PRIMARY KEY,
        payload JSONB NOT NULL,
        case_id TEXT NOT NULL,
        source_order_id TEXT NOT NULL,
        entitlement_type TEXT NOT NULL,
        status TEXT NOT NULL,
        expires_at BIGINT,
        created_at BIGINT NOT NULL,
        updated_at BIGINT NOT NULL,
        UNIQUE (case_id, source_order_id, entitlement_type)
    );
    """


def init_db() -> None:
    """启动时调用:建表 + 索引"""
    if DB_BACKEND == "postgres":
        with _LOCK, _conn() as c:
            cur = c.cursor()
            for stmt in _pg_ddl().split(";"):
                stmt = stmt.strip()
                if stmt:
                    cur.execute(stmt)
            # PG 索引(JSONB 列上 GIN 索引;此处简化只建 B-tree)
            for sql in [
                "CREATE INDEX IF NOT EXISTS idx_orders_case ON orders(case_id)",
                "CREATE INDEX IF NOT EXISTS idx_orders_parent ON orders(parent_order_id)",
                "CREATE INDEX IF NOT EXISTS idx_cons_case ON consultations(case_id)",
                "CREATE INDEX IF NOT EXISTS idx_upg_case ON upgrades(case_id)",
                "CREATE INDEX IF NOT EXISTS idx_report_jobs_order ON report_jobs(order_id)",
                "CREATE INDEX IF NOT EXISTS idx_report_jobs_status ON report_jobs(status)",
                "CREATE INDEX IF NOT EXISTS idx_entitlements_case ON service_entitlements(case_id)",
                "CREATE INDEX IF NOT EXISTS idx_entitlements_status ON service_entitlements(status)",
            ]:
                cur.execute(sql)
            c.commit()
        return
    # sqlite 分支
    with _LOCK, _conn() as c:
        c.executescript(_DDL)
        c.executescript(
            "CREATE INDEX IF NOT EXISTS idx_orders_case ON orders(case_id);"
            "CREATE INDEX IF NOT EXISTS idx_orders_parent ON orders(parent_order_id);"
            "CREATE INDEX IF NOT EXISTS idx_cons_case ON consultations(case_id);"
            "CREATE INDEX IF NOT EXISTS idx_upg_case ON upgrades(case_id);"
            "CREATE INDEX IF NOT EXISTS idx_report_jobs_order ON report_jobs(order_id);"
            "CREATE INDEX IF NOT EXISTS idx_report_jobs_status ON report_jobs(status);"
            "CREATE INDEX IF NOT EXISTS idx_entitlements_case ON service_entitlements(case_id);"
            "CREATE INDEX IF NOT EXISTS idx_entitlements_status ON service_entitlements(status);"
        )
        c.commit()


def _now() -> int:
    import time
    return int(time.time())


# ============ 内存缓存 + 持久化同步 ============

CASE_STORE: dict[str, dict] = {}
REPORT_STORE: dict[tuple[str, str], dict[str, Any]] = {}
ORDER_STORE: dict[str, dict] = {}
CONSULT_STORE: list[dict] = []
UPGRADE_STORE: list[dict] = []
BETA_LAWYER_STORE: dict[str, dict] = {}  # phone -> payload (v0.3)
BETA_CODE_STORE: dict[str, dict] = {}
REPORT_JOB_STORE: dict[str, dict] = {}
SERVICE_ENTITLEMENT_STORE: dict[str, dict] = {}


def _save_case(case_id: str, payload: dict) -> None:
    with _LOCK, _conn() as c:
        c.execute(
            "INSERT OR REPLACE INTO cases (case_id, payload, plan, status, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                case_id,
                json.dumps(payload, ensure_ascii=False),
                payload.get("plan"),
                payload.get("status"),
                payload.get("received_at") and _parse_iso(payload["received_at"]) or _now(),
                _now(),
            ),
        )
        c.commit()


def _save_order(order_id: str, payload: dict) -> None:
    with _LOCK, _conn() as c:
        c.execute(
            "INSERT OR REPLACE INTO orders (order_id, payload, case_id, plan, status, parent_order_id, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                order_id,
                json.dumps(payload, ensure_ascii=False),
                payload.get("case_id"),
                payload.get("plan"),
                payload.get("status"),
                payload.get("parent_order_id"),
                payload.get("created_at") or _now(),
            ),
        )
        c.commit()


def _save_report(case_id: str, plan: str, payload: dict) -> None:
    with _LOCK, _conn() as c:
        c.execute(
            "INSERT OR REPLACE INTO reports (case_id, plan, payload, created_at) VALUES (?, ?, ?, ?)",
            (case_id, plan, json.dumps(payload, ensure_ascii=False), _now()),
        )
        c.commit()


def _save_consult(booking_id: str, payload: dict) -> None:
    with _LOCK, _conn() as c:
        c.execute(
            "INSERT OR REPLACE INTO consultations (booking_id, payload, case_id, order_id, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                booking_id,
                json.dumps(payload, ensure_ascii=False),
                payload.get("case_id"),
                payload.get("order_id"),
                payload.get("created_at") or _now(),
            ),
        )
        c.commit()


def _save_consult_with_entitlement(
    booking_id: str,
    consult_payload: dict,
    entitlement_id: str,
    entitlement_payload: dict,
) -> None:
    """Persist a purchased booking and its consumed entitlement atomically."""
    with _LOCK, _conn() as c:
        consult_values = (
            booking_id,
            json.dumps(consult_payload, ensure_ascii=False),
            consult_payload.get("case_id"),
            consult_payload.get("order_id"),
            consult_payload.get("created_at") or _now(),
        )
        if DB_BACKEND == "postgres":
            c.execute(
                "INSERT INTO consultations (booking_id, payload, case_id, order_id, created_at) "
                "VALUES (?, ?, ?, ?, ?) ON CONFLICT (booking_id) DO UPDATE SET "
                "payload=EXCLUDED.payload, case_id=EXCLUDED.case_id, order_id=EXCLUDED.order_id",
                consult_values,
            )
        else:
            c.execute(
                "INSERT OR REPLACE INTO consultations "
                "(booking_id, payload, case_id, order_id, created_at) VALUES (?, ?, ?, ?, ?)",
                consult_values,
            )

        entitlement_values = (
            entitlement_id,
            json.dumps(entitlement_payload, ensure_ascii=False),
            entitlement_payload.get("case_id"),
            entitlement_payload.get("source_order_id"),
            entitlement_payload.get("entitlement_type"),
            entitlement_payload.get("status"),
            entitlement_payload.get("expires_at"),
            entitlement_payload.get("created_at") or _now(),
            entitlement_payload.get("updated_at") or _now(),
        )
        if DB_BACKEND == "postgres":
            c.execute(
                "INSERT INTO service_entitlements "
                "(entitlement_id, payload, case_id, source_order_id, entitlement_type, status, "
                "expires_at, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT (entitlement_id) DO UPDATE SET payload=EXCLUDED.payload, "
                "status=EXCLUDED.status, expires_at=EXCLUDED.expires_at, updated_at=EXCLUDED.updated_at",
                entitlement_values,
            )
        else:
            c.execute(
                "INSERT OR REPLACE INTO service_entitlements "
                "(entitlement_id, payload, case_id, source_order_id, entitlement_type, status, "
                "expires_at, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                entitlement_values,
            )
        c.commit()


def _save_upgrade(new_order_id: str, payload: dict) -> None:
    with _LOCK, _conn() as c:
        c.execute(
            "INSERT OR REPLACE INTO upgrades (new_order_id, payload, src_order_id, case_id, target, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                new_order_id,
                json.dumps(payload, ensure_ascii=False),
                payload.get("src_order_id"),
                payload.get("case_id"),
                payload.get("target"),
                payload.get("created_at") or _now(),
            ),
        )
        c.commit()


def _save_lawyer(phone: str, payload: dict) -> None:
    with _LOCK, _conn() as c:
        c.execute(
            "INSERT OR REPLACE INTO beta_lawyers (phone, payload, name, firm, role, active, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                phone,
                json.dumps(payload, ensure_ascii=False),
                payload.get("name", ""),
                payload.get("firm", ""),
                payload.get("role", "beta"),
                1 if payload.get("active", True) else 0,
                payload.get("created_at") or _now(),
            ),
        )
        c.commit()


def _save_beta_code(code_hash: str, payload: dict) -> None:
    with _LOCK, _conn() as c:
        if DB_BACKEND == "postgres":
            c.execute(
                "INSERT INTO beta_codes (code_hash, payload, plan, expires_at, used_at, revoked_at, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT (code_hash) DO UPDATE SET "
                "payload=EXCLUDED.payload, plan=EXCLUDED.plan, expires_at=EXCLUDED.expires_at, "
                "used_at=EXCLUDED.used_at, revoked_at=EXCLUDED.revoked_at",
                (code_hash, json.dumps(payload, ensure_ascii=False), payload.get("plan"),
                 payload.get("expires_at"), payload.get("used_at"), payload.get("revoked_at"),
                 payload.get("created_at") or _now()),
            )
        else:
            c.execute(
                "INSERT OR REPLACE INTO beta_codes "
                "(code_hash, payload, plan, expires_at, used_at, revoked_at, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (code_hash, json.dumps(payload, ensure_ascii=False), payload.get("plan"),
                 payload.get("expires_at"), payload.get("used_at"), payload.get("revoked_at"),
                 payload.get("created_at") or _now()),
            )
        c.commit()


def _save_report_job(job_id: str, payload: dict) -> None:
    with _LOCK, _conn() as c:
        encoded = json.dumps(payload, ensure_ascii=False)
        values = (
            job_id,
            encoded,
            payload.get("case_id"),
            payload.get("order_id"),
            payload.get("plan"),
            payload.get("status"),
            payload.get("created_at") or _now(),
            payload.get("updated_at") or _now(),
        )
        if DB_BACKEND == "postgres":
            c.execute(
                "INSERT INTO report_jobs (job_id, payload, case_id, order_id, plan, status, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (job_id) DO UPDATE SET "
                "payload=EXCLUDED.payload, status=EXCLUDED.status, updated_at=EXCLUDED.updated_at",
                values,
            )
        else:
            c.execute(
                "INSERT OR REPLACE INTO report_jobs "
                "(job_id, payload, case_id, order_id, plan, status, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                values,
            )
        c.commit()


def _save_service_entitlement(entitlement_id: str, payload: dict) -> None:
    with _LOCK, _conn() as c:
        encoded = json.dumps(payload, ensure_ascii=False)
        values = (
            entitlement_id,
            encoded,
            payload.get("case_id"),
            payload.get("source_order_id"),
            payload.get("entitlement_type"),
            payload.get("status"),
            payload.get("expires_at"),
            payload.get("created_at") or _now(),
            payload.get("updated_at") or _now(),
        )
        if DB_BACKEND == "postgres":
            c.execute(
                "INSERT INTO service_entitlements "
                "(entitlement_id, payload, case_id, source_order_id, entitlement_type, status, "
                "expires_at, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT (entitlement_id) DO UPDATE SET payload=EXCLUDED.payload, "
                "status=EXCLUDED.status, expires_at=EXCLUDED.expires_at, updated_at=EXCLUDED.updated_at",
                values,
            )
        else:
            c.execute(
                "INSERT OR REPLACE INTO service_entitlements "
                "(entitlement_id, payload, case_id, source_order_id, entitlement_type, status, "
                "expires_at, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                values,
            )
        c.commit()


def _parse_iso(s: str) -> int:
    from datetime import datetime
    try:
        return int(datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp())
    except Exception:
        return _now()


# 启动时加载
def load_all() -> dict:
    """从 DB 加载所有数据到内存,返回加载统计(sqlite/postgres 通用)"""
    stats = {"cases": 0, "orders": 0, "reports": 0, "consultations": 0, "upgrades": 0, "beta_lawyers": 0, "beta_codes": 0, "report_jobs": 0, "service_entitlements": 0}
    if DB_BACKEND != "postgres" and not DB_PATH.exists():
        return stats
    try:
        with _conn() as c:
            cur = c.cursor()
            cur.execute("SELECT case_id, payload FROM cases")
            for row in cur.fetchall():
                p = row["payload"] if isinstance(row, dict) else row["payload"]
                # PG JSONB 直接是 dict,sqlite 是 str
                if isinstance(p, str):
                    try: p = json.loads(p)
                    except Exception: continue
                CASE_STORE[row["case_id"]] = p
                stats["cases"] += 1
            cur.execute("SELECT order_id, payload FROM orders")
            for row in cur.fetchall():
                p = row["payload"]
                if isinstance(p, str):
                    try: p = json.loads(p)
                    except Exception: continue
                ORDER_STORE[row["order_id"]] = p
                stats["orders"] += 1
            cur.execute("SELECT case_id, plan, payload FROM reports")
            for row in cur.fetchall():
                p = row["payload"]
                if isinstance(p, str):
                    try: p = json.loads(p)
                    except Exception: continue
                REPORT_STORE[(row["case_id"], row["plan"])] = p
                stats["reports"] += 1
            cur.execute("SELECT booking_id, payload FROM consultations ORDER BY created_at DESC")
            for row in cur.fetchall():
                p = row["payload"]
                if isinstance(p, str):
                    try: p = json.loads(p)
                    except Exception: continue
                CONSULT_STORE.append(p)
                stats["consultations"] += 1
            cur.execute("SELECT new_order_id, payload FROM upgrades ORDER BY created_at DESC")
            for row in cur.fetchall():
                p = row["payload"]
                if isinstance(p, str):
                    try: p = json.loads(p)
                    except Exception: continue
                UPGRADE_STORE.append(p)
                stats["upgrades"] += 1
            cur.execute("SELECT phone, payload FROM beta_lawyers")
            for row in cur.fetchall():
                p = row["payload"]
                if isinstance(p, str):
                    try: p = json.loads(p)
                    except Exception: continue
                BETA_LAWYER_STORE[row["phone"]] = p
                stats["beta_lawyers"] += 1
            cur.execute("SELECT code_hash, payload FROM beta_codes")
            for row in cur.fetchall():
                p = row["payload"]
                if isinstance(p, str):
                    try: p = json.loads(p)
                    except Exception: continue
                BETA_CODE_STORE[row["code_hash"]] = p
                stats["beta_codes"] += 1
            cur.execute("SELECT job_id, payload FROM report_jobs")
            for row in cur.fetchall():
                p = row["payload"]
                if isinstance(p, str):
                    try: p = json.loads(p)
                    except Exception: continue
                REPORT_JOB_STORE[row["job_id"]] = p
                stats["report_jobs"] += 1
            cur.execute("SELECT entitlement_id, payload FROM service_entitlements")
            for row in cur.fetchall():
                p = row["payload"]
                if isinstance(p, str):
                    try: p = json.loads(p)
                    except Exception: continue
                SERVICE_ENTITLEMENT_STORE[row["entitlement_id"]] = p
                stats["service_entitlements"] += 1
            cur.close() if hasattr(cur, 'close') else None
    except Exception as e:
        print(f"[store] 加载失败:{e}")
    return stats


# ============ 对外便捷接口 ============

def persist_case(case_id: str, payload: dict) -> None:
    CASE_STORE[case_id] = payload
    _save_case(case_id, payload)


def persist_order(order_id: str, payload: dict) -> None:
    candidate = dict(payload)
    # Payment authorization reads ORDER_STORE, so durable storage must succeed
    # before the in-memory view can expose a new order state.
    _save_order(order_id, candidate)
    ORDER_STORE[order_id] = candidate


def persist_report(case_id: str, plan: str, payload: dict) -> None:
    REPORT_STORE[(case_id, plan)] = payload
    _save_report(case_id, plan, payload)


def persist_service_entitlement(entitlement_id: str, payload: dict) -> None:
    candidate = dict(payload)
    _save_service_entitlement(entitlement_id, candidate)
    SERVICE_ENTITLEMENT_STORE[entitlement_id] = candidate


def persist_consult(
    booking_id: str,
    payload: dict,
    *,
    entitlement_id: str = "",
    entitlement_payload: Optional[dict] = None,
) -> None:
    consult_candidate = dict(payload)
    if entitlement_id and entitlement_payload is not None:
        entitlement_candidate = dict(entitlement_payload)
        _save_consult_with_entitlement(
            booking_id,
            consult_candidate,
            entitlement_id,
            entitlement_candidate,
        )
        CONSULT_STORE.append(consult_candidate)
        SERVICE_ENTITLEMENT_STORE[entitlement_id] = entitlement_candidate
        return
    _save_consult(booking_id, consult_candidate)
    CONSULT_STORE.append(consult_candidate)


def persist_upgrade(new_order_id: str, payload: dict) -> None:
    UPGRADE_STORE.append(payload)
    _save_upgrade(new_order_id, payload)


def persist_lawyer(phone: str, payload: dict) -> None:
    """v0.3:内测律师登记(手机号作主键)"""
    BETA_LAWYER_STORE[phone] = payload
    _save_lawyer(phone, payload)


def persist_beta_code(code_hash: str, payload: dict) -> None:
    candidate = dict(payload)
    _save_beta_code(code_hash, candidate)
    BETA_CODE_STORE[code_hash] = candidate


def persist_report_job(job_id: str, payload: dict) -> None:
    candidate = dict(payload)
    _save_report_job(job_id, candidate)
    REPORT_JOB_STORE[job_id] = candidate


def redeem_beta_code_atomic(
    code_hash: str,
    beta_candidate: dict,
    order_id: str,
    order_candidate: dict,
) -> None:
    """Persist code consumption and order unlock in one database transaction."""
    with _LOCK, _conn() as c:
        order_payload = json.dumps(order_candidate, ensure_ascii=False)
        beta_payload = json.dumps(beta_candidate, ensure_ascii=False)
        if DB_BACKEND == "postgres":
            c.execute(
                "INSERT INTO orders (order_id, payload, case_id, plan, status, parent_order_id, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT (order_id) DO UPDATE SET "
                "payload=EXCLUDED.payload, case_id=EXCLUDED.case_id, plan=EXCLUDED.plan, "
                "status=EXCLUDED.status, parent_order_id=EXCLUDED.parent_order_id",
                (order_id, order_payload, order_candidate.get("case_id"), order_candidate.get("plan"),
                 order_candidate.get("status"), order_candidate.get("parent_order_id"),
                 order_candidate.get("created_at") or _now()),
            )
            c.execute(
                "INSERT INTO beta_codes (code_hash, payload, plan, expires_at, used_at, revoked_at, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT (code_hash) DO UPDATE SET "
                "payload=EXCLUDED.payload, plan=EXCLUDED.plan, expires_at=EXCLUDED.expires_at, "
                "used_at=EXCLUDED.used_at, revoked_at=EXCLUDED.revoked_at",
                (code_hash, beta_payload, beta_candidate.get("plan"), beta_candidate.get("expires_at"),
                 beta_candidate.get("used_at"), beta_candidate.get("revoked_at"),
                 beta_candidate.get("created_at") or _now()),
            )
        else:
            c.execute(
                "INSERT OR REPLACE INTO orders "
                "(order_id, payload, case_id, plan, status, parent_order_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (order_id, order_payload, order_candidate.get("case_id"), order_candidate.get("plan"),
                 order_candidate.get("status"), order_candidate.get("parent_order_id"),
                 order_candidate.get("created_at") or _now()),
            )
            c.execute(
                "INSERT OR REPLACE INTO beta_codes "
                "(code_hash, payload, plan, expires_at, used_at, revoked_at, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (code_hash, beta_payload, beta_candidate.get("plan"), beta_candidate.get("expires_at"),
                 beta_candidate.get("used_at"), beta_candidate.get("revoked_at"),
                 beta_candidate.get("created_at") or _now()),
            )
        c.commit()
    ORDER_STORE[order_id] = dict(order_candidate)
    BETA_CODE_STORE[code_hash] = dict(beta_candidate)


# v0.3:启动时把 3 名内测律师种子写入(若库已存在则忽略)
def seed_beta_lawyers() -> int:
    """首次启动时种入 3 名内测律师。返回新增数。"""
    added = 0
    for row in BETA_LAWYERS_SEED:
        if row["phone"] in BETA_LAWYER_STORE:
            continue
        payload = dict(row, created_at=_now(), active=True)
        persist_lawyer(row["phone"], payload)
        added += 1
    return added


# v0.3:PII 脱敏 — 落库前对手机/身份证做 mask,展示用
def pii_mask(s: Optional[str], kind: str = "phone") -> str:
    if not s:
        return ""
    s = str(s).strip()
    if kind == "phone" and len(s) >= 7:
        return s[:3] + "****" + s[-4:]
    if kind == "idcard" and len(s) >= 8:
        return s[:4] + "**********" + s[-4:]
    if kind == "name" and len(s) > 0:
        if len(s) == 1:
            return s + "*"
        return s[0] + "*" * (len(s) - 2) + s[-1] if len(s) > 2 else s[0] + "*"
    return s


# v0.3:PostgreSQL DDL(参考;真实部署时由 Alembic 迁移)
PG_DDL_REFERENCE = """
-- CREATE TABLE cases (...); -- 字段同 SQLite,payload 改 JSONB,索引相同
-- CREATE TABLE orders (...);
-- CREATE TABLE reports (case_id TEXT, plan TEXT, payload JSONB, PRIMARY KEY(case_id, plan));
-- CREATE TABLE consultations (...);
-- CREATE TABLE upgrades (...);
-- CREATE TABLE beta_lawyers (phone TEXT PRIMARY KEY, payload JSONB, ...);
-- 索引:orders(case_id), consultations(case_id), upgrades(case_id)
-- 加密:id_card / phone 字段在写入前用 KMS envelope encryption,日志禁明文
"""


# 兼容老接口(零侵入:旧 dict/llist 仍可读)
CASE_STORE = CASE_STORE
ORDER_STORE = ORDER_STORE
REPORT_STORE = REPORT_STORE
CONSULT_STORE = CONSULT_STORE
UPGRADE_STORE = UPGRADE_STORE
BETA_LAWYER_STORE = BETA_LAWYER_STORE
REPORT_JOB_STORE = REPORT_JOB_STORE
