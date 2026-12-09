"""
执行宝 v0.7.32 · QueryService(任务书 §1.2 业务编排)

执行签名:QueryService.execute_job(job_id) -> QueryJobResult
业务路由(API 端点)只能调这个,ProviderGateway 内部使用
"""
from __future__ import annotations

import json
import time
import uuid
from typing import Optional

from query_models import QueryJob, QueryJobResult
from provider_gateway import ProviderGateway, company_snapshot_cache_identity
from snapshot_store import save as snap_save
from policy_loader import load_policy


def execute_job(
    *,
    job_id: str = "",
    dataset_id: str,
    subject_key: str,
    order_id: str = "",
    case_id: str,
    actor: str = "",
    purpose: str = "",
    uscc: str = "",
    company_name: str = "",
    person_name: str = "",
    tier: str = "free",
    target_list_record_id: str = "",
    purpose_detail: str = "",
    max_records: int = 1,
    metadata: Optional[dict] = None,
) -> QueryJobResult:
    """任务书 §1.2 入口签名:QueryService.execute_job(job_id)"""
    if not job_id:
        job_id = "job_" + uuid.uuid4().hex[:16]
    if not subject_key:
        return QueryJobResult(
            job_id=job_id, ok=False, error="subject_key 必填",
            error_code="SUBJECT_NOT_LOCKED",
        )

    t0 = time.time()
    result = ProviderGateway.execute(
        dataset_id=dataset_id,
        subject_key=subject_key,
        order_id=order_id,
        case_id=case_id,
        actor=actor,
        purpose=purpose,
        job_id=job_id,
        uscc=uscc,
        company_name=company_name,
        person_name=person_name,
        tier=tier,
        target_list_record_id=target_list_record_id,
        purpose_detail=purpose_detail,
        max_records=max_records,
        metadata=metadata,
    )
    result.duration_ms = int((time.time() - t0) * 1000)

    # 缓存新鲜成功结果(任务书 §3.3)
    if result.ok and result.cache_status == "missing" and result.data:
        subject_type = "company" if (uscc or company_name) else "person"
        snapshot_person_id = (
            company_snapshot_cache_identity(company_name)
            if subject_type == "company" and not uscc
            else person_name
        )
        snap_save(subject_type, uscc, result.data, person_id=snapshot_person_id)

    return result
