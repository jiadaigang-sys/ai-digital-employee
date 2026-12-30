"""第 14~16 步 + 补全包 3 · 差旅报销 REST 接口（支持直接上传发票图片多模态 OCR + 规则引擎校验）。"""

import base64
import hashlib
from dataclasses import asdict
from datetime import date
from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy import text

from app.core.auth import get_current_user
from app.core.database import get_session_factory
from app.schemas.auth import UserContext
from app.services.expense.expense_service import (
    list_my_expenses_and_trips,
    submit_expense_claim,
)
from app.services.expense.ocr_service import QwenVLOCRService
from app.services.expense.rule_engine import ExpenseRuleEngine

router = APIRouter(prefix="/api/v1/expense", tags=["差旅报销与发票OCR"])

ALLOWED_IMAGE_EXTS = {".png": "png", ".jpg": "jpeg", ".jpeg": "jpeg", ".webp": "webp"}


class InvoiceOCRRequest(BaseModel):
    request_id: str = Field(min_length=3, description="请求追踪 ID（用于 10 分钟 Redis 缓存）")
    image_source: str = Field(min_length=3, description="公网图片 URL 或本地文件路径")


class ExpenseSubmitRequest(BaseModel):
    trip_id: int = Field(gt=0, description="关联已审批的出差申请单 ID")
    invoice_ocr: dict[str, Any] = Field(description="经人工确认的发票结构化字段")
    image_url: str = Field(default="https://oss.xingyun-tech.com/invoice/uploaded.png")
    accept_override: bool = Field(default=False, description="超标时是否走特批加签通道")
    override_reason: Optional[str] = Field(default=None, description="超标特批理由")


def _to_date(val: Any) -> date:
    if isinstance(val, date):
        return val
    return date.fromisoformat(str(val)[:10])


@router.get("/list")
async def get_my_expenses(current_user: UserContext = Depends(get_current_user)):
    data = await list_my_expenses_and_trips(current_user)
    return {"code": 0, "message": "ok", "data": data}


@router.post("/invoice/ocr")
async def ocr_invoice(
    payload: InvoiceOCRRequest,
    current_user: UserContext = Depends(get_current_user),
):
    svc = QwenVLOCRService()
    res = await svc.recognize_invoice(payload.image_source, request_id=payload.request_id)
    return {"code": 0, "message": "ok", "data": asdict(res)}


@router.post("/invoice/upload-ocr")
async def upload_and_ocr_invoice(
    file: UploadFile = File(..., description="本地发票图片（png/jpg/jpeg/webp）"),
    trip_id: Optional[int] = Form(default=None, description="可选：指定关联的出差单 ID"),
    current_user: UserContext = Depends(get_current_user),
):
    """网页工作台/客户端直传发票图片 -> Qwen3-VL OCR -> 自动关联出差行程跑差标校验。"""
    ext = Path(file.filename or "invoice.png").suffix.lower() or ".png"
    mime = ALLOWED_IMAGE_EXTS.get(ext)
    if not mime:
        raise HTTPException(status_code=400, detail="仅支持上传 PNG / JPG / JPEG / WEBP 格式发票图片")

    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="上传的图片文件为空")

    req_id = f"UP_{hashlib.sha256(content).hexdigest()[:12]}"
    data_uri = f"data:image/{mime};base64,{base64.b64encode(content).decode('ascii')}"

    ocr_svc = QwenVLOCRService()
    ocr_res = await ocr_svc.recognize_invoice(data_uri, request_id=req_id)
    ocr_dict = asdict(ocr_res)

    # 自动查找员工指定或最近一次已审批/已完成的出差单做规则核验
    factory = get_session_factory()
    async with factory() as session:
        if trip_id:
            trip_row = (
                await session.execute(
                    text(
                        "SELECT id, destination, start_date, end_date, status "
                        "FROM t_business_trip WHERE id = :tid AND user_id = :uid"
                    ),
                    {"tid": trip_id, "uid": current_user.user_id},
                )
            ).mappings().first()
        else:
            trip_row = (
                await session.execute(
                    text(
                        "SELECT id, destination, start_date, end_date, status "
                        "FROM t_business_trip "
                        "WHERE user_id = :uid AND status IN ('approved', 'completed') "
                        "ORDER BY start_date DESC LIMIT 1"
                    ),
                    {"uid": current_user.user_id},
                )
            ).mappings().first()

    if trip_row is not None:
        t_start = _to_date(trip_row["start_date"])
        t_end = _to_date(trip_row["end_date"])
        days = max((t_end - t_start).days + 1, 1)
        nights = max((t_end - t_start).days, 1)
        trip_info = {
            "trip_id": int(trip_row["id"]),
            "destination": trip_row["destination"],
            "start_date": str(t_start),
            "end_date": str(t_end),
            "days": days,
            "nights": nights,
        }
    else:
        # 员工名下暂无出差单时，按发票当日 + 上海 1 晚做演示级差标预审
        ref_date = _to_date(ocr_res.invoice_date) if ocr_res.invoice_date else date.today()
        t_start, t_end, days, nights = ref_date, ref_date, 1, 1
        trip_info = {
            "trip_id": None,
            "destination": "上海",
            "start_date": str(t_start),
            "end_date": str(t_end),
            "days": days,
            "nights": nights,
        }

    engine = ExpenseRuleEngine()
    report = await engine.check_invoice_against_trip(
        ocr_data=ocr_dict,
        destination=trip_info["destination"],
        trip_start=t_start,
        trip_end=t_end,
        nights=nights,
        days=days,
        user_role=current_user.role,
        position_level=current_user.position_level,
    )

    return {
        "code": 0,
        "message": "ok",
        "data": {
            "request_id": req_id,
            "filename": file.filename,
            "ocr": ocr_dict,
            "trip": trip_info,
            "rule_check": {
                "passed": report.passed,
                "category": report.category,
                "invoice_amount": report.invoice_amount,
                "meal_allowance": report.meal_allowance,
                "total_reimbursable": report.total_reimbursable,
                "violations": [asdict(v) for v in report.violations],
            },
        },
    }


@router.post("/submit")
async def submit_expense(
    payload: ExpenseSubmitRequest,
    current_user: UserContext = Depends(get_current_user),
):
    data = await submit_expense_claim(
        user=current_user,
        trip_id=payload.trip_id,
        invoice_ocr=payload.invoice_ocr,
        image_url=payload.image_url,
        accept_override=payload.accept_override,
        override_reason=payload.override_reason,
    )
    return {"code": 0, "message": "ok", "data": data}