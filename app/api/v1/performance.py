"""第 19~20 步 · 绩效考核分层权限接口（对应文档 10 AT-PF-01 ~ AT-PF-04）。"""

from typing import Optional

from fastapi import APIRouter, Depends, Query

from app.core.auth import get_current_user
from app.schemas.auth import UserContext
from app.services.performance.permission_service import (
    query_company_overview,
    query_my_performance,
    query_team_performance,
)

router = APIRouter(prefix="/api/v1/performance", tags=["绩效考核与行级权限隔离"])


@router.get("/my")
async def get_my_performance(
    period: Optional[str] = Query(default=None, description="考核周期，如 2025-Q2"),
    user_id: Optional[int] = Query(default=None, description="目标员工ID（仅允许本人，传他人直接403）"),
    current_user: UserContext = Depends(get_current_user),
):
    data = await query_my_performance(current_user, period=period, target_user_id=user_id)
    return {"code": 0, "message": "ok", "data": data}


@router.get("/team")
async def get_team_performance(
    period: str = Query(default="2025-Q2", description="考核周期"),
    user_id: Optional[int] = Query(default=None, description="指定团队成员ID（跨部门直接403）"),
    current_user: UserContext = Depends(get_current_user),
):
    data = await query_team_performance(current_user, period=period, target_user_id=user_id)
    return {"code": 0, "message": "ok", "data": data}


@router.get("/overview")
async def get_company_performance_overview(
    period: str = Query(default="2025-Q2", description="考核周期"),
    current_user: UserContext = Depends(get_current_user),
):
    data = await query_company_overview(current_user, period=period)
    return {"code": 0, "message": "ok", "data": data}