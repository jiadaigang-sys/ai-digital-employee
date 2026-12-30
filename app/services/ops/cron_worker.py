"""后台常驻 Redis ZSET 定时巡检 Worker（挂载于 FastAPI Lifespan）。

每 15 秒扫描一次 dep:cron:queue 到期任务，消费后同步写入 t_notification_log 投递日志；
应用关闭时安全取消协程，零任务泄露。
"""

import asyncio
import logging

from app.services.ops.business_ops_service import RedisCronScheduler
from app.services.ops.pack2_extensions import write_notification_log

logger = logging.getLogger(__name__)


async def run_cron_worker_loop(interval_seconds: float = 15.0) -> None:
    scheduler = RedisCronScheduler()
    logger.info("后台常驻 Redis ZSET 定时调度 Worker 已启动（轮询间隔 %.1fs）", interval_seconds)
    try:
        while True:
            try:
                executed = await scheduler.poll_and_execute_due_tasks()
                for task in executed:
                    payload = task.get("payload") or {}
                    target_uid = int(payload.get("user_id") or payload.get("target_user_id") or 10)
                    await write_notification_log(
                        scene=str(task.get("task_type") or "CRON_NOTIFY")[:32],
                        target_user_id=target_uid,
                        title=f"定时任务触达：{task.get('task_type')}",
                        body=str(payload),
                    )
            except Exception as exc:
                logger.warning("Cron Worker 单轮巡检异常（不影响下轮）: %s", exc)
            await asyncio.sleep(interval_seconds)
    except asyncio.CancelledError:
        logger.info("后台常驻 Cron 调度 Worker 已优雅停止")
        raise