"""
执行宝 v0.7.32 · 90 天快照存储(任务书 §3)

五态:
  fresh:   queried_at + 90天 > now — 命中,0 调
  stale:   有快照但已到期 — 返旧数据日期 + 付款入口
  missing: 无快照
  negative: 空结果且 7 天内 — 不重试
  failed:  失败 — 不当成功缓存

canonical_subject_key = "subject_type:uscc_or_locked_person_id"
"""
from __future__ import annotations

import json
import time
from datetime import datetime, timedelta
from pathlib import Path
from runtime_paths import runtime_data_dir
from typing import Optional

ROOT = Path(__file__).resolve().parent
DATA_DIR = runtime_data_dir()
DATA_DIR.mkdir(parents=True, exist_ok=True)
SNAPSHOT_FILE = DATA_DIR / "_snapshots.json"


class SnapshotStatus:
    FRESH = "fresh"
    STALE = "stale"
    MISSING = "missing"
    NEGATIVE = "negative"
    FAILED = "failed"


def _load_store() -> dict:
    if not SNAPSHOT_FILE.exists():
        return {"subjects": {}}
    try:
        return json.loads(SNAPSHOT_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {"subjects": {}}


def _save_store(store: dict) -> None:
    SNAPSHOT_FILE.write_text(json.dumps(store, ensure_ascii=False, indent=2), encoding="utf-8")


def _canonical_key(subject_type: str, uscc: str = "", person_id: str = "") -> str:
    """任务书 §3.2:canonical_subject_key = subject_type:uscc_or_locked_person_id"""
    if uscc:
        return f"{subject_type}:{uscc}"
    if person_id:
        return f"{subject_type}:{person_id}"
    return f"{subject_type}:unlocked"


def _now_iso() -> str:
    return datetime.utcnow().isoformat() + "Z"


def get_status(subject_type: str, uscc: str = "", person_id: str = "") -> dict:
    """任务书 §3.2:返 fresh/stale/missing/negative/failed + 元数据"""
    key = _canonical_key(subject_type, uscc, person_id)
    store = _load_store()
    snap = store["subjects"].get(key)
    if not snap:
        return {"status": SnapshotStatus.MISSING, "subject_key": key}

    now = datetime.utcnow()
    queried_at = datetime.fromisoformat(snap["queried_at"].replace("Z", ""))
    age_days = (now - queried_at).days

    if snap.get("failed"):
        return {
            "status": SnapshotStatus.FAILED,
            "subject_key": key,
            "queried_at": snap["queried_at"],
            "error": snap.get("error", ""),
        }

    if age_days < 0 or age_days > 90:
        return {
            "status": SnapshotStatus.STALE,
            "subject_key": key,
            "queried_at": snap["queried_at"],
            "age_days": age_days,
            "data": snap.get("data"),
        }

    if snap.get("empty_result") and age_days < 7:
        return {
            "status": SnapshotStatus.NEGATIVE,
            "subject_key": key,
            "queried_at": snap["queried_at"],
            "age_days": age_days,
        }

    return {
        "status": SnapshotStatus.FRESH,
        "subject_key": key,
        "queried_at": snap["queried_at"],
        "age_days": age_days,
        "data": snap.get("data"),
        "version": snap.get("version", 1),
    }


def save(subject_type: str, uscc: str, data: dict, person_id: str = "",
         empty_result: bool = False, failed: bool = False, error: str = "") -> None:
    """任务书 §3.3:append-only,immutable_snapshot_versions=true"""
    key = _canonical_key(subject_type, uscc, person_id)
    store = _load_store()
    existing = store["subjects"].get(key)
    new_version = (existing.get("version", 0) + 1) if existing else 1
    store["subjects"][key] = {
        "queried_at": _now_iso(),
        "version": new_version,
        "data": data,
        "empty_result": empty_result,
        "failed": failed,
        "error": error,
        "previous": existing,  # 不可变,保留历史版本(append-only)
    }
    _save_store(store)


def list_subjects(limit: int = 100) -> list:
    """任务书 §8:后台台账 90 天复用累计"""
    store = _load_store()
    items = []
    for key, snap in list(store["subjects"].items())[:limit]:
        items.append({
            "subject_key": key,
            "queried_at": snap.get("queried_at"),
            "version": snap.get("version", 1),
            "empty_result": snap.get("empty_result", False),
            "failed": snap.get("failed", False),
        })
    return items


if __name__ == "__main__":
    # 阶段 A 离线测试用
    print(f"[snapshot_store] store_file={SNAPSHOT_FILE}")
    print(f"[snapshot_store] 当前 subjects: {len(_load_store()['subjects'])}")
