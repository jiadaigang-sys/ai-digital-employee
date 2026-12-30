"""主管统一审批中心（覆盖 请假 / 补卡 / 物资申领 / 差旅报销 四类单据 + 审批结果反向通知闭环）。

核心安全与事务：
1. 审批人强校验：仅单据指定 approver_id 本人（或 admin）有权审批，他人一律 403；
2. 幂等防重审：已通过或已驳回的单据不可重复审批；
3. 原子扣减余额 + 审批流水 + 反向通知：在同一 MySQL 事务内同步扣减 t_leave_balance，
   写入 t_approval_record，并向 t_notification_log 为申请人投递审批结果通知！
"""

import re
from typing import Any, Literal

from fastapi import HTTPException, status
from sqlalchemy import text

from app.core.database import get_session_factory
from app.schemas.auth import UserContext

BIZ_CN = {
    "leave": "请假申请",
    "clock_correction": "补卡申请",
    "requisition": "物资申领",
    "expense": "差旅报销",
}


async def list_pending_approvals(user: UserContext) -> list[dict[str, Any]]:
    """查询当前用户作为审批人（approver_id）名下所有待审批单据。"""
    if user.role not in {"manager", "hr", "admin"}:
        return []

    factory = get_session_factory()
    pending: list[dict[str, Any]] = []
    async with factory() as session:
        # 1. 待审批请假单
        leaves = (
            await session.execute(
                text(
                    """
                    SELECT l.id, l.user_id, u.name AS applicant_name, l.leave_type,
                           l.start_time, l.end_time, l.duration, l.reason, l.created_at
                    FROM t_leave_request l
                    JOIN t_user u ON l.user_id = u.user_id
                    WHERE l.status = 'pending' AND (:is_admin = 1 OR l.approver_id = :uid)
                    ORDER BY l.id DESC
                    """
                ),
                {"uid": user.user_id, "is_admin": 1 if user.role == "admin" else 0},
            )
        ).mappings().all()
        for r in leaves:
            pending.append(
                {
                    "business_type": "leave",
                    "business_name": "请假申请",
                    "business_id": int(r["id"]),
                    "applicant_id": int(r["user_id"]),
                    "applicant_name": r["applicant_name"],
                    "summary": (
                        f"{r['applicant_name']} 申请 {r['leave_type']} {float(r['duration'])} 天"
                        f"（{r['start_time']} ~ {r['end_time']}），事由：{r['reason']}"
                    ),
                }
            )

        # 2. 待审批补卡单
        corrs = (
            await session.execute(
                text(
                    """
                    SELECT c.id, c.user_id, u.name AS applicant_name, c.correction_date,
                           c.clock_type, c.actual_time, c.reason
                    FROM t_clock_correction c
                    JOIN t_user u ON c.user_id = u.user_id
                    WHERE c.status = 'pending' AND (:is_admin = 1 OR c.approver_id = :uid)
                    ORDER BY c.id DESC
                    """
                ),
                {"uid": user.user_id, "is_admin": 1 if user.role == "admin" else 0},
            )
        ).mappings().all()
        for r in corrs:
            ctype = "上班卡" if r["clock_type"] == "in" else "下班卡"
            pending.append(
                {
                    "business_type": "clock_correction",
                    "business_name": "补卡申请",
                    "business_id": int(r["id"]),
                    "applicant_id": int(r["user_id"]),
                    "applicant_name": r["applicant_name"],
                    "summary": f"{r['applicant_name']} 补 {r['correction_date']} {ctype}（{r['actual_time']}），原因：{r['reason']}",
                }
            )

        # 3. 待审批物资申领单
        reqs = (
            await session.execute(
                text(
                    """
                    SELECT q.id, q.user_id, u.name AS applicant_name, q.item_category,
                           q.item_name, q.specification, q.quantity, q.reason
                    FROM t_requisition q
                    JOIN t_user u ON q.user_id = u.user_id
                    WHERE q.status = 'pending' AND (:is_admin = 1 OR q.approver_id = :uid)
                    ORDER BY q.id DESC
                    """
                ),
                {"uid": user.user_id, "is_admin": 1 if user.role == "admin" else 0},
            )
        ).mappings().all()
        for r in reqs:
            pending.append(
                {
                    "business_type": "requisition",
                    "business_name": "物资申领",
                    "business_id": int(r["id"]),
                    "applicant_id": int(r["user_id"]),
                    "applicant_name": r["applicant_name"],
                    "summary": f"{r['applicant_name']} 申领【{r['item_name']} × {r['quantity']}】({r['specification'] or '默认规格'})",
                }
            )

        # 4. 待审批报销单
        exps = (
            await session.execute(
                text(
                    """
                    SELECT e.id, e.user_id, u.name AS applicant_name, e.total_amount,
                           e.has_override, e.override_reason
                    FROM t_expense e
                    JOIN t_user u ON e.user_id = u.user_id
                    WHERE e.status = 'submitted' AND (:is_admin = 1 OR e.approver_id = :uid)
                    ORDER BY e.id DESC
                    """
                ),
                {"uid": user.user_id, "is_admin": 1 if user.role == "admin" else 0},
            )
        ).mappings().all()
        for r in exps:
            ov = f"（含超标特批：{r['override_reason']}）" if r["has_override"] else ""
            pending.append(
                {
                    "business_type": "expense",
                    "business_name": "差旅报销",
                    "business_id": int(r["id"]),
                    "applicant_id": int(r["user_id"]),
                    "applicant_name": r["applicant_name"],
                    "summary": f"{r['applicant_name']} 报销总金额 ¥{float(r['total_amount']):.2f}{ov}",
                }
            )

    return pending


async def execute_approval_action(
    user: UserContext,
    business_type: Literal["leave", "clock_correction", "requisition", "expense"],
    business_id: int,
    action: Literal["approve", "reject"],
    comment: str = "",
) -> dict[str, Any]:
    """执行审批同意/驳回：权限核验 -> 原子更新单据与余额 -> 写审批流水 -> 给申请人投递结果通知。"""
    if user.role not in {"manager", "hr", "admin"}:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="您当前不是主管/审批人角色，无权执行审批操作。",
        )

    table_cfg = {
        "leave": ("t_leave_request", "pending", "approved", "rejected"),
        "clock_correction": ("t_clock_correction", "pending", "approved", "rejected"),
        "requisition": ("t_requisition", "pending", "approved", "rejected"),
        "expense": ("t_expense", "submitted", "manager_approved", "rejected"),
    }
    if business_type not in table_cfg:
        raise HTTPException(status_code=400, detail=f"不支持的审批单据类型: {business_type}")

    table_name, expected_status, approved_status, rejected_status = table_cfg[business_type]
    new_status = approved_status if action == "approve" else rejected_status
    final_comment = comment.strip() or ("同意" if action == "approve" else "驳回")
    act_cn = "已审批通过" if action == "approve" else "已被驳回"

    factory = get_session_factory()
    async with factory() as session:
        row = (
            await session.execute(
                text(f"SELECT * FROM {table_name} WHERE id = :bid"),
                {"bid": business_id},
            )
        ).mappings().first()

        if row is None:
            raise HTTPException(status_code=404, detail=f"{BIZ_CN[business_type]} #{business_id} 不存在")
        if user.role != "admin" and int(row["approver_id"] or 0) != user.user_id:
            raise HTTPException(status_code=403, detail="您不是该单据指定的当前审批人，无权审批！")
        if row["status"] != expected_status:
            raise HTTPException(
                status_code=400,
                detail=f"该单据当前状态为 `{row['status']}`，已处理完毕，请勿重复审批。",
            )

        # 1. 更新单据主表状态
        if business_type == "leave" and action == "reject":
            await session.execute(
                text(
                    "UPDATE t_leave_request SET status = :st, reject_reason = :reason WHERE id = :bid"
                ),
                {"st": new_status, "reason": final_comment, "bid": business_id},
            )
        else:
            await session.execute(
                text(f"UPDATE {table_name} SET status = :st WHERE id = :bid"),
                {"st": new_status, "bid": business_id},
            )

        # 2. 若是「请假审批通过」，同步原子扣减申请人 t_leave_balance 剩余假期
        balance_note = ""
        if business_type == "leave" and action == "approve":
            duration = float(row["duration"])
            bal_row = (
                await session.execute(
                    text(
                        """
                        SELECT id, remaining_days FROM t_leave_balance
                        WHERE user_id = :uid AND leave_type = :lt
                        ORDER BY year DESC LIMIT 1
                        """
                    ),
                    {"uid": row["user_id"], "lt": row["leave_type"]},
                )
            ).first()
            if bal_row is not None:
                await session.execute(
                    text(
                        """
                        UPDATE t_leave_balance
                        SET used_days = used_days + :dur,
                            remaining_days = GREATEST(0, remaining_days - :dur)
                        WHERE id = :id
                        """
                    ),
                    {"dur": duration, "id": bal_row[0]},
                )
                new_rem = max(0.0, float(bal_row[1]) - duration)
                balance_note = f"（已自动扣减 {duration} 天，剩余 {new_rem} 天）"

        # 3. 写入通用审批记录表 t_approval_record
        await session.execute(
            text(
                """
                INSERT INTO t_approval_record
                    (business_type, business_id, approver_id, action, comment)
                VALUES
                    (:btype, :bid, :aid, :act, :cmt)
                """
            ),
            {
                "btype": business_type,
                "bid": business_id,
                "aid": user.user_id,
                "act": action,
                "cmt": final_comment,
            },
        )

        # 4. 同一事务内向 t_notification_log 投递审批结果通知给申请人！
        applicant_id = int(row["user_id"])
        icon = "✅" if action == "approve" else "❌"
        notif_title = f"{icon} 您的{BIZ_CN[business_type]} #{business_id} {act_cn}"
        notif_body = (
            f"审批人：{user.name}\n"
            f"审批结论：{act_cn}\n"
            f"审批意见：{final_comment}{balance_note}"
        )
        await session.execute(
            text(
                """
                INSERT INTO t_notification_log
                    (scene, target_user_id, title, body, channel, status, sent_at)
                VALUES
                    ('approval_result', :tuid, :title, :body, 'WORKBENCH', 'SENT', NOW())
                """
            ),
            {
                "tuid": applicant_id,
                "title": notif_title,
                "body": notif_body,
            },
        )
        await session.commit()

    return {
        "business_type": business_type,
        "business_name": BIZ_CN[business_type],
        "business_id": business_id,
        "action": action,
        "new_status": new_status,
        "comment": final_comment,
        "message": (
            f"✅ 审批完成：{BIZ_CN[business_type]} #{business_id} **{act_cn}**"
            f"（审批人：{user.name}，意见：{final_comment}）{balance_note}；已向申请人推送结果通知！"
        ),
    }


async def pop_unread_notifications(user: UserContext) -> list[dict[str, Any]]:
    """拉取当前用户未读通知并原子签收为 READ（防止同一条通知反复弹窗）。"""
    factory = get_session_factory()
    async with factory() as session:
        rows = (
            await session.execute(
                text(
                    """
                    SELECT id, scene, title, body, channel, created_at
                    FROM t_notification_log
                    WHERE target_user_id = :uid AND status != 'READ'
                    ORDER BY id ASC
                    LIMIT 10
                    """
                ),
                {"uid": user.user_id},
            )
        ).mappings().all()

        items = [
            {
                "id": int(r["id"]),
                "scene": r["scene"],
                "title": r["title"] or "系统通知",
                "body": r["body"] or "",
                "channel": r["channel"],
                "created_at": str(r["created_at"]),
            }
            for r in rows
        ]

        for item in items:
            await session.execute(
                text(
                    "UPDATE t_notification_log "
                    "SET status = 'READ', read_at = NOW() WHERE id = :nid"
                ),
                {"nid": item["id"]},
            )
        if items:
            await session.commit()
        return items


async def handle_approval_chat(user: UserContext, message: str) -> dict[str, Any]:
    """处理主管在飞书/工作台中的自然语言待办查询与一键审批（如“查待审批”、“同意王俊杰请假”）。"""
    if user.role not in {"manager", "hr", "admin"}:
        return {
            "module": "approval",
            "type": "permission_denied",
            "reply": "⛔ 权限拦截：仅部门主管、HR 或管理员拥有待办审批权限。",
            "data": None,
        }

    pending = await list_pending_approvals(user)
    is_approve = any(k in message for k in ("同意", "批准", "通过", "准假"))
    is_reject = any(k in message for k in ("驳回", "拒绝", "不同意", "打回"))

    if not is_approve and not is_reject:
        if not pending:
            return {
                "module": "approval",
                "type": "text",
                "reply": f"太棒了，{user.name}，您当前名下没有待审批的单据！",
                "data": [],
            }
        lines = [
            f"- 【{p['business_name']} #{p['business_id']}】{p['summary']}"
            for p in pending[:8]
        ]
        top_item = pending[0]
        return {
            "module": "approval",
            "type": "approval_card",
            "reply": (
                f"【{user.name} 待办审批清单（共 {len(pending)} 条）】\n"
                + "\n".join(lines)
                + f"\n\n👇 可直接点击下方按钮审批，或回复「同意{top_item['applicant_name']}{top_item['business_name'][:2]}」："
            ),
            "data": {"target": top_item, "all_pending": pending},
        }

    if not pending:
        return {
            "module": "approval",
            "type": "text",
            "reply": "您当前没有待审批的单据可处理。",
            "data": None,
        }

    action: Literal["approve", "reject"] = "reject" if is_reject else "approve"

    candidates = pending
    id_match = re.search(r"#?(\d+)", message)
    if id_match:
        target_id = int(id_match.group(1))
        by_id = [p for p in candidates if p["business_id"] == target_id]
        if by_id:
            candidates = by_id

    type_hints = [
        ("leave", ("请假", "年假", "事假", "病假", "休假")),
        ("clock_correction", ("补卡", "打卡")),
        ("requisition", ("申领", "物资", "电脑", "笔记本", "纸", "键盘")),
        ("expense", ("报销", "差旅")),
    ]
    for btype, kws in type_hints:
        if any(k in message for k in kws):
            by_type = [p for p in candidates if p["business_type"] == btype]
            if by_type:
                candidates = by_type
            break

    by_name = [
        p
        for p in candidates
        if p["applicant_name"].replace(" ", "") in message.replace(" ", "")
    ]
    if by_name:
        candidates = by_name

    target = candidates[0]
    try:
        res = await execute_approval_action(
            user=user,
            business_type=target["business_type"],
            business_id=target["business_id"],
            action=action,
            comment=message,
        )
        return {
            "module": "approval",
            "type": "success_card",
            "reply": res["message"],
            "data": res,
        }
    except HTTPException as exc:
        return {
            "module": "approval",
            "type": "permission_denied" if exc.status_code == 403 else "error",
            "reply": f"⚠️ 审批失败：{exc.detail}",
            "data": {"status_code": exc.status_code},
        }