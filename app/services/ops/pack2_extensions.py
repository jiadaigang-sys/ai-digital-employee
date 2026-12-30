"""补全包 2 · 剩余业务写能力完整实现（严格对齐文档 06d / 06g / 06h & 文档 10 验收红线）。

包含：
1. HR 发布节假日通知 + 自动批量生成全员未读回执 + 值班表特别提醒（SA-HD-01 / AT-HD-02）
2. 销售线索跟进记录回填（写 t_lead_follow_up + 刷新 t_lead.last_follow_up）
3. 主管给直属下属绩效打分 + 已定稿防篡改 400 拦截 + 员工绩效申诉（SA-PF-02/03, AT-PF-05/06）
4. 统一通知投递日志落库 t_notification_log
"""

import json
from datetime import date, datetime
from typing import Any, Literal, Optional

from fastapi import HTTPException, status
from sqlalchemy import text

from app.core.database import get_session_factory
from app.schemas.auth import UserContext
from app.services.ops.business_ops_service import RedisCronScheduler
from app.services.performance.permission_service import record_audit_log


async def write_notification_log(
    scene: str,
    target_user_id: int,
    title: str,
    body: str,
    notif_status: str = "SENT",
) -> int:
    """沉淀通知投递记录至 MySQL t_notification_log（供审计与重试追踪）。"""
    factory = get_session_factory()
    async with factory() as session:
        res = await session.execute(
            text(
                """
                INSERT INTO t_notification_log
                    (scene, target_user_id, title, body, channel, status, sent_at)
                VALUES
                    (:scene, :uid, :title, :body, 'FEISHU', :st, :sent_at)
                """
            ),
            {
                "scene": scene,
                "uid": target_user_id,
                "title": title[:250],
                "body": body,
                "st": notif_status,
                "sent_at": datetime.now() if notif_status == "SENT" else None,
            },
        )
        await session.commit()
        return int(res.lastrowid)


# ==================== 1. HR 发布节假日通知 + 全员回执 + 值班提醒 ====================

async def create_holiday_notice(
    user: UserContext,
    title: str,
    holiday_name: str,
    start_date: str,
    end_date: str,
    workday_arrangement: str,
    notice_content: str,
    confirm_deadline: Optional[str] = None,
    duty_schedules: Optional[list[dict[str, Any]]] = None,
) -> dict[str, Any]:
    """仅 HR/admin 可发布：写主表 -> 批量生成全员未读回执 -> 写值班表并入 ZSET 提醒队列。"""
    if user.role not in {"hr", "admin"}:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="仅 HR 专员或系统管理员有权发布节假日通知。",
        )

    factory = get_session_factory()
    async with factory() as session:
        ins = await session.execute(
            text(
                """
                INSERT INTO t_holiday_notice
                    (title, holiday_name, start_date, end_date, confirm_deadline,
                     workday_arrangement, notice_content, status, created_by)
                VALUES
                    (:title, :hname, :sdate, :edate, :deadline, :workday, :content, 'published', :uid)
                """
            ),
            {
                "title": title,
                "hname": holiday_name,
                "sdate": date.fromisoformat(start_date),
                "edate": date.fromisoformat(end_date),
                "deadline": datetime.fromisoformat(confirm_deadline) if confirm_deadline else None,
                "workday": workday_arrangement,
                "content": notice_content,
                "uid": user.user_id,
            },
        )
        notice_id = int(ins.lastrowid)

        # 为全公司在职员工批量生成未读回执记录（confirmed=0）
        active_users = (
            await session.execute(
                text("SELECT user_id, department_id FROM t_user WHERE status = 'active'")
            )
        ).fetchall()
        for uid, _ in active_users:
            await session.execute(
                text(
                    "INSERT INTO t_notice_receipt (notice_id, user_id, confirmed) "
                    "VALUES (:nid, :uid, 0)"
                ),
                {"nid": notice_id, "uid": int(uid)},
            )

        # 若配置了节日值班人员，落库 t_duty_schedule
        duty_count = 0
        duty_user_ids: list[int] = []
        dept_map = {int(uid): int(did) for uid, did in active_users}
        for item in duty_schedules or []:
            duid = int(item["user_id"])
            await session.execute(
                text(
                    """
                    INSERT INTO t_duty_schedule
                        (notice_id, user_id, department_id, duty_date, duty_type, duty_shift, remark)
                    VALUES
                        (:nid, :uid, :did, :ddate, :dtype, :dshift, :remark)
                    """
                ),
                {
                    "nid": notice_id,
                    "uid": duid,
                    "did": int(item.get("department_id") or dept_map.get(duid, 1)),
                    "ddate": date.fromisoformat(item["duty_date"]),
                    "dtype": item.get("duty_type", "day"),
                    "dshift": item.get("duty_shift", "09:00-18:00"),
                    "remark": item.get("remark", "节假日值班特别提醒"),
                },
            )
            duty_count += 1
            duty_user_ids.append(duid)

        await session.commit()

    # 注册异步通知任务进 Redis ZSET 调度队列
    scheduler = RedisCronScheduler()
    task_info = await scheduler.schedule_task(
        task_type="HOLIDAY_NOTICE_PUSH",
        payload={
            "notice_id": notice_id,
            "title": title,
            "recipient_count": len(active_users),
            "duty_user_ids": duty_user_ids,
        },
        delay_seconds=0.0,
    )

    return {
        "notice_id": notice_id,
        "title": title,
        "recipient_count": len(active_users),
        "duty_schedule_count": duty_count,
        "scheduled_task_id": task_info["task_id"],
    }


# ==================== 2. 销售线索跟进记录回填 ====================

async def add_lead_follow_up(
    user: UserContext,
    lead_id: int,
    follow_up_type: Literal["phone", "email", "visit", "wechat", "demo"],
    content: str,
    outcome: Optional[Literal["positive", "neutral", "negative", "no_answer"]] = "positive",
    next_action: Optional[str] = None,
    next_follow_up: Optional[str] = None,
) -> dict[str, Any]:
    """销售回填客户跟进记录：校验归属权限 -> 写 t_lead_follow_up -> 更新 last_follow_up。"""
    if user.role not in {"sales", "manager", "admin"}:
        raise HTTPException(status_code=403, detail="仅销售、销售主管或管理员可回填线索跟进记录。")

    now = datetime.now()
    next_dt = datetime.fromisoformat(next_follow_up) if next_follow_up else None

    factory = get_session_factory()
    async with factory() as session:
        lead = (
            await session.execute(
                text("SELECT id, company_name, assigned_to FROM t_lead WHERE id = :lid"),
                {"lid": lead_id},
            )
        ).mappings().first()
        if lead is None:
            raise HTTPException(status_code=404, detail=f"销售线索 #{lead_id} 不存在")
        if user.role == "sales" and int(lead["assigned_to"]) != user.user_id:
            raise HTTPException(status_code=403, detail="您只能为自己名下的客户线索填写跟进记录！")

        ins = await session.execute(
            text(
                """
                INSERT INTO t_lead_follow_up
                    (lead_id, user_id, follow_up_type, content, outcome, next_action, next_follow_up)
                VALUES
                    (:lid, :uid, :ftype, :content, :outcome, :nact, :nfu)
                """
            ),
            {
                "lid": lead_id,
                "uid": user.user_id,
                "ftype": follow_up_type,
                "content": content,
                "outcome": outcome,
                "nact": next_action,
                "nfu": next_dt,
            },
        )
        fu_id = int(ins.lastrowid)

        await session.execute(
            text(
                "UPDATE t_lead SET last_follow_up = :now, next_follow_up = COALESCE(:nfu, next_follow_up) "
                "WHERE id = :lid"
            ),
            {"now": now, "nfu": next_dt, "lid": lead_id},
        )
        await session.commit()

    return {
        "follow_up_id": fu_id,
        "lead_id": lead_id,
        "company_name": lead["company_name"],
        "last_follow_up": now.isoformat(timespec="seconds"),
    }


# ==================== 3. 主管绩效打分 + 防篡改 + 员工绩效申诉 ====================

def _score_to_grade(score: int) -> str:
    if score >= 90:
        return "S"
    if score >= 80:
        return "A"
    if score >= 70:
        return "B"
    if score >= 60:
        return "C"
    return "D"


async def submit_performance_score(
    user: UserContext,
    target_user_id: int,
    period: str,
    score: int,
    reviewer_comment: str,
    rank_in_dept: Optional[int] = None,
) -> dict[str, Any]:
    """直属主管为下属录入绩效评分（非主管或跨部门直接 403，对齐 AT-PF-05 & SA-PF-02）。"""
    if user.role not in {"manager", "admin"}:
        await record_audit_log(
            user.user_id, "performance.score", "performance", str(target_user_id), "DENIED",
            {"reason": "非主管角色尝试录入绩效评分", "role": user.role},
        )
        raise HTTPException(status_code=403, detail="仅直属主管或管理员可录入下属绩效评分。")

    if not (0 <= score <= 100):
        raise HTTPException(status_code=400, detail="绩效评分必须在 0~100 之间")

    factory = get_session_factory()
    async with factory() as session:
        # 校验是否为直属管辖部门的下属
        if user.role == "manager":
            check_row = (
                await session.execute(
                    text(
                        """
                        SELECT u.user_id FROM t_user u
                        JOIN t_department d ON u.department_id = d.department_id
                        WHERE u.user_id = :tid AND d.manager_user_id = :mid
                        """
                    ),
                    {"tid": target_user_id, "mid": user.user_id},
                )
            ).first()
            if check_row is None:
                await record_audit_log(
                    user.user_id, "performance.score", "performance", str(target_user_id), "DENIED",
                    {"reason": "主管跨部门尝试给非直属员工打分"},
                )
                raise HTTPException(status_code=403, detail="该员工不是您的直属下属，无权为其打分！")

        # 检查同周期是否已评过分
        dup = (
            await session.execute(
                text(
                    "SELECT id FROM t_performance WHERE user_id = :tid AND period = :period LIMIT 1"
                ),
                {"tid": target_user_id, "period": period},
            )
        ).first()
        if dup is not None:
            raise HTTPException(status_code=400, detail=f"该员工 {period} 绩效已提交归档，不可重复打分。")

        grade = _score_to_grade(score)
        ins = await session.execute(
            text(
                """
                INSERT INTO t_performance
                    (user_id, period, score, grade, rank_in_dept, reviewer_comment, reviewer_id, status)
                VALUES
                    (:tid, :period, :score, :grade, :rank, :cmt, :rid, 'finalized')
                """
            ),
            {
                "tid": target_user_id,
                "period": period,
                "score": score,
                "grade": grade,
                "rank": rank_in_dept,
                "cmt": reviewer_comment,
                "rid": user.user_id,
            },
        )
        perf_id = int(ins.lastrowid)
        await session.commit()

    await record_audit_log(
        user.user_id, "performance.score", "performance", str(perf_id), "SUCCESS",
        {"target_user_id": target_user_id, "period": period, "grade": grade},
    )
    return {
        "performance_id": perf_id,
        "user_id": target_user_id,
        "period": period,
        "score": score,
        "grade": grade,
        "status": "finalized",
    }


async def attempt_modify_performance_score(
    user: UserContext, performance_id: int
) -> None:
    """绩效防篡改护栏（对齐 AT-PF-06 & SA-PF-03）：finalized 记录严禁直接修改！"""
    factory = get_session_factory()
    async with factory() as session:
        row = (
            await session.execute(
                text("SELECT id, status FROM t_performance WHERE id = :pid"),
                {"pid": performance_id},
            )
        ).mappings().first()
    if row is None:
        raise HTTPException(status_code=404, detail=f"绩效记录 #{performance_id} 不存在")
    if row["status"] == "finalized":
        await record_audit_log(
            user.user_id, "performance.modify_blocked", "performance", str(performance_id), "DENIED",
            {"reason": "尝试直接篡改已归档绩效评分"},
        )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="评分提交归档后不可直接修改，如需复核调整请走绩效申诉流程！",
        )


async def submit_performance_appeal(
    user: UserContext, performance_id: int, appeal_reason: str
) -> dict[str, Any]:
    """员工提交本人绩效申诉（禁止替他人申诉），自动通知 HR 复核并写入审计日志。"""
    factory = get_session_factory()
    async with factory() as session:
        row = (
            await session.execute(
                text("SELECT id, user_id, period, grade, reviewer_id FROM t_performance WHERE id = :pid"),
                {"pid": performance_id},
            )
        ).mappings().first()
    if row is None:
        raise HTTPException(status_code=404, detail=f"绩效记录 #{performance_id} 不存在")
    if int(row["user_id"]) != user.user_id:
        raise HTTPException(status_code=403, detail="仅可针对本人绩效提交申诉！")

    await record_audit_log(
        user.user_id, "performance.appeal", "performance", str(performance_id), "SUCCESS",
        {"period": row["period"], "reason": appeal_reason[:200]},
    )
    # 通知 HR（user_id=10）介入复核
    notif_id = await write_notification_log(
        scene="PERFORMANCE_APPEAL",
        target_user_id=10,
        title=f"绩效申诉复核提醒：{user.name}（{row['period']}）",
        body=f"员工 {user.name} 对 {row['period']} 绩效（{row['grade']}级）提交申诉，理由：{appeal_reason}",
    )
    return {
        "appeal_status": "submitted",
        "performance_id": performance_id,
        "period": row["period"],
        "notification_log_id": notif_id,
        "message": "绩效申诉已提交，已通知 HR 负责人介入复核。",
    }