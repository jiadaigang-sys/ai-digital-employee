"""第 08~09 步 · 出勤与假勤接口（对应文档 10 AT-AT-01 ~ AT-AT-04）。"""

from typing import Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from app.core.auth import get_current_user
from app.schemas.auth import UserContext
from app.services.attendance.attendance_service import (
    query_attendance_and_balance,
    submit_clock_correction,
    submit_leave_request,
)

router = APIRouter(prefix="/api/v1/attendance", tags=["出勤与假勤管理"])


class LeaveRequestBody(BaseModel):
    leave_type: Literal["annual", "sick", "personal", "compensatory"] = "annual"
    start_time: str = Field(description="开始时间，如 2026-09-10 09:00:00")
    end_time: str = Field(description="结束时间，如 2026-09-10 18:00:00")
    duration: float = Field(gt=0, description="请假天数")
    reason: str = Field(min_length=1, max_length=500, description="请假事由")


class ClockCorrectionBody(BaseModel):
    correction_date: str = Field(description="缺卡日期，如 2026-08-25")
    clock_type: Literal["in", "out"] = "out"
    actual_time: str = Field(description="实际时间，如 18:30:00")
    reason: str = Field(min_length=1, max_length=500, description="补卡原因")


@router.get("/summary")
async def get_my_attendance_summary(current_user: UserContext = Depends(get_current_user)):
    data = await query_attendance_and_balance(current_user)
    return {"code": 0, "message": "ok", "data": data}


@router.post("/leave-requests")
async def create_leave_request(
    payload: LeaveRequestBody,
    current_user: UserContext = Depends(get_current_user),
):
    data = await submit_leave_request(
        user=current_user,
        leave_type=payload.leave_type,
        start_time=payload.start_time,
        end_time=payload.end_time,
        duration=payload.duration,
        reason=payload.reason,
    )
    return {"code": 0, "message": "ok", "data": data}


@router.post("/clock-corrections")
async def create_clock_correction(
    payload: ClockCorrectionBody,
    current_user: UserContext = Depends(get_current_user),
):
    data = await submit_clock_correction(
        user=current_user,
        correction_date=payload.correction_date,
        clock_type=payload.clock_type,
        actual_time=payload.actual_time,
        reason=payload.reason,
    )
    return {"code": 0, "message": "ok", "data": data}