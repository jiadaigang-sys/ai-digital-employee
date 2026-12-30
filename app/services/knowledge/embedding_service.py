"""第 06 步 · 阿里云百炼 text-embedding-v3 批量向量化服务（对应文档 07b02）。"""

import asyncio
import logging

import httpx

from app.config.settings import settings

logger = logging.getLogger(__name__)

EMBEDDING_DIM = 1024
BATCH_SIZE = 10   # 百炼 text-embedding-v3 单批上限 10 条
MAX_RETRIES = 3


class EmbeddingService:
    """将中文制度切块或用户提问批量转换为 1024 维语义向量。"""

    def __init__(self) -> None:
        if not settings.DASHSCOPE_API_KEY:
            raise RuntimeError("缺少 DASHSCOPE_API_KEY，请在 .env 中配置")
        self.api_key = settings.DASHSCOPE_API_KEY
        self.model = settings.EMBEDDING_MODEL
        self.url = f"{settings.DASHSCOPE_BASE_URL.rstrip('/')}/embeddings"
        self.client = httpx.AsyncClient(timeout=30.0)

    async def close(self) -> None:
        await self.client.aclose()

    async def embed_texts(self, texts: list[str]) -> list[list[float]]:
        """按 10 条一组分批请求百炼 Embedding 接口。"""
        all_embeddings: list[list[float]] = []
        for i in range(0, len(texts), BATCH_SIZE):
            batch = texts[i : i + BATCH_SIZE]
            vectors = await self._call_api(batch)
            all_embeddings.extend(vectors)
        return all_embeddings

    async def embed_query(self, query: str) -> list[float]:
        """将单条用户提问转为 1024 维查询向量。"""
        vectors = await self.embed_texts([query])
        return vectors[0]

    async def _call_api(self, texts: list[str], retry: int = 0) -> list[list[float]]:
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": self.model,
            "input": texts,
            "dimensions": EMBEDDING_DIM,
        }
        try:
            resp = await self.client.post(self.url, json=payload, headers=headers)
            resp.raise_for_status()
            data = resp.json()
            # 严格按 index 排序，保证返回向量与输入 texts 一一对应
            sorted_items = sorted(data["data"], key=lambda x: x["index"])
            return [item["embedding"] for item in sorted_items]
        except (httpx.HTTPStatusError, httpx.RequestError) as exc:
            if retry < MAX_RETRIES:
                wait_sec = 2**retry
                logger.warning("百炼 Embedding 请求异常，%ds 后重试: %s", wait_sec, exc)
                await asyncio.sleep(wait_sec)
                return await self._call_api(texts, retry + 1)
            raise