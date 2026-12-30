"""MySQL 异步数据库连接池管理（SQLAlchemy 2.x AsyncEngine）。

设计要点（对应文档 04a & 07a01）：
- 严禁在模块导入期直接执行阻塞连接，必须在 FastAPI Lifespan 中初始化与释放；
- 统一暴露 AsyncSession 工厂，业务层通过 Repository 模式受控访问。
"""

import logging
from collections.abc import AsyncGenerator

from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase

from app.config.settings import settings

logger = logging.getLogger(__name__)


class Base(DeclarativeBase):
    """所有 MySQL ORM 模型的声明式基类。"""


_engine: AsyncEngine | None = None
_session_factory: async_sessionmaker[AsyncSession] | None = None


async def init_mysql() -> None:
    """在应用 Lifespan 启动阶段初始化 MySQL 异步引擎与会话工厂。"""
    global _engine, _session_factory
    _engine = create_async_engine(
        settings.MYSQL_URL,
        pool_size=settings.MYSQL_POOL_SIZE,
        max_overflow=settings.MYSQL_MAX_OVERFLOW,
        pool_pre_ping=True,
        pool_recycle=3600,
        connect_args={"connect_timeout": 3},
        echo=(settings.LOG_LEVEL.upper() == "DEBUG"),
    )
    _session_factory = async_sessionmaker(
        bind=_engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )
    ok, detail = await ping_mysql()
    if ok:
        logger.info("MySQL 异步连接池初始化并连通成功")
    else:
        msg = f"MySQL 启动探针失败: {detail}"
        if settings.STRICT_INFRA_STARTUP:
            raise RuntimeError(msg)
        logger.warning("%s（STRICT_INFRA_STARTUP=false，暂不阻断启动）", msg)


async def close_mysql() -> None:
    """在应用 Lifespan 关闭阶段安全释放 MySQL 连接池。"""
    global _engine, _session_factory
    if _engine is not None:
        await _engine.dispose()
        _engine = None
        _session_factory = None
        logger.info("MySQL 异步连接池已释放")


def get_session_factory() -> async_sessionmaker[AsyncSession]:
    if _session_factory is None:
        raise RuntimeError("MySQL 尚未初始化，请确认已在 FastAPI Lifespan 中调用 init_mysql()")
    return _session_factory


async def get_db_session() -> AsyncGenerator[AsyncSession, None]:
    """FastAPI 依赖注入使用的数据库会话生成器。"""
    factory = get_session_factory()
    async with factory() as session:
        yield session


async def ping_mysql() -> tuple[bool, str]:
    """真实执行 SELECT 1 探测 MySQL 可用性。"""
    if _engine is None:
        return False, "engine not initialized"
    try:
        async with _engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
        return True, "ok"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"
