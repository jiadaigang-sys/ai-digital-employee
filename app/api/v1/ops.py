"""第 10~11 / 17~18 / 22 步 · 销售线索、节假日回执与定时调度接口。"""

from typing import Optional

from fastapi import APIRouter, Depends, Query

from app.core.auth import get_current_user
from app.schemas.auth import UserContext
from app.services.ops.business_ops_service import (
    confirm_holiday_receipt,
    get_holiday_receipt_stats,
    query_holiday_notices,
    query_sales_leads,
    scan_overdue_leads,
)

router = APIRouter(prefix="/api/v1", tags=["销售线索与节假日通知"])


@router.get("/leads")
async def get_leads(
    assigned_to: Optional[int] = Query(default=None, description="按负责人筛选（销售越权查他人返回403）"),
    status: Optional[str] = Query(default=None, description="按商机状态筛选"),
    current_user: UserContext = Depends(get_current_user),
):
    data = await query_sales_leads(current_user, assigned_to=assigned_to, status_filter=status)
    return {"code": 0, "message": "ok", "data": data}


@router.get("/leads/overdue")
async def get_overdue_leads(
    days: int = Query(default=7, ge=1, description="超期未跟进天数阈值"),
    current_user: UserContext = Depends(get_current_user),
):
    data = await scan_overdue_leads(current_user, overdue_days=days)
    return {"code": 0, "message": "ok", "data": data}


@router.get("/holiday-notices")
async def list_holiday_notices(current_user: UserContext = Depends(get_current_user)):
    data = await query_holiday_notices()
    return {"code": 0, "message": "ok", "data": data}


@router.post("/holiday-notices/{notice_id}/confirm")
async def confirm_notice(
    notice_id: int,
    current_user: UserContext = Depends(get_current_user),
):
    data = await confirm_holiday_receipt(current_user, notice_id)
    return {"code": 0, "message": "ok", "data": data}


@router.get("/holiday-notices/{notice_id}/stats")
async def notice_receipt_stats(
    notice_id: int,
    current_user: UserContext = Depends(get_current_user),
):
    data = await get_holiday_receipt_stats(current_user, notice_id)
    return {"code": 0, "message": "ok", "data": data}