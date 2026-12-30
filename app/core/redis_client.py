"""Redis 异步客户端管理与统一命名空间（对应文档 05e）。

Key 命名规约：{REDIS_KEY_PREFIX}:{业务域}:{标识ID}
示例：dep:cron:queue / dep:rl:api:user:U001 / dep:sess:dedup:msg_123
"""

import logging
import redis.asyncio as aioredis

from app.config.settings import settings

logger = logging.getLogger(__name__)

_redis_client: aioredis.Redis | None = None


def make_key(domain: str, *parts: str) -> str:
    """按照文档 05e 规约生成带项目前缀的 Redis Key。"""
    suffix = ":".join(str(p) for p in parts)
    return f"{settings.REDIS_KEY_PREFIX}:{domain}:{suffix}"


async def init_redis() -> None:
    """初始化异步 Redis 连接池并做探活。"""
    global _redis_client
    _redis_client = aioredis.from_url(
        settings.REDIS_URL,
        encoding="utf-8",
        decode_responses=True,
        socket_timeout=2.0,
        socket_connect_timeout=2.0,
        retry_on_timeout=True,
    )
    ok, detail = await ping_redis()
    if ok:
        logger.info("Redis 异步客户端初始化并连通成功")
    else:
        msg = f"Redis 启动探针失败: {detail}"
        if settings.STRICT_INFRA_STARTUP:
            raise RuntimeError(msg)
        logger.warning("%s（STRICT_INFRA_STARTUP=false，暂不阻断启动）", msg)


async def close_redis() -> None:
    """安全关闭 Redis 连接池。"""
    global _redis_client
    if _redis_client is not None:
        await _redis_client.aclose()
        _redis_client = None
        logger.info("Redis 异步客户端已释放")


def get_redis() -> aioredis.Redis | None:
    return _redis_client


async def ping_redis() -> tuple[bool, str]:
    """真实执行 PING 探测 Redis 可用性。"""
    if _redis_client is None:
        return False, "client not initialized"
    try:
        pong = await _redis_client.ping()
        return bool(pong), "ok" if pong else "ping returned False"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"
