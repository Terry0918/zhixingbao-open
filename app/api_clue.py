# -*- coding: utf-8 -*-
from __future__ import annotations

import re
import uuid
from datetime import datetime, timezone
from typing import Literal, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field, model_validator

from store import CASE_STORE, persist_case

router = APIRouter()


class IdentifyIn(BaseModel):
    subject_type: Literal["person", "company", "both"]
    person_name: Optional[str] = Field(None, max_length=50)
    id_number: Optional[str] = Field(None, max_length=18)
    company_name: Optional[str] = Field(None, max_length=100)
    credit_code: Optional[str] = Field(None, max_length=18)
    # v0.4:销售线索强收集(当事人姓名 + 联系电话/微信,律师后续打电话/加微信用)
    client_name: str = Field(..., min_length=1, max_length=50, description="当事人真实姓名(必填,律师联系用)")
    client_phone: str = Field(..., min_length=7, max_length=20, description="联系电话或微信号(必填)")
    client_note: Optional[str] = Field(None, max_length=200, description="客户备注/案件简短描述")

    @model_validator(mode="after")
    def validate_subject(self):
        if self.subject_type in {"person", "both"}:
            if not self.person_name or not self.id_number:
                raise ValueError("自然人必须填写姓名和18位身份证号")
            if not re.fullmatch(r"\d{17}[\dXx]", self.id_number.strip()):
                raise ValueError("身份证号格式不正确")
        if self.subject_type in {"company", "both"}:
            if not self.company_name or not self.credit_code:
                raise ValueError("企业必须填写完整名称和18位统一社会信用代码")
            if not re.fullmatch(r"[0-9A-HJ-NPQRTUWXY]{18}", self.credit_code.strip().upper()):
                raise ValueError("统一社会信用代码格式不正确")
        # 简单校验:电话号码或微信号(11位手机 / 7-20 字符)
        phone = (self.client_phone or "").strip()
        if not phone:
            raise ValueError("联系电话或微信号必填,律师后续联系用")
        if re.fullmatch(r"\d{11}", phone):
            pass  # 11 位手机号
        elif re.fullmatch(r"[A-Za-z0-9_-]{5,20}", phone):
            pass  # 微信号
        else:
            raise ValueError("联系电话格式不正确(11位手机号或微信号)")
        return self


class AssessmentIn(BaseModel):
    case_no: Optional[str] = Field(None, max_length=100)
    amount: float = Field(..., gt=0, le=1e10)
    stage: Literal["未起诉", "已判决未申请执行", "执行中", "终本/中止"]
    property_clue: Optional[str] = Field(None, max_length=2000)
    answers: dict[str, bool | None]


class ClueIn(BaseModel):
    client_name: str = Field(..., min_length=1, max_length=100)
    subject_type: Literal["person", "company", "both", "legacy"] = "legacy"
    person_name: Optional[str] = None
    id_number: Optional[str] = None
    company_name: Optional[str] = None
    credit_code: Optional[str] = None
    case_no: Optional[str] = None
    amount: float = Field(..., gt=0)
    case_type: str
    plan: str = "preview"
    property_clue: Optional[str] = None


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


@router.post("/identify")
def identify(body: IdentifyIn) -> dict:
    case_id = str(uuid.uuid4())
    person = (body.person_name or "").strip()
    company = (body.company_name or "").strip()
    client_name = (body.client_name or "").strip()
    client_phone = (body.client_phone or "").strip()
    client_note = (body.client_note or "").strip() or None
    # v0.4:client_name 优先用当事人真实姓名(销售线索),subject 名称作公司/被执行人名
    case_payload = {
        "clue_id": case_id,
        # 销售线索:当事人真实姓名 + 联系电话(后台可见,脱敏可控)
        "client_name": client_name,
        "client_phone": client_phone,
        "client_note": client_note,
        "client_phone_masked": pii_mask_local(client_phone, "phone"),
        # 被执行主体(用于查询/报告)
        "subject_name": company if body.subject_type == "company" else person,
        "subject_type": body.subject_type,
        "person_name": person or None,
        # 内存中仅保留掩码，避免身份证号进入普通业务对象或报告
        "id_number_masked": ("**************" + body.id_number[-4:]) if body.id_number else None,
        "company_name": company or None,
        "credit_code": (body.credit_code or "").strip().upper() or None,
        "received_at": now(),
        "status": "identity_received",
        "subject_verified": False,
        "verified_snapshot_id": None,
        "plan": "preview",
        # v0.4:销售线索标记
        "lead_captured": True,
        "lead_source": "执行宝 H5 · 主体确认第一步",
    }
    persist_case(case_id, case_payload)
    return {"case_id": case_id, "matched": False, "subject_verified": False,
            "next_url": f"/static/preview.html?case_id={case_id}"}


def pii_mask_local(s: str, kind: str) -> str:
    if not s:
        return ""
    s = str(s).strip()
    if kind == "phone" and len(s) >= 7:
        return s[:3] + "****" + s[-4:]
    return s


@router.put("/{case_id}/assessment")
def save_assessment(case_id: str, body: AssessmentIn) -> dict:
    case = CASE_STORE.get(case_id)
    if not case:
        raise HTTPException(404, "查询记录不存在或服务已重启")
    yes = sum(v is True for v in body.answers.values())
    unknown = sum(v is None for v in body.answers.values())
    refusal_keys = {"ability", "transfer", "false_report", "violate_order"}
    refusal_hits = sum(body.answers.get(k) is True for k in refusal_keys)
    if yes >= 8:
        level, conclusion = "较高", "已有多项可核验信息，值得继续做财产穿透和执行动作设计。"
    elif yes >= 4:
        level, conclusion = "中等", "存在推进空间，但关键证据和财产控制状态仍需补齐。"
    else:
        level, conclusion = "待核验", "现有材料不足以判断无财产；应先补主体、财产和执行措施证据。"
    case.update({"case_no": body.case_no, "amount": body.amount, "stage": body.stage,
                 "case_type": "拒执罪" if refusal_hits >= 2 else "执行财产分析",
                 "property_clue": body.property_clue, "answers": body.answers,
                 "assessment": {"yes": yes, "unknown": unknown, "level": level,
                                "conclusion": conclusion, "refusal_hits": refusal_hits},
                 "status": "assessed"})
    persist_case(case_id, case)
    return {"case_id": case_id, **case["assessment"],
            "next_url": f"/static/pay.html?case_id={case_id}"}


@router.post("")
def create_clue(body: ClueIn) -> dict:
    """保留旧测试接口；新H5使用 identify + assessment。"""
    case_id = str(uuid.uuid4())
    payload = {"clue_id": case_id, **body.model_dump(), "received_at": now(),
               "status": "assessed", "stage": "执行中", "answers": {},
               "assessment": {"yes": 0, "unknown": 12, "level": "待核验",
                              "conclusion": "请补充问诊信息。", "refusal_hits": 0}}
    persist_case(case_id, payload)
    return {"clue_id": case_id, "received_at": payload["received_at"],
            "case_type": body.case_type, "msg": "已接收", "next_url": f"/static/report.html?case_id={case_id}"}


@router.get("/list")
def list_clues() -> dict:
    return {"count": len(CASE_STORE), "notice": "案件明细不公开"}


@router.get("/{case_id}")
def get_clue(case_id: str) -> dict:
    if case_id not in CASE_STORE:
        raise HTTPException(404, "查询记录不存在或服务已重启")
    return CASE_STORE[case_id]
