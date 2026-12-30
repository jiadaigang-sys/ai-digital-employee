"""AI 数字员工平台 FastAPI 终版应用入口。

汇聚全部 8 大业务模块路由 + 飞书 Webhook 回调 + Vue 3 可视化工作台 + 四库异步生命周期。
"""

import asyncio
import logging
import sys
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path

# Windows 平台兼容 psycopg3 异步模式：强制使用 SelectorEventLoop
if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

from fastapi import FastAPI
from fastapi.responses import FileResponse, JSONResponse

from app.api.v1 import attendance as attendance_api
from app.api.v1 import chat as chat_api
from app.api.v1 import expense as expense_api
from app.api.v1 import feishu_webhook as feishu_api
from app.api.v1 import knowledge as knowledge_api
from app.api.v1 import ops as ops_api
from app.api.v1 import performance as performance_api
from app.api.v1 import profile as profile_api
from app.api.v1 import supply as supply_api
from app.config.settings import settings
from app.core.database import close_mysql, init_mysql, ping_mysql
from app.core.milvus_client import close_milvus, init_milvus, ping_milvus
from app.core.postgres_pool import (
    close_postgres_checkpointer,
    init_postgres_checkpointer,
    ping_postgres,
)
from app.core.redis_client import close_redis, init_redis, ping_redis
from app.api.v1 import extensions as extensions_api
from app.services.ops.cron_worker import run_cron_worker_loop
logging.basicConfig(
    level=getattr(logging, settings.LOG_LEVEL.upper(), logging.INFO),
    format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
)
logger = logging.getLogger(__name__)

STATIC_INDEX = Path(__file__).resolve().parent / "static" / "index.html"


@asynccontextmanager
async def lifespan(app: FastAPI):
    """应用全局生命周期管理：按序初始化，异常或退出时严格逆序释放。"""
    logger.info("正在启动 AI 数字员工基础设施底座...")
    async with AsyncExitStack() as stack:
        stack.push_async_callback(close_postgres_checkpointer)
        app.state.checkpointer = await init_postgres_checkpointer()

        stack.push_async_callback(close_mysql)
        await init_mysql()

        stack.push_async_callback(close_redis)
        await init_redis()

        stack.push_async_callback(close_milvus)
        await init_milvus()

        logger.info("AI 数字员工基础设施底座启动流程完成")
        worker_task = asyncio.create_task(run_cron_worker_loop(interval_seconds=15.0))
        try:
            yield
        finally:
            worker_task.cancel()
            try:
                await worker_task
            except asyncio.CancelledError:
                pass
            app.state.checkpointer = None

    logger.info("全平台资源安全释放完毕")


def create_app() -> FastAPI:
    app = FastAPI(
        title="AI 数字员工平台 API",
        version="1.0.0",
        description="基于 Hermes + MCP + LangGraph + FastAPI 的企业级智能助手平台",
        lifespan=lifespan,
    )

    @app.get("/", include_in_schema=False)
    async def web_workbench():
        """Vue 3 可视化对话与运维工作台首页。"""
        return FileResponse(STATIC_INDEX)

    @app.get("/api/v1/health", tags=["系统探针"])
    async def health():
        return {
            "status": "started",
            "postgres_checkpointer": app.state.checkpointer is not None,
        }

    @app.get("/api/v1/ready", tags=["系统探针"])
    async def ready():
        mysql_ok, mysql_msg = await ping_mysql()
        pg_ok, pg_msg = await ping_postgres()
        redis_ok, redis_msg = await ping_redis()
        milvus_ok, milvus_msg = await ping_milvus()

        all_ok = all([mysql_ok, pg_ok, redis_ok, milvus_ok])
        payload = {
            "status": "ready" if all_ok else "degraded",
            "dependencies": {
                "mysql": {"ok": mysql_ok, "detail": mysql_msg},
                "postgres": {"ok": pg_ok, "detail": pg_msg},
                "redis": {"ok": redis_ok, "detail": redis_msg},
                "milvus": {"ok": milvus_ok, "detail": milvus_msg},
            },
        }
        return JSONResponse(status_code=200 if all_ok else 503, content=payload)

    # 注册全平台 9 组业务路由
    app.include_router(profile_api.router)
    app.include_router(chat_api.router)
    app.include_router(knowledge_api.router)
    app.include_router(supply_api.router)
    app.include_router(attendance_api.router)
    app.include_router(expense_api.router)
    app.include_router(performance_api.router)
    app.include_router(ops_api.router)
    app.include_router(feishu_api.router)
    app.include_router(extensions_api.router)
    return app


app = create_app()