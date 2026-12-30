"""Windows 友好的 FastAPI 启动入口（强制锁死 SelectorEventLoop，100% 兼容 psycopg3 异步连接池）。

说明：
新版 Uvicorn 在 Windows + reload=False 下会无视 set_event_loop_policy 并硬编码返回 ProactorEventLoop，
导致 PostgreSQL Checkpointer 启动失败。此处显式传入 loop_factory=asyncio.SelectorEventLoop 彻底解决！

用法：
    $env:APP_PORT="8001"; .\.venv\Scripts\python.exe -m scripts.run_server
"""

import asyncio
import sys

import uvicorn
from app.config.settings import settings


def main() -> None:
    config = uvicorn.Config(
        "app.main:app",
        host=settings.APP_HOST,
        port=settings.APP_PORT,
        reload=False,
    )
    server = uvicorn.Server(config)
    loop_factory = asyncio.SelectorEventLoop if sys.platform == "win32" else asyncio.new_event_loop
    asyncio.run(server.serve(), loop_factory=loop_factory)


if __name__ == "__main__":
    main()