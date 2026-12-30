"""Milvus 向量数据库客户端管理（对应文档 05b）。

设计要点：
- 主集合名：enterprise_knowledge（1024 维 COSINE + HNSW）；
- Milvus 不可用时允许优雅降级，不阻塞其他非知识库业务启动。
"""

import asyncio
import logging
from pymilvus import MilvusClient

from app.config.settings import settings

logger = logging.getLogger(__name__)

_milvus_client: MilvusClient | None = None


def _connect_sync() -> MilvusClient:
    kwargs: dict = {"uri": settings.MILVUS_URI, "timeout": 10.0}
    if settings.MILVUS_TOKEN:
        kwargs["token"] = settings.MILVUS_TOKEN
    client = MilvusClient(**kwargs)
    # 触发一次轻量元数据请求以验证连接真实可用
    client.list_collections()
    return client


async def init_milvus() -> None:
    """在异步线程池中初始化 MilvusClient（避免阻塞事件循环）。"""
    global _milvus_client
    try:
        _milvus_client = await asyncio.to_thread(_connect_sync)
        logger.info("Milvus 客户端初始化并连通成功 (%s)", settings.MILVUS_URI)
    except Exception as exc:
        _milvus_client = None
        msg = f"Milvus 启动探针失败: {type(exc).__name__}: {exc}"
        if settings.STRICT_INFRA_STARTUP:
            raise RuntimeError(msg) from exc
        logger.warning("%s（STRICT_INFRA_STARTUP=false，暂不阻断启动）", msg)


async def close_milvus() -> None:
    """安全关闭 Milvus 客户端。"""
    global _milvus_client
    if _milvus_client is not None:
        await asyncio.to_thread(_milvus_client.close)
        _milvus_client = None
        logger.info("Milvus 客户端已释放")


def get_milvus() -> MilvusClient | None:
    return _milvus_client


async def ping_milvus() -> tuple[bool, str]:
    """探测 Milvus 连通性并回报知识库集合是否存在。"""
    if _milvus_client is None:
        return False, "client not initialized"
    try:
        cols = await asyncio.to_thread(_milvus_client.list_collections)
        has_kb = settings.MILVUS_COLLECTION in cols
        return True, f"ok (collection '{settings.MILVUS_COLLECTION}' exists={has_kb})"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"
