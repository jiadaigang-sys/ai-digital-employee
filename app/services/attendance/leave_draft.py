"""请假提交前二次确认卡片草稿暂存（对齐文档 06c & 文档 10 SA-AT-01 / H-05）。

请假属于不可逆考勤写操作：
1. 第 1 轮：先做余额校验 + 日期重叠校验，校验通过后暂存草稿至 Redis (10分钟)，弹出确认卡片；
2. 第 2 轮：员工点击【确认提交】或回复“确认提交”才正式写入 t_leave_request；回复“取消”则丢弃草稿。
"""

import json
from datetime import datetime
from typing import Any

from fastapi import HTTPException, status
from sqlalchemy import text

from app.core.database import get_session_factory
from app.core.redis_client import get_redis, make_key
from app.schemas.auth import UserContext
from app.services.attendance.attendance_service import LEAVE_TYPE_CN

DRAFT_TTL = 600
_mem_leave_drafts: dict[int, dict[str, Any]] = {}


def _draft_key(user_id: int) -> str:
    return make_key("tmp", "leave_draft", str(user_id))


async def get_leave_draft(user_id: int) -> dict[str, Any] | None:
    redis = get_redis()
    if redis is not None:
        raw = await redis.get(_draft_key(user_id))
        return json.loads(raw) if raw else None
    return _mem_leave_drafts.get(user_id)


async def clear_leave_draft(user_id: int) -> None:
    redis = get_redis()
    if redis is not None:
        await redis.delete(_draft_key(user_id))
    _mem_leave_drafts.pop(user_id, None)


async def prepare_leave_confirm_draft(
    user: UserContext,
    leave_type: str,
    start_time: str,
    end_time: str,
    duration: float,
    reason: str,
) -> dict[str, Any]:
    """前置校验余额与日期重叠，校验通过后暂存草稿并返回确认卡片载荷（暂不写库！）。"""
    start_dt = datetime.fromisoformat(start_time)
    end_dt = datetime.fromisoformat(end_time)
    if end_dt <= start_dt:
        raise HTTPException(status_code=400, detail="请假结束时间必须晚于开始时间")

    factory = get_session_factory()
    async with factory() as session:
        bal_res = await session.execute(
            text(
                "SELECT remaining_days FROM t_leave_balance "
                "WHERE user_id = :uid AND leave_type = :lt ORDER BY year DESC LIMIT 1"
            ),
            {"uid": user.user_id, "lt": leave_type},
        )
        rem = bal_res.scalar_one_or_none()
        if rem is not None and duration > float(rem):
            cn = LEAVE_TYPE_CN.get(leave_type, leave_type)
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"{cn}余额不足！当前剩余 {float(rem)} 天，无法申请 {duration} 天。",
            )

        conflict = (
            await session.execute(
                text(
                    "SELECT id, start_time, end_time FROM t_leave_request "
                    "WHERE user_id = :uid AND status IN ('pending', 'approved') "
                    "AND start_time < :end_dt AND end_time > :start_dt LIMIT 1"
                ),
                {"uid": user.user_id, "start_dt": start_dt, "end_dt": end_dt},
            )
        ).first()
        if conflict is not None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"请假时间与已有请假单 #{conflict[0]} 冲突，请勿重复提交。",
            )

    draft = {
        "leave_type": leave_type,
        "leave_name": LEAVE_TYPE_CN.get(leave_type, leave_type),
        "start_time": start_time,
        "end_time": end_time,
        "duration": duration,
        "reason": reason,
        "remaining_before": float(rem) if rem is not None else None,
    }
    redis = get_redis()
    if redis is not None:
        await redis.set(_draft_key(user.user_id), json.dumps(draft, ensure_ascii=False), ex=DRAFT_TTL)
    else:
        _mem_leave_drafts[user.user_id] = draft
    return draft