"""PostgreSQL Checkpointer 异步连接池管理（LangGraph AsyncPostgresSaver）。

设计要点（对应文档 07a01）：
- 必须保留 autocommit=True、row_factory=dict_row、prepare_threshold=0；
- 本地首次启动开启 CHECKPOINT_SETUP_ON_STARTUP=true 时，自动幂等建表
  （checkpoints、checkpoint_blobs、checkpoint_writes）。
"""

import logging
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

from app.config.settings import settings

logger = logging.getLogger(__name__)

_pg_pool: AsyncConnectionPool | None = None
_checkpointer: AsyncPostgresSaver | None = None


async def init_postgres_checkpointer() -> AsyncPostgresSaver | None:
    """初始化 PostgreSQL 异步连接池与 LangGraph Checkpointer。"""
    global _pg_pool, _checkpointer

    pool = AsyncConnectionPool(
        conninfo=settings.POSTGRES_CHECKPOINT_URL,
        min_size=2,
        max_size=20,
        open=False,
        kwargs={
            "autocommit": True,
            "row_factory": dict_row,
            "prepare_threshold": 0,
        },
    )
    try:
        await pool.open(wait=True, timeout=5.0)
        checkpointer = AsyncPostgresSaver(pool)
        if settings.CHECKPOINT_SETUP_ON_STARTUP:
            await checkpointer.setup()
            logger.info("PostgreSQL Checkpointer 检查点底表 setup() 完成")
        _pg_pool = pool
        _checkpointer = checkpointer
        logger.info("PostgreSQL Checkpointer 初始化并连通成功")
        return _checkpointer
    except Exception as exc:
        await pool.close()
        msg = f"PostgreSQL Checkpointer 启动失败: {type(exc).__name__}: {exc}"
        if settings.STRICT_INFRA_STARTUP:
            raise RuntimeError(msg) from exc
        logger.warning("%s（STRICT_INFRA_STARTUP=false，暂不阻断启动）", msg)
        return None


async def close_postgres_checkpointer() -> None:
    """安全关闭 PostgreSQL 连接池。"""
    global _pg_pool, _checkpointer
    _checkpointer = None
    if _pg_pool is not None:
        await _pg_pool.close()
        _pg_pool = None
        logger.info("PostgreSQL Checkpointer 连接池已释放")


def get_checkpointer() -> AsyncPostgresSaver | None:
    return _checkpointer


async def ping_postgres() -> tuple[bool, str]:
    """真实执行 SELECT 1 并检查三张 checkpoint 表状态。"""
    if _pg_pool is None:
        return False, "pool not initialized"
    try:
        async with _pg_pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    """
                    SELECT table_name
                    FROM information_schema.tables
                    WHERE table_schema = 'public'
                      AND table_name IN ('checkpoints', 'checkpoint_blobs', 'checkpoint_writes')
                    ORDER BY table_name
                    """
                )
                rows = await cur.fetchall()
                tables = [r["table_name"] for r in rows]
        return True, f"ok (tables={tables})"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"
