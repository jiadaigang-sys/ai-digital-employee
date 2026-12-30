"""第 19~20 步 · 绩效考核三层行级安全权限防火墙与统计服务（对应文档 07h01/07h02 & 10）。

三道安全防线：
1. 角色门禁：employee/sales 仅允许查本人；manager 仅允许查直管部门团队；hr/admin 可查全公司；
2. SQL 行级隔离：WHERE 条件严格绑定服务端认证身份（UserContext），杜绝参数篡改越权；
3. 字段级脱敏 + 审计留痕：普通员工视角剥离 rank_in_dept；所有越权拦截落库 MySQL t_audit_log。
"""

import json
import logging
from typing import Any, Optional

from fastapi import HTTPException, status
from sqlalchemy import text

from app.core.database import get_session_factory
from app.schemas.auth import UserContext

logger = logging.getLogger(__name__)


async def record_audit_log(
    user_id: int,
    action: str,
    resource_type: str,
    resource_id: str,
    result: str,
    detail: dict[str, Any],
) -> None:
    """将敏感查询与越权拦截事件写入 MySQL t_audit_log（不含明文敏感分数）。"""
    try:
        factory = get_session_factory()
        async with factory() as session:
            await session.execute(
                text(
                    """
                    INSERT INTO t_audit_log
                        (user_id, action, resource_type, resource_id, result, detail)
                    VALUES
                        (:user_id, :action, :resource_type, :resource_id, :result, :detail)
                    """
                ),
                {
                    "user_id": user_id,
                    "action": action,
                    "resource_type": resource_type,
                    "resource_id": resource_id,
                    "result": result,
                    "detail": json.dumps(detail, ensure_ascii=False),
                },
            )
            await session.commit()
    except Exception as exc:
        logger.warning("写入 t_audit_log 失败: %s", exc)


async def _get_managed_department_ids(manager_user_id: int) -> list[int]:
    """查询主管真实管辖的所有部门 ID（t_department.manager_user_id = 当前主管）。"""
    factory = get_session_factory()
    async with factory() as session:
        rows = await session.execute(
            text("SELECT department_id FROM t_department WHERE manager_user_id = :mid"),
            {"mid": manager_user_id},
        )
        return [int(r[0]) for r in rows.fetchall()]


async def query_my_performance(
    user: UserContext,
    period: Optional[str] = None,
    target_user_id: Optional[int] = None,
) -> list[dict[str, Any]]:
    """查询个人绩效（若传入他人 target_user_id，普通员工立即 403 拦截并记审计日志）。"""
    if target_user_id is not None and target_user_id != user.user_id:
        await record_audit_log(
            user_id=user.user_id,
            action="performance.query_my",
            resource_type="performance",
            resource_id=str(target_user_id),
            result="DENIED",
            detail={"reason": "尝试通过个人接口越权查询他人绩效", "role": user.role},
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="您仅拥有查看本人绩效数据的权限，无权查看他人绩效。",
        )

    sql = """
        SELECT p.id, p.user_id, u.name AS user_name, d.name AS dept_name,
               p.period, p.score, p.grade, p.rank_in_dept,
               p.reviewer_comment, p.self_comment, p.status
        FROM t_performance p
        JOIN t_user u ON p.user_id = u.user_id
        JOIN t_department d ON u.department_id = d.department_id
        WHERE p.user_id = :uid
    """
    params: dict[str, Any] = {"uid": user.user_id}
    if period:
        sql += " AND p.period = :period"
        params["period"] = period
    sql += " ORDER BY p.period DESC"

    factory = get_session_factory()
    async with factory() as session:
        rows = (await session.execute(text(sql), params)).mappings().all()

    # 第三道防线：字段级脱敏——非主管/HR 视角强行剥离 rank_in_dept（部门排名）
    records: list[dict[str, Any]] = []
    for r in rows:
        item = dict(r)
        if user.role not in {"manager", "hr", "admin"}:
            item.pop("rank_in_dept", None)
        records.append(item)

    await record_audit_log(
        user_id=user.user_id,
        action="performance.query_my",
        resource_type="performance",
        resource_id=str(user.user_id),
        result="SUCCESS",
        detail={"count": len(records), "period": period or "all"},
    )
    return records


async def query_team_performance(
    user: UserContext,
    period: str = "2025-Q2",
    target_user_id: Optional[int] = None,
) -> list[dict[str, Any]]:
    """主管查看直属团队绩效（非主管直接 403；查非本团队成员直接 403）。"""
    if user.role not in {"manager", "hr", "admin"}:
        await record_audit_log(
            user_id=user.user_id,
            action="performance.query_team",
            resource_type="performance",
            resource_id=f"dept:{user.department_id}",
            result="DENIED",
            detail={"reason": "非主管角色越权访问团队绩效", "role": user.role},
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="仅部门主管或 HR 可查看团队绩效数据。",
        )

    managed_depts = await _get_managed_department_ids(user.user_id)
    if user.role == "manager" and not managed_depts:
        return []

    factory = get_session_factory()
    async with factory() as session:
        # 若主管指定了某员工，强制校验该员工是否真的归属自己管辖部门
        if user.role == "manager" and target_user_id is not None:
            dept_res = await session.execute(
                text("SELECT department_id FROM t_user WHERE user_id = :tid"),
                {"tid": target_user_id},
            )
            target_dept = dept_res.scalar_one_or_none()
            if target_dept not in managed_depts:
                await record_audit_log(
                    user_id=user.user_id,
                    action="performance.query_team",
                    resource_type="performance",
                    resource_id=str(target_user_id),
                    result="DENIED",
                    detail={"reason": "主管跨部门越权查询非直属员工绩效", "target_dept": target_dept},
                )
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="该员工不属于您管辖的部门，无权查看其绩效。",
                )

        params: dict[str, Any] = {"period": period}
        sql = """
            SELECT p.id, p.user_id, u.name AS user_name, u.department_id,
                   d.name AS dept_name, p.period, p.score, p.grade,
                   p.rank_in_dept, p.reviewer_comment, p.status
            FROM t_performance p
            JOIN t_user u ON p.user_id = u.user_id
            JOIN t_department d ON u.department_id = d.department_id
            WHERE p.period = :period
        """
        if user.role == "manager":
            placeholders = ", ".join(f":d{i}" for i in range(len(managed_depts)))
            for i, did in enumerate(managed_depts):
                params[f"d{i}"] = did
            sql += f" AND u.department_id IN ({placeholders})"
        if target_user_id is not None:
            sql += " AND p.user_id = :tid"
            params["tid"] = target_user_id
        sql += " ORDER BY p.score DESC"

        rows = (await session.execute(text(sql), params)).mappings().all()

    return [dict(r) for r in rows]


async def query_company_overview(
    user: UserContext, period: str = "2025-Q2"
) -> dict[str, Any]:
    """HR / 管理员全公司绩效统计大盘（普通员工与部门主管一律 403 拦截）。"""
    if user.role not in {"hr", "admin"}:
        await record_audit_log(
            user_id=user.user_id,
            action="performance.query_overview",
            resource_type="performance",
            resource_id="company",
            result="DENIED",
            detail={"reason": "非 HR/管理员角色越权访问全公司绩效大盘", "role": user.role},
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="仅 HR 专员或系统管理员可查看全公司绩效统计大盘。",
        )

    factory = get_session_factory()
    async with factory() as session:
        rows = (
            await session.execute(
                text(
                    """
                    SELECT p.user_id, u.name AS user_name, d.name AS dept_name,
                           p.period, p.score, p.grade, p.rank_in_dept
                    FROM t_performance p
                    JOIN t_user u ON p.user_id = u.user_id
                    JOIN t_department d ON u.department_id = d.department_id
                    WHERE p.period = :period
                    ORDER BY p.score DESC
                    """
                ),
                {"period": period},
            )
        ).mappings().all()

    records = [dict(r) for r in rows]
    grade_dist: dict[str, int] = {}
    for item in records:
        g = item["grade"]
        grade_dist[g] = grade_dist.get(g, 0) + 1
    avg_score = round(sum(r["score"] for r in records) / len(records), 2) if records else 0.0

    await record_audit_log(
        user_id=user.user_id,
        action="performance.query_overview",
        resource_type="performance",
        resource_id="company",
        result="SUCCESS",
        detail={"period": period, "total": len(records)},
    )
    return {
        "period": period,
        "total_evaluated": len(records),
        "average_score": avg_score,
        "grade_distribution": grade_dist,
        "records": records,
    }