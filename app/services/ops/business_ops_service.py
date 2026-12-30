"""第 10~11 / 17~18 / 22 步 · 销售线索 CRM、节假日回执与 Redis ZSET 延迟调度器。

覆盖文档核心规范：
1. 销售线索权限隔离与脱敏（SA-SL-01 / SA-SL-03）：
   - 销售仅看 assigned_to == 本人；跨人查询返回 403；
   - 非负责人视角（如主管/管理员查看他人线索）自动脱敏隐藏客户手机号中间 4 位；
2. 节假日通知与确认回执：员工一键确认原子更新 t_notice_receipt，HR/管理员可查精准未读名单；
3. Redis ZSET 延迟队列（05e & 08f）：dep:cron:queue + dep:cron:lock:{task_id} 分布式锁 + MySQL t_cron_task 双轨持久化。
"""

import json
import logging
import re
import time
import uuid
from datetime import datetime, timedelta
from typing import Any, Optional

from fastapi import HTTPException, status
from sqlalchemy import text

from app.core.database import get_session_factory
from app.core.redis_client import get_redis, make_key
from app.schemas.auth import UserContext

logger = logging.getLogger(__name__)

UNLOCK_LUA = """
if redis.call("get", KEYS[1]) == ARGV[1] then
    return redis.call("del", KEYS[1])
else
    return 0
end
"""


def _mask_phone(phone: Optional[str]) -> Optional[str]:
    if not phone:
        return phone
    return re.sub(r"(\d{3})\d{4}(\d{4})", r"\1****\2", phone)


# ==================== 1. 销售线索 CRM 模块 ====================

async def query_sales_leads(
    user: UserContext,
    assigned_to: Optional[int] = None,
    status_filter: Optional[str] = None,
) -> list[dict[str, Any]]:
    """查询销售线索：严格按角色隔离，非负责人视角自动脱敏客户联系方式。"""
    if user.role not in {"sales", "manager", "admin"}:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="仅销售人员、销售主管或管理员有权查询 CRM 客户线索。",
        )

    if user.role == "sales":
        if assigned_to is not None and assigned_to != user.user_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="销售人员仅可查看自己名下的客户线索，无权查看他人线索。",
            )
        target_owner = user.user_id
    else:
        target_owner = assigned_to

    sql = """
        SELECT l.id, l.company_name, l.contact_name, l.contact_phone, l.budget,
               l.source, l.status, l.priority, l.priority_score,
               l.assigned_to, u.name AS owner_name, l.last_follow_up, l.next_follow_up
        FROM t_lead l
        JOIN t_user u ON l.assigned_to = u.user_id
        WHERE 1=1
    """
    params: dict[str, Any] = {}
    if target_owner is not None:
        sql += " AND l.assigned_to = :owner"
        params["owner"] = target_owner
    if status_filter:
        sql += " AND l.status = :st"
        params["st"] = status_filter
    sql += " ORDER BY l.priority_score DESC, l.id ASC"

    factory = get_session_factory()
    async with factory() as session:
        rows = (await session.execute(text(sql), params)).mappings().all()

    results: list[dict[str, Any]] = []
    for r in rows:
        is_owner = int(r["assigned_to"]) == user.user_id
        results.append(
            {
                "lead_id": int(r["id"]),
                "company_name": r["company_name"],
                "contact_name": r["contact_name"],
                # 非本人负责的线索，客户手机号强制打码脱敏（SA-SL-03）
                "contact_phone": r["contact_phone"] if is_owner else _mask_phone(r["contact_phone"]),
                "budget": float(r["budget"]) if r["budget"] is not None else 0.0,
                "status": r["status"],
                "priority": r["priority"],
                "priority_score": float(r["priority_score"] or 0),
                "assigned_to": int(r["assigned_to"]),
                "owner_name": r["owner_name"],
                "last_follow_up": str(r["last_follow_up"]) if r["last_follow_up"] else None,
            }
        )
    return results


async def scan_overdue_leads(
    user: UserContext, overdue_days: int = 7
) -> list[dict[str, Any]]:
    """扫描超过 N 个自然日未跟进的活跃商机（用于工作日 09:00 主动催办）。"""
    leads = await query_sales_leads(user)
    cutoff = datetime.now() - timedelta(days=overdue_days)
    overdue: list[dict[str, Any]] = []
    for item in leads:
        if item["status"] in {"won", "lost"}:
            continue
        last_str = item["last_follow_up"]
        if not last_str:
            overdue.append({**item, "overdue_days": 999})
            continue
        last_dt = datetime.fromisoformat(last_str)
        if last_dt < cutoff:
            days_gap = (datetime.now() - last_dt).days
            overdue.append({**item, "overdue_days": days_gap})
    return overdue


# ==================== 2. 节假日通知与确认回执模块 ====================

async def query_holiday_notices() -> list[dict[str, Any]]:
    """查询已发布的法定节假日放假与调休安排。"""
    factory = get_session_factory()
    async with factory() as session:
        rows = (
            await session.execute(
                text(
                    """
                    SELECT id, title, holiday_name, start_date, end_date,
                           confirm_deadline, workday_arrangement, status
                    FROM t_holiday_notice
                    WHERE status = 'published'
                    ORDER BY start_date ASC
                    """
                )
            )
        ).mappings().all()
    return [
        {
            "notice_id": int(r["id"]),
            "title": r["title"],
            "holiday_name": r["holiday_name"],
            "start_date": str(r["start_date"]),
            "end_date": str(r["end_date"]),
            "confirm_deadline": str(r["confirm_deadline"]) if r["confirm_deadline"] else None,
            "workday_arrangement": r["workday_arrangement"],
        }
        for r in rows
    ]


async def confirm_holiday_receipt(user: UserContext, notice_id: int) -> dict[str, Any]:
    """员工点击节假日卡片【确认收到】，原子核销未读回执。"""
    now = datetime.now()
    factory = get_session_factory()
    async with factory() as session:
        existing = (
            await session.execute(
                text(
                    "SELECT id, confirmed FROM t_notice_receipt "
                    "WHERE notice_id = :nid AND user_id = :uid LIMIT 1"
                ),
                {"nid": notice_id, "uid": user.user_id},
            )
        ).first()
        if existing is not None:
            await session.execute(
                text(
                    "UPDATE t_notice_receipt SET confirmed = 1, confirmed_at = :now "
                    "WHERE id = :rid"
                ),
                {"now": now, "rid": existing[0]},
            )
        else:
            await session.execute(
                text(
                    "INSERT INTO t_notice_receipt (notice_id, user_id, confirmed, confirmed_at) "
                    "VALUES (:nid, :uid, 1, :now)"
                ),
                {"nid": notice_id, "uid": user.user_id, "now": now},
            )
        await session.commit()

    return {
        "notice_id": notice_id,
        "user_id": user.user_id,
        "user_name": user.name,
        "confirmed": True,
        "confirmed_at": now.isoformat(timespec="seconds"),
    }


async def get_holiday_receipt_stats(user: UserContext, notice_id: int) -> dict[str, Any]:
    """HR / 管理员查看某条节假日通知的精确已读/未读回执统计。"""
    if user.role not in {"hr", "admin"}:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="仅 HR 专员或管理员可查看全员回执统计报告。",
        )

    factory = get_session_factory()
    async with factory() as session:
        rows = (
            await session.execute(
                text(
                    """
                    SELECT r.user_id, u.name, r.confirmed, r.confirmed_at
                    FROM t_notice_receipt r
                    JOIN t_user u ON r.user_id = u.user_id
                    WHERE r.notice_id = :nid
                    ORDER BY r.confirmed ASC, r.user_id ASC
                    """
                ),
                {"nid": notice_id},
            )
        ).mappings().all()

    total = len(rows)
    confirmed_list = [r["name"] for r in rows if int(r["confirmed"]) == 1]
    unconfirmed_list = [r["name"] for r in rows if int(r["confirmed"]) == 0]
    rate = round(len(confirmed_list) / total * 100, 1) if total else 0.0
    return {
        "notice_id": notice_id,
        "total_recipients": total,
        "confirmed_count": len(confirmed_list),
        "unconfirmed_count": len(unconfirmed_list),
        "confirm_rate_pct": rate,
        "unconfirmed_users": unconfirmed_list,
    }


# ==================== 3. Redis ZSET 延迟任务调度器（双轨兜底） ====================

class RedisCronScheduler:
    """基于 Redis Sorted Set（ZSET）+ 分布式互斥锁 + MySQL 持久化降级表的定时任务调度器。"""

    def _queue_key(self) -> str:
        return make_key("cron", "queue")

    def _task_key(self, task_id: str) -> str:
        return make_key("cron", "task", task_id)

    def _lock_key(self, task_id: str) -> str:
        return make_key("cron", "lock", task_id)

    async def schedule_task(
        self, task_type: str, payload: dict[str, Any], delay_seconds: float = 0.0
    ) -> dict[str, Any]:
        """注册定时任务：双写 MySQL t_cron_task 与 Redis ZSET 延迟队列。"""
        task_id = f"TASK{int(time.time() * 1000)}_{uuid.uuid4().hex[:6]}"
        execute_at_ms = int((time.time() + max(0.0, delay_seconds)) * 1000)
        payload_str = json.dumps(payload, ensure_ascii=False)

        # 1. 持久化落库 MySQL t_cron_task（Redis 异常时的降级兜底）
        factory = get_session_factory()
        async with factory() as session:
            await session.execute(
                text(
                    """
                    INSERT INTO t_cron_task (task_id, task_type, payload, status, execute_at)
                    VALUES (:tid, :ttype, :payload, 'PENDING', :exec_at)
                    """
                ),
                {
                    "tid": task_id,
                    "ttype": task_type,
                    "payload": payload_str,
                    "exec_at": execute_at_ms,
                },
            )
            await session.commit()

        # 2. 写入 Redis ZSET 延迟队列与任务详情 Hash（TTL 30 天）
        redis = get_redis()
        if redis is not None:
            await redis.hset(
                self._task_key(task_id),
                mapping={
                    "task_id": task_id,
                    "task_type": task_type,
                    "payload": payload_str,
                    "status": "PENDING",
                    "execute_at": str(execute_at_ms),
                },
            )
            await redis.expire(self._task_key(task_id), 30 * 86400)
            await redis.zadd(self._queue_key(), {task_id: execute_at_ms})

        return {"task_id": task_id, "task_type": task_type, "execute_at_ms": execute_at_ms}

    async def poll_and_execute_due_tasks(self) -> list[dict[str, Any]]:
        """拉取当前已到期的延迟任务，加分布式互斥锁幂等消费并标记 COMPLETED。"""
        redis = get_redis()
        if redis is None:
            return []

        now_ms = int(time.time() * 1000)
        due_ids = await redis.zrangebyscore(self._queue_key(), 0, now_ms, start=0, num=50)
        executed: list[dict[str, Any]] = []

        for task_id in due_ids:
            lock_key = self._lock_key(task_id)
            token = uuid.uuid4().hex
            # 分布式防重锁：多 Worker 节点同时轮询时只有一个实例能消费
            acquired = await redis.set(lock_key, token, nx=True, ex=60)
            if not acquired:
                continue
            try:
                task_data = await redis.hgetall(self._task_key(task_id))
                if not task_data or task_data.get("status") == "COMPLETED":
                    await redis.zrem(self._queue_key(), task_id)
                    continue

                # 模拟主动推送执行（生产环境在此调用飞书消息卡片 API）
                logger.info(
                    "[CronWorker] 执行到期主动任务: task_id=%s, type=%s, payload=%s",
                    task_id,
                    task_data.get("task_type"),
                    task_data.get("payload"),
                )

                # 从延迟队列移除 + 更新 Redis & MySQL 状态为 COMPLETED
                await redis.zrem(self._queue_key(), task_id)
                await redis.hset(self._task_key(task_id), "status", "COMPLETED")

                factory = get_session_factory()
                async with factory() as session:
                    await session.execute(
                        text("UPDATE t_cron_task SET status = 'COMPLETED' WHERE task_id = :tid"),
                        {"tid": task_id},
                    )
                    await session.commit()

                executed.append(
                    {
                        "task_id": task_id,
                        "task_type": task_data.get("task_type"),
                        "payload": json.loads(task_data.get("payload") or "{}"),
                        "status": "COMPLETED",
                    }
                )
            finally:
                await redis.eval(UNLOCK_LUA, 1, lock_key, token)

        return executed