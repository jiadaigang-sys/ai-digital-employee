"""第 21 步（07i01）业务规则引擎管理 + 高危业务闭环（物资撤销 / 财务终审 / 线索导出）。

核心工程设计：
1. 规则时态版本追加写（严禁原地 UPDATE 金额！）：
   - SELECT ... FOR UPDATE 锁住旧版，强制把旧版置 inactive 且 expiry_date = 新生效日前一天；
   - 递增语义版本号（如 2.0 -> 3.0）追加新行；
   - 清理 Redis 缓存并通过 Pub/Sub 频道 `dep:rule:updated` 秒级广播热更新！
2. 审批流分档计算：严格使用白名单比较算子（<= / < / >= / > / =），绝不使用 eval() 防 RCE；
3. 业务权限红线：
   - 物资申领仅本人且 pending 状态可撤销（FT-MS-05）；
   - 报销财务复核仅财务部负责人（dept=6 manager）或 admin 可执行（SA-EX-07）；
   - 销售线索全量导出仅 admin 可执行且强制写审计日志（SA-SL-04）。
"""

import json
import logging
from datetime import date, timedelta
from typing import Any, Literal, Optional

from fastapi import HTTPException, status
from sqlalchemy import text

from app.core.database import get_session_factory
from app.core.redis_client import get_redis, make_key
from app.schemas.auth import UserContext

logger = logging.getLogger(__name__)

RULE_UPDATE_CHANNEL = "dep:rule:updated"
FINANCE_DEPT_ID = 6

# 白名单安全比较算子（彻底杜绝 eval() 远程代码执行漏洞）
SAFE_OPERATORS = {
    "<=": lambda a, b: a <= b,
    "<": lambda a, b: a < b,
    ">=": lambda a, b: a >= b,
    ">": lambda a, b: a > b,
    "=": lambda a, b: a == b,
}


def _bump_major_version(old_ver: str) -> str:
    try:
        major = int(str(old_ver).split(".")[0])
        return f"{major + 1}.0"
    except Exception:
        return "2.0"


async def list_expense_rules(
    user: UserContext,
    status_filter: Optional[str] = None,
    city_tier: Optional[str] = None,
) -> list[dict[str, Any]]:
    """查询当前及历史差旅报销规则列表（仅 hr / admin 可查看）。"""
    if user.role not in {"hr", "admin"}:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="仅 HR 或管理员可查看与管理差旅报销规则配置。",
        )

    sql = """
        SELECT id, rule_category, city_tier, position_level, expense_type,
               max_amount, effective_date, expiry_date, status, version
        FROM t_expense_rule
        WHERE 1=1
    """
    params: dict[str, Any] = {}
    if status_filter:
        sql += " AND status = :st"
        params["st"] = status_filter
    if city_tier:
        sql += " AND city_tier = :ct"
        params["ct"] = city_tier
    sql += " ORDER BY id ASC"

    factory = get_session_factory()
    async with factory() as session:
        rows = (await session.execute(text(sql), params)).mappings().all()

    return [
        {
            "id": int(r["id"]),
            "rule_category": r["rule_category"],
            "city_tier": r["city_tier"],
            "position_level": r["position_level"],
            "expense_type": r["expense_type"],
            "max_amount": float(r["max_amount"]),
            "effective_date": str(r["effective_date"]),
            "expiry_date": str(r["expiry_date"]) if r["expiry_date"] else None,
            "status": r["status"],
            "version": r["version"],
        }
        for r in rows
    ]


async def publish_new_expense_rule_version(
    user: UserContext,
    rule_id: int,
    max_amount: float,
    effective_date_str: str,
    change_reason: str,
) -> dict[str, Any]:
    """时态追加写发布新版报销规则 + 自动截止旧版 + Redis Pub/Sub 秒级广播热更新。"""
    if user.role not in {"hr", "admin"}:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="仅 HR 或系统管理员有权发布新版报销限额规则。",
        )

    new_eff = date.fromisoformat(effective_date_str)
    factory = get_session_factory()
    async with factory() as session:
        # 1. 行锁锁定旧版，消除并发修改导致的时间区间重叠
        old = (
            await session.execute(
                text("SELECT * FROM t_expense_rule WHERE id = :rid FOR UPDATE"),
                {"rid": rule_id},
            )
        ).mappings().first()

        if old is None:
            raise HTTPException(status_code=404, detail=f"报销规则 #{rule_id} 不存在")
        if old["status"] != "active":
            raise HTTPException(status_code=400, detail="仅可基于当前 active 生效版本的规则发布新版本")

        old_eff = (
            old["effective_date"]
            if isinstance(old["effective_date"], date)
            else date.fromisoformat(str(old["effective_date"])[:10])
        )
        if new_eff <= old_eff:
            raise HTTPException(
                status_code=400,
                detail=f"新版生效日期 ({new_eff}) 必须晚于旧版生效日期 ({old_eff})，避免时间窗口重叠！",
            )

        old_expiry = new_eff - timedelta(days=1)
        new_version = _bump_major_version(old["version"])

        # 2. 旧版置为 inactive 并自动截断失效日期为「新生效日前一天」（保留历史回溯快照）
        await session.execute(
            text(
                "UPDATE t_expense_rule SET status = 'inactive', expiry_date = :exp WHERE id = :rid"
            ),
            {"exp": old_expiry, "rid": rule_id},
        )

        # 3. 追加插入新版本（绝不原地覆盖旧金额）
        res = await session.execute(
            text(
                """
                INSERT INTO t_expense_rule
                    (rule_category, city_tier, position_level, expense_type,
                     max_amount, effective_date, expiry_date, status, version)
                VALUES
                    (:cat, :ct, :pl, :et, :amt, :eff, NULL, 'active', :ver)
                """
            ),
            {
                "cat": old["rule_category"],
                "ct": old["city_tier"],
                "pl": old["position_level"],
                "et": old["expense_type"],
                "amt": max_amount,
                "eff": new_eff,
                "ver": new_version,
            },
        )
        new_rule_id = int(res.lastrowid)

        # 4. 写审计日志
        await session.execute(
            text(
                """
                INSERT INTO t_audit_log
                    (user_id, action, resource_type, resource_id, result, detail)
                VALUES
                    (:uid, 'expense_rule_publish', 't_expense_rule', :rid, 'SUCCESS', :detail)
                """
            ),
            {
                "uid": user.user_id,
                "rid": str(new_rule_id),
                "detail": json.dumps(
                    {
                        "old_rule_id": rule_id,
                        "old_amount": float(old["max_amount"]),
                        "new_amount": max_amount,
                        "new_version": new_version,
                        "reason": change_reason,
                    },
                    ensure_ascii=False,
                ),
            },
        )
        await session.commit()

    # 5. 秒级清理 Redis 规则缓存 + 发布 Pub/Sub 热重载广播事件
    redis = get_redis()
    if redis is not None:
        await redis.delete(make_key("rule", "expense"))
        await redis.publish(RULE_UPDATE_CHANNEL, "expense")
        logger.info("已向频道 %s 广播规则热更新事件 (rule_id=%s -> %s)", RULE_UPDATE_CHANNEL, rule_id, new_rule_id)

    return {
        "old_rule_id": rule_id,
        "old_expiry_date": str(old_expiry),
        "new_rule_id": new_rule_id,
        "version": new_version,
        "effective_date": str(new_eff),
        "max_amount": max_amount,
        "status": "active",
        "broadcast_channel": RULE_UPDATE_CHANNEL,
    }


async def resolve_approval_workflow(
    business_type: str, metric_value: float | str
) -> dict[str, Any]:
    """按 t_approval_workflow 表 + 白名单算子计算单据命中的最高分档审批链（单链覆盖原则）。"""
    factory = get_session_factory()
    async with factory() as session:
        rows = (
            await session.execute(
                text(
                    """
                    SELECT id, condition_field, condition_operator, condition_value,
                           approval_level, approver_role, description, version
                    FROM t_approval_workflow
                    WHERE business_type = :bt AND status = 'active'
                    ORDER BY approval_level ASC, id ASC
                    """
                ),
                {"bt": business_type},
            )
        ).mappings().all()

    matched: list[dict[str, Any]] = []
    for r in rows:
        op = SAFE_OPERATORS.get(r["condition_operator"])
        if not op:
            continue
        if isinstance(metric_value, (int, float)):
            try:
                ok = op(float(metric_value), float(r["condition_value"]))
            except ValueError:
                ok = False
        else:
            ok = op(str(metric_value), str(r["condition_value"]))
        if ok:
            matched.append(dict(r))

    if not matched:
        return {"business_type": business_type, "approval_level": 1, "approver_role": "manager", "description": "默认直属主管审批"}

    # 单链覆盖：取命中的最高层级分档（若同级存在多档，优先阈值最贴近者）
    if isinstance(metric_value, (int, float)):
        # 若命中 '>' 分档取最高级；否则取最小满足的 '<=' 分档
        gt_matches = [m for m in matched if m["condition_operator"] in (">", ">=")]
        chosen = max(gt_matches, key=lambda x: (int(x["approval_level"]), float(x["condition_value"]))) if gt_matches else min(
            matched, key=lambda x: (int(x["approval_level"]), float(x["condition_value"]))
        )
    else:
        chosen = matched[-1]

    return {
        "workflow_id": int(chosen["id"]),
        "business_type": business_type,
        "approval_level": int(chosen["approval_level"]),
        "approver_role": chosen["approver_role"],
        "description": chosen["description"],
        "version": chosen["version"],
    }


async def cancel_my_requisition(user: UserContext, requisition_id: int) -> dict[str, Any]:
    """物资申领审批中撤销（对齐 FT-MS-05）：仅申请人本人、仅 pending 状态可撤销。"""
    factory = get_session_factory()
    async with factory() as session:
        row = (
            await session.execute(
                text("SELECT id, user_id, item_name, status FROM t_requisition WHERE id = :rid"),
                {"rid": requisition_id},
            )
        ).mappings().first()

        if row is None:
            raise HTTPException(status_code=404, detail=f"物资申领单 #{requisition_id} 不存在")
        if int(row["user_id"]) != user.user_id and user.role != "admin":
            raise HTTPException(status_code=403, detail="无权撤销他人的物资申领单！")
        if row["status"] != "pending":
            raise HTTPException(
                status_code=400,
                detail=f"申领单 #{requisition_id} 当前状态为 `{row['status']}`，已进入后续环节不可撤销！",
            )

        await session.execute(
            text("UPDATE t_requisition SET status = 'cancelled' WHERE id = :rid"),
            {"rid": requisition_id},
        )
        await session.commit()

    return {
        "requisition_id": requisition_id,
        "item_name": row["item_name"],
        "status": "cancelled",
        "message": f"已成功撤销审批中的物资申领单 #{requisition_id}（{row['item_name']}）。",
    }


async def finance_approve_expense(
    user: UserContext,
    expense_id: int,
    action: Literal["approve", "reject"],
    comment: str = "",
) -> dict[str, Any]:
    """差旅报销财务终审与打款确认（对齐 SA-EX-07）：仅财务部负责人(dept=6)或 admin 可执行。"""
    is_finance_head = user.department_id == FINANCE_DEPT_ID and user.role == "manager"
    if not (is_finance_head or user.role == "admin"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="权限拦截：报销财务复核与打款确认仅限财务部负责人或系统管理员执行！",
        )

    factory = get_session_factory()
    async with factory() as session:
        row = (
            await session.execute(
                text("SELECT id, user_id, total_amount, status FROM t_expense WHERE id = :eid"),
                {"eid": expense_id},
            )
        ).mappings().first()
        if row is None:
            raise HTTPException(status_code=404, detail=f"报销单 #{expense_id} 不存在")
        if row["status"] not in ("submitted", "manager_approved"):
            raise HTTPException(
                status_code=400,
                detail=f"报销单 #{expense_id} 当前状态为 `{row['status']}`，无需重复财务复核。",
            )

        new_status = "finance_approved" if action == "approve" else "rejected"
        final_comment = comment.strip() or ("财务复核通过，准予打款" if action == "approve" else "财务退回")
        await session.execute(
            text("UPDATE t_expense SET status = :st, approver_id = :aid WHERE id = :eid"),
            {"st": new_status, "aid": user.user_id, "eid": expense_id},
        )
        await session.execute(
            text(
                """
                INSERT INTO t_approval_record (business_type, business_id, approver_id, action, comment)
                VALUES ('expense', :eid, :aid, :act, :cmt)
                """
            ),
            {"eid": expense_id, "aid": user.user_id, "act": action, "cmt": final_comment},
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
                "tuid": int(row["user_id"]),
                "title": f"{'✅' if action == 'approve' else '❌'} 您的差旅报销单 #{expense_id} 财务复核{'通过' if action == 'approve' else '被退回'}",
                "body": f"财务复核人：{user.name}\n报销金额：¥{float(row['total_amount']):.2f}\n意见：{final_comment}",
            },
        )
        await session.commit()

    return {
        "expense_id": expense_id,
        "new_status": new_status,
        "reviewer": user.name,
        "comment": final_comment,
    }


async def export_sales_leads_admin(user: UserContext) -> dict[str, Any]:
    """全量销售线索导出（对齐 SA-SL-04 / AT-SL-04）：仅管理员可导出，成功/拦截均强制写审计日志。"""
    factory = get_session_factory()
    if user.role != "admin":
        async with factory() as session:
            await session.execute(
                text(
                    """
                    INSERT INTO t_audit_log (user_id, action, resource_type, resource_id, result, detail)
                    VALUES (:uid, 'leads_export', 't_lead', 'ALL', 'DENIED', :detail)
                    """
                ),
                {"uid": user.user_id, "detail": json.dumps({"role": user.role}, ensure_ascii=False)},
            )
            await session.commit()
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="权限拦截：仅系统管理员可导出销售线索数据，本次越权尝试已记入审计日志！",
        )

    async with factory() as session:
        rows = (
            await session.execute(
                text(
                    """
                    SELECT id, company_name, contact_name, contact_phone, budget,
                           status, priority, assigned_to, last_follow_up
                    FROM t_lead ORDER BY id ASC
                    """
                )
            )
        ).mappings().all()
        leads = [
            {
                "id": int(r["id"]),
                "company_name": r["company_name"],
                "contact_name": r["contact_name"],
                "contact_phone": r["contact_phone"],
                "budget": float(r["budget"]) if r["budget"] is not None else None,
                "status": r["status"],
                "priority": r["priority"],
                "assigned_to": int(r["assigned_to"]),
                "last_follow_up": str(r["last_follow_up"]) if r["last_follow_up"] else None,
            }
            for r in rows
        ]
        await session.execute(
            text(
                """
                INSERT INTO t_audit_log (user_id, action, resource_type, resource_id, result, detail)
                VALUES (:uid, 'leads_export', 't_lead', 'ALL', 'SUCCESS', :detail)
                """
            ),
            {"uid": user.user_id, "detail": json.dumps({"exported_count": len(leads)}, ensure_ascii=False)},
        )
        await session.commit()

    return {"exported_by": user.name, "total": len(leads), "leads": leads}