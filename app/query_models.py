"""
执行宝 v0.7.32 · QueryJob 数据模型(任务书 §1.2)
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional, List, Dict, Any


@dataclass
class QueryJob:
    job_id: str
    dataset_id: str
    subject_key: str
    order_id: str = ""
    actor: str = ""
    purpose: str = ""
    purpose_detail: str = ""  # 任务书 §7 第 5 步:详情查询必须填用途
    uscc: str = ""
    company_name: str = ""
    person_name: str = ""
    tier: str = "free"
    max_records: int = 1
    target_list_record_id: str = ""  # 任务书 §7:详情必须带 list_record_id
    metadata: dict = field(default_factory=dict)

    def is_valid(self) -> bool:
        """任务书 §1.2:任何调用缺 job_id/dataset_id/order_id/actor 直接拒绝"""
        if not self.job_id or not self.dataset_id or not self.subject_key or not self.actor:
            return False
        return True


@dataclass
class QueryJobResult:
    job_id: str
    ok: bool
    data: Any = None
    error: str = ""
    error_code: str = ""
    provider: str = ""
    cache_status: str = "missing"  # fresh/stale/missing/negative/failed
    estimated_points: int = 0
    snapshot_id: str = ""
    actual_points: Optional[float] = None
    retry_count: int = 0
    source: str = ""  # provider / cache / mock / live
    duration_ms: int = 0
    metadata: dict = field(default_factory=dict)
