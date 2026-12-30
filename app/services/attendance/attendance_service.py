"""第 08~09 步 · 出勤与假勤管理领域服务（对应文档 07c01/07c02 & 文档 10）。

核心校验防线：
1. 考勤与假期余额严格按服务端 current_user.user_id 查询，绝不越权；
2. 请假前置双校验：假期余额不足拦截（400）+ 已有请假日期重叠拦截（400）；
3. 补卡仅限本人提交 + 当月补卡次数上限校验（<= 3 次/月）。
"""

from datetime import date, datetime
from typing import Any, Literal, Optional

from fastapi import HTTPException, status
from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel, Field
from sqlalchemy import text

from app.core.database import get_session_factory
from app.hermes.llm import create_qwen_model
from app.schemas.auth import UserContext

LEAVE_TYPE_CN = {
    "annual": "年假",
    "sick": "病假",
    "personal": "事假",
    "compensatory": "调休",
    "marriage": "婚假",
    "maternity": "产假",
    "bereavement": "丧假",
}

MAX_MONTHLY_CORRECTIONS = 3


class ParsedLeaveRequest(BaseModel):
    """从员工自然语言抽取的结构化请假参数。"""

    leave_type: Literal["annual", "sick", "personal", "compensatory"] = Field(
        default="personal", description="假别: annual年假 / sick病假 / personal事假 / compensatory调休"
    )
    start_time: Optional[str] = Field(
        default=None, description="开始时间 YYYY-MM-DD HH:MM:SS（全天默认 09:00:00）"
    )
    end_time: Optional[str] = Field(
        default=None, description="结束时间 YYYY-MM-DD HH:MM:SS（全天默认 18:00:00）"
    )
    duration: float = Field(default=1.0, gt=0, description="请假天数（最小 0.5 天）")
    reason: str = Field(default="个人事务", description="请假事由")


class ParsedClockCorrection(BaseModel):
    """从员工自然语言抽取的结构化补卡参数。"""

    correction_date: Optional[str] = Field(default=None, description="缺卡日期 YYYY-MM-DD")
    clock_type: Literal["in", "out"] = Field(default="out", description="补卡类型: in上班卡 / out下班卡")
    actual_time: str = Field(default="18:00:00", description="实际打卡时间 HH:MM:SS")
    reason: str = Field(default="忘记打卡", description="补卡原因")


async def _get_approver_id(department_id: int) -> int:
    factory = get_session_factory()
    async with factory() as session:
        res = await session.execute(
            text("SELECT manager_user_id FROM t_department WHERE department_id = :did"),
            {"did": department_id},
        )
        return int(res.scalar_one_or_none() or 1)


async def query_attendance_and_balance(user: UserContext) -> dict[str, Any]:
    """查询当前员工的打卡明细汇总 + 各类假期剩余额度。"""
    factory = get_session_factory()
    async with factory() as session:
        att_rows = (
            await session.execute(
                text(
                    """
                    SELECT date, clock_in_time, clock_out_time, status, work_hours, remark
                    FROM t_attendance
                    WHERE user_id = :uid
                    ORDER BY date DESC
                    LIMIT 15
                    """
                ),
                {"uid": user.user_id},
            )
        ).mappings().all()

        bal_rows = (
            await session.execute(
                text(
                    """
                    SELECT leave_type, total_days, used_days, remaining_days, year
                    FROM t_leave_balance
                    WHERE user_id = :uid
                    ORDER BY year DESC, leave_type ASC
                    """
                ),
                {"uid": user.user_id},
            )
        ).mappings().all()

    records = [
        {
            "date": str(r["date"]),
            "clock_in": str(r["clock_in_time"]) if r["clock_in_time"] else None,
            "clock_out": str(r["clock_out_time"]) if r["clock_out_time"] else None,
            "status": r["status"],
            "work_hours": float(r["work_hours"]) if r["work_hours"] is not None else 0.0,
            "remark": r["remark"],
        }
        for r in att_rows
    ]
    balances = [
        {
            "leave_type": r["leave_type"],
            "leave_name": LEAVE_TYPE_CN.get(r["leave_type"], r["leave_type"]),
            "total_days": float(r["total_days"]),
            "used_days": float(r["used_days"]),
            "remaining_days": float(r["remaining_days"]),
            "year": int(r["year"]),
        }
        for r in bal_rows
    ]

    abnormal = [r for r in records if r["status"] != "normal"]
    return {
        "user_name": user.name,
        "total_records": len(records),
        "abnormal_count": len(abnormal),
        "records": records,
        "leave_balances": balances,
    }


async def submit_leave_request(
    user: UserContext,
    leave_type: str,
    start_time: str,
    end_time: str,
    duration: float,
    reason: str,
) -> dict[str, Any]:
    """提交请假申请：余额强校验 -> 日期重叠强校验 -> 落库 t_leave_request。"""
    if duration <= 0:
        raise HTTPException(status_code=400, detail="请假天数必须大于 0")

    start_dt = datetime.fromisoformat(start_time)
    end_dt = datetime.fromisoformat(end_time)
    if end_dt <= start_dt:
        raise HTTPException(status_code=400, detail="请假结束时间必须晚于开始时间")

    factory = get_session_factory()
    async with factory() as session:
        # 1. 假期余额校验（对应文档 10 FT-AT-03）
        bal_res = await session.execute(
            text(
                """
                SELECT remaining_days FROM t_leave_balance
                WHERE user_id = :uid AND leave_type = :lt
                ORDER BY year DESC LIMIT 1
                """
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

        # 2. 日期交叉冲突校验（对应文档 10 AT-AT-02）
        conflict = (
            await session.execute(
                text(
                    """
                    SELECT id, start_time, end_time FROM t_leave_request
                    WHERE user_id = :uid
                      AND status IN ('pending', 'approved')
                      AND start_time < :end_dt
                      AND end_time > :start_dt
                    LIMIT 1
                    """
                ),
                {"uid": user.user_id, "start_dt": start_dt, "end_dt": end_dt},
            )
        ).first()
        if conflict is not None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"请假时间与已有请假单 #{conflict[0]} ({conflict[1]} ~ {conflict[2]}) 冲突，请勿重复提交。",
            )

        approver_id = await _get_approver_id(user.department_id)
        ins = await session.execute(
            text(
                """
                INSERT INTO t_leave_request
                    (user_id, leave_type, start_time, end_time, duration, reason, status, approver_id)
                VALUES
                    (:uid, :lt, :st, :et, :dur, :reason, 'pending', :approver_id)
                """
            ),
            {
                "uid": user.user_id,
                "lt": leave_type,
                "st": start_dt,
                "et": end_dt,
                "dur": duration,
                "reason": reason,
                "approver_id": approver_id,
            },
        )
        await session.commit()
        leave_id = int(ins.lastrowid)

    return {
        "leave_request_id": leave_id,
        "leave_type": leave_type,
        "leave_name": LEAVE_TYPE_CN.get(leave_type, leave_type),
        "start_time": start_time,
        "end_time": end_time,
        "duration": duration,
        "status": "pending",
        "approver_id": approver_id,
    }


async def submit_clock_correction(
    user: UserContext,
    correction_date: str,
    clock_type: Literal["in", "out"],
    actual_time: str,
    reason: str,
) -> dict[str, Any]:
    """提交本人补卡申请（强制当前用户 + 每月最多 3 次限额校验）。"""
    c_date = date.fromisoformat(correction_date)
    month_prefix = c_date.strftime("%Y-%m")

    factory = get_session_factory()
    async with factory() as session:
        cnt_res = await session.execute(
            text(
                """
                SELECT COUNT(*) FROM t_clock_correction
                WHERE user_id = :uid
                  AND DATE_FORMAT(correction_date, '%Y-%m') = :ym
                  AND status IN ('pending', 'approved')
                """
            ),
            {"uid": user.user_id, "ym": month_prefix},
        )
        used_cnt = int(cnt_res.scalar_one())
        if used_cnt >= MAX_MONTHLY_CORRECTIONS:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"{month_prefix} 当月补卡次数已达上限（{MAX_MONTHLY_CORRECTIONS} 次），无法继续申请。",
            )

        approver_id = await _get_approver_id(user.department_id)
        ins = await session.execute(
            text(
                """
                INSERT INTO t_clock_correction
                    (user_id, correction_date, clock_type, actual_time, reason, status, approver_id)
                VALUES
                    (:uid, :cdate, :ctype, :atime, :reason, 'pending', :approver_id)
                """
            ),
            {
                "uid": user.user_id,
                "cdate": c_date,
                "ctype": clock_type,
                "atime": actual_time,
                "reason": reason,
                "approver_id": approver_id,
            },
        )
        await session.commit()
        cid = int(ins.lastrowid)

    return {
        "correction_id": cid,
        "correction_date": correction_date,
        "clock_type": clock_type,
        "actual_time": actual_time,
        "status": "pending",
        "approver_id": approver_id,
    }


async def extract_leave_from_text(message: str) -> ParsedLeaveRequest:
    today_str = date.today().isoformat()
    llm = create_qwen_model(temperature=0.0).with_structured_output(
        ParsedLeaveRequest, method="function_calling"
    )
    return await llm.ainvoke(
        [
            SystemMessage(
                content=(
                    f"今天是 {today_str}。请从员工口语中提取请假参数。"
                    "若未明确说明具体日期，start_time 和 end_time 填 null；"
                    "上午请假为 09:00:00~12:00:00（0.5天），下午为 13:30:00~18:00:00（0.5天），全天为 09:00:00~18:00:00。"
                )
            ),
            HumanMessage(content=message),
        ]
    )


async def extract_clock_correction_from_text(message: str) -> ParsedClockCorrection:
    today_str = date.today().isoformat()
    llm = create_qwen_model(temperature=0.0).with_structured_output(
        ParsedClockCorrection, method="function_calling"
    )
    return await llm.ainvoke(
        [
            SystemMessage(
                content=(
                    f"今天是 {today_str}。请从员工口语中提取补卡日期(YYYY-MM-DD)、"
                    "打卡类型(in上班卡/out下班卡)、实际时间(HH:MM:SS)和原因。"
                )
            ),
            HumanMessage(content=message),
        ]
    )