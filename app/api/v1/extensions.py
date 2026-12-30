"""补全包 2/3/4/5 全量治理与业务闭环路由。"""

from typing import Any, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from app.core.auth import get_current_user
from app.schemas.auth import UserContext
from app.services.approval.approval_service import (
    execute_approval_action,
    list_pending_approvals,
    pop_unread_notifications,
)
from app.services.notification.dispatcher import (
    list_my_notifications,
    mark_notification_read,
    run_all_proactive_scans,
)
from app.services.ops.pack2_extensions import (
    add_lead_follow_up,
    attempt_modify_performance_score,
    create_holiday_notice,
    submit_performance_appeal,
    submit_performance_score,
)
from app.services.rules.rule_admin_service import (
    cancel_my_requisition,
    export_sales_leads_admin,
    finance_approve_expense,
    list_expense_rules,
    publish_new_expense_rule_version,
    resolve_approval_workflow,
)

router = APIRouter(prefix="/api/v1", tags=["平台治理与业务闭环扩展接口"])


class HolidayNoticeCreateBody(BaseModel):
    title: str = Field(min_length=2, max_length=200)
    holiday_name: str = Field(min_length=1, max_length=50)
    start_date: str = Field(description="YYYY-MM-DD")
    end_date: str = Field(description="YYYY-MM-DD")
    workday_arrangement: str = Field(default="无调休补班")
    notice_content: str = Field(min_length=2)
    confirm_deadline: Optional[str] = Field(default=None, description="YYYY-MM-DD HH:MM:SS")
    duty_schedules: list[dict[str, Any]] = Field(default_factory=list)


class LeadFollowUpBody(BaseModel):
    follow_up_type: Literal["phone", "email", "visit", "wechat", "demo"] = "phone"
    content: str = Field(min_length=2, max_length=1000)
    outcome: Optional[Literal["positive", "neutral", "negative", "no_answer"]] = "positive"
    next_action: Optional[str] = None
    next_follow_up: Optional[str] = Field(default=None, description="YYYY-MM-DD HH:MM:SS")


class PerformanceScoreBody(BaseModel):
    user_id: int = Field(gt=0)
    period: str = Field(description="如 2025-Q3")
    score: int = Field(ge=0, le=100)
    reviewer_comment: str = Field(min_length=2, max_length=1000)
    rank_in_dept: Optional[int] = None


class PerformanceAppealBody(BaseModel):
    performance_id: int = Field(gt=0)
    appeal_reason: str = Field(min_length=2, max_length=1000)


class ApprovalActionBody(BaseModel):
    business_type: Literal["leave", "clock_correction", "requisition", "expense"]
    business_id: int = Field(gt=0)
    action: Literal["approve", "reject"]
    comment: str = Field(default="", max_length=500)


class ExpenseRulePublishBody(BaseModel):
    max_amount: float = Field(gt=0)
    effective_date: str = Field(description="YYYY-MM-DD，必须晚于旧版生效日")
    change_reason: str = Field(min_length=2, max_length=300)


class FinanceApproveBody(BaseModel):
    action: Literal["approve", "reject"] = "approve"
    comment: str = Field(default="", max_length=300)


# -------------------- 补全包 2 接口 --------------------
@router.post("/holiday-notices")
async def publish_holiday_notice(
    payload: HolidayNoticeCreateBody,
    current_user: UserContext = Depends(get_current_user),
):
    data = await create_holiday_notice(
        user=current_user,
        title=payload.title,
        holiday_name=payload.holiday_name,
        start_date=payload.start_date,
        end_date=payload.end_date,
        workday_arrangement=payload.workday_arrangement,
        notice_content=payload.notice_content,
        confirm_deadline=payload.confirm_deadline,
        duty_schedules=payload.duty_schedules,
    )
    return {"code": 0, "message": "ok", "data": data}


@router.post("/leads/{lead_id}/follow-ups")
async def create_lead_follow_up(
    lead_id: int,
    payload: LeadFollowUpBody,
    current_user: UserContext = Depends(get_current_user),
):
    data = await add_lead_follow_up(
        user=current_user,
        lead_id=lead_id,
        follow_up_type=payload.follow_up_type,
        content=payload.content,
        outcome=payload.outcome,
        next_action=payload.next_action,
        next_follow_up=payload.next_follow_up,
    )
    return {"code": 0, "message": "ok", "data": data}


@router.post("/performance/score")
async def create_performance_score(
    payload: PerformanceScoreBody,
    current_user: UserContext = Depends(get_current_user),
):
    data = await submit_performance_score(
        user=current_user,
        target_user_id=payload.user_id,
        period=payload.period,
        score=payload.score,
        reviewer_comment=payload.reviewer_comment,
        rank_in_dept=payload.rank_in_dept,
    )
    return {"code": 0, "message": "ok", "data": data}


@router.put("/performance/score/{performance_id}")
async def modify_performance_score(
    performance_id: int,
    current_user: UserContext = Depends(get_current_user),
):
    await attempt_modify_performance_score(current_user, performance_id)
    return {"code": 0, "message": "ok"}


@router.post("/performance/appeal")
async def create_performance_appeal(
    payload: PerformanceAppealBody,
    current_user: UserContext = Depends(get_current_user),
):
    data = await submit_performance_appeal(
        user=current_user,
        performance_id=payload.performance_id,
        appeal_reason=payload.appeal_reason,
    )
    return {"code": 0, "message": "ok", "data": data}


# -------------------- 补全包 3 接口 --------------------
@router.get("/approvals/pending")
async def get_pending_approvals(current_user: UserContext = Depends(get_current_user)):
    return {"code": 0, "message": "ok", "data": await list_pending_approvals(current_user)}


@router.post("/approvals/action")
async def do_approval_action(
    payload: ApprovalActionBody,
    current_user: UserContext = Depends(get_current_user),
):
    data = await execute_approval_action(
        user=current_user,
        business_type=payload.business_type,
        business_id=payload.business_id,
        action=payload.action,
        comment=payload.comment,
    )
    return {"code": 0, "message": "ok", "data": data}


@router.get("/notifications/unread")
async def get_unread_notifications(current_user: UserContext = Depends(get_current_user)):
    return {"code": 0, "message": "ok", "data": await pop_unread_notifications(current_user)}


# -------------------- 补全包 4 接口 --------------------
@router.get("/admin/expense-rules")
async def get_admin_expense_rules(
    status_filter: Optional[str] = Query(default=None, alias="status"),
    city_tier: Optional[str] = Query(default=None),
    current_user: UserContext = Depends(get_current_user),
):
    rules = await list_expense_rules(current_user, status_filter=status_filter, city_tier=city_tier)
    return {"code": 0, "message": "ok", "data": {"total": len(rules), "rules": rules}}


@router.put("/rules/expense/{rule_id}")
async def update_expense_rule_version(
    rule_id: int,
    payload: ExpenseRulePublishBody,
    current_user: UserContext = Depends(get_current_user),
):
    data = await publish_new_expense_rule_version(
        user=current_user,
        rule_id=rule_id,
        max_amount=payload.max_amount,
        effective_date_str=payload.effective_date,
        change_reason=payload.change_reason,
    )
    return {"code": 0, "message": "规则版本已成功更新并广播热更新事件", "data": data}


@router.get("/rules/workflow/resolve")
async def preview_approval_workflow(
    business_type: Literal["requisition", "trip", "expense", "leave"] = Query(...),
    value: str = Query(..., description="金额/天数或行程范围"),
    current_user: UserContext = Depends(get_current_user),
):
    parsed: float | str = value
    try:
        parsed = float(value)
    except ValueError:
        pass
    return {"code": 0, "message": "ok", "data": await resolve_approval_workflow(business_type, parsed)}


@router.post("/supply/requisitions/{requisition_id}/cancel")
async def cancel_requisition(
    requisition_id: int,
    current_user: UserContext = Depends(get_current_user),
):
    return {"code": 0, "message": "ok", "data": await cancel_my_requisition(current_user, requisition_id)}


@router.post("/expense/{expense_id}/finance-approve")
async def finance_review_expense(
    expense_id: int,
    payload: FinanceApproveBody,
    current_user: UserContext = Depends(get_current_user),
):
    data = await finance_approve_expense(
        user=current_user,
        expense_id=expense_id,
        action=payload.action,
        comment=payload.comment,
    )
    return {"code": 0, "message": "ok", "data": data}


@router.get("/leads/export")
async def export_all_leads(current_user: UserContext = Depends(get_current_user)):
    return {"code": 0, "message": "ok", "data": await export_sales_leads_admin(current_user)}


# -------------------- 补全包 5 接口（07i02 第 22 步主动通知中心） --------------------
@router.get("/notifications")
async def query_my_notifications(
    unread_only: bool = Query(default=False, description="是否仅返回未读通知"),
    current_user: UserContext = Depends(get_current_user),
):
    return {"code": 0, "message": "ok", "data": await list_my_notifications(current_user, unread_only=unread_only)}


@router.post("/notifications/{notification_id}/read")
async def ack_notification_read(
    notification_id: int,
    current_user: UserContext = Depends(get_current_user),
):
    return {"code": 0, "message": "ok", "data": await mark_notification_read(current_user, notification_id)}


@router.post("/admin/notifications/run-scans")
async def trigger_proactive_scans(
    period: str = Query(default="2025-Q3"),
    current_user: UserContext = Depends(get_current_user),
):
    """管理员/HR 一键触发四大主动巡检扫描（审批超时催办 / 考勤异常 / 商机超期 / 绩效截止）。"""
    if current_user.role not in {"hr", "admin"}:
        raise HTTPException(status_code=403, detail="仅 HR 或管理员可手动触发全平台主动巡检扫描。")
    return {"code": 0, "message": "ok", "data": await run_all_proactive_scans(period=period)}