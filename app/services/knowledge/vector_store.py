"""第 06 步 · Zilliz Cloud (Milvus) 向量读写与版本软隔离服务（对应文档 05b & 07b02）。"""

import logging
import time
from typing import Any

from pymilvus import MilvusClient

from app.config.settings import settings
from app.services.knowledge.document_parser import Chunk

logger = logging.getLogger(__name__)

# 与 Zilliz Cloud 中 enterprise_knowledge 的 13 个真实字段一一对应
ALL_FIELDS = [
    "chunk_id",
    "document_id",
    "chunk_text",
    "embedding",
    "title",
    "category",
    "version",
    "permission_level",
    "is_active",
    "page_numbers",
    "token_count",
    "created_at",
    "updated_at",
]


class KnowledgeVectorStore:
    """封装 enterprise_knowledge 集合的向量写入、软隔离与混合检索。"""

    def __init__(self, client: MilvusClient | None = None) -> None:
        if client is not None:
            self.client = client
            self._owns_client = False
        else:
            kwargs: dict[str, Any] = {"uri": settings.MILVUS_URI, "timeout": 15.0}
            if settings.MILVUS_TOKEN:
                kwargs["token"] = settings.MILVUS_TOKEN
            self.client = MilvusClient(**kwargs)
            self._owns_client = True
        self.collection_name = settings.MILVUS_COLLECTION

    def close(self) -> None:
        if self._owns_client:
            self.client.close()

    def upsert_chunks(
        self,
        document_id: int,
        chunks: list[Chunk],
        embeddings: list[list[float]],
        title: str,
        category: str = "policy",
        version: str = "v2026.01",
    ) -> int:
        """将切块与 1024 维向量批量写入（upsert 具备幂等性，重跑不会产生脏重复）。"""
        assert len(chunks) == len(embeddings), "切块数与向量数必须一致"
        now_ms = int(time.time() * 1000)
        rows: list[dict[str, Any]] = []
        for chunk, vec in zip(chunks, embeddings):
            rows.append(
                {
                    "chunk_id": chunk.chunk_id,
                    "document_id": int(document_id),
                    "chunk_text": chunk.chunk_text[:8000],
                    "embedding": vec,
                    "title": title[:500],
                    "category": category,
                    "version": version,
                    "permission_level": chunk.permission_level,
                    "is_active": True,
                    "page_numbers": "",
                    "token_count": int(chunk.token_count),
                    "created_at": now_ms,
                    "updated_at": now_ms,
                }
            )
        self.client.upsert(collection_name=self.collection_name, data=rows)
        logger.info("已写入 %d 个激活态切块至 %s (doc_id=%s)", len(rows), self.collection_name, document_id)
        return len(rows)

    def deactivate_old_version(self, document_id: int) -> int:
        """版本软隔离：将旧版本切块的 is_active 置为 False（不物理删除，留档审计）。"""
        rows = self.client.query(
            collection_name=self.collection_name,
            filter=f"document_id == {int(document_id)} and is_active == true",
            output_fields=ALL_FIELDS,
        )
        if not rows:
            return 0

        now_ms = int(time.time() * 1000)
        updated_rows: list[dict[str, Any]] = []
        for r in rows:
            item = {field: r[field] for field in ALL_FIELDS}
            item["is_active"] = False
            item["updated_at"] = now_ms
            updated_rows.append(item)

        self.client.upsert(collection_name=self.collection_name, data=updated_rows)
        logger.info("已将 doc_id=%s 的 %d 个历史切块软隔离 (is_active=False)", document_id, len(updated_rows))
        return len(updated_rows)

    def delete_by_chunk_ids(self, chunk_ids: list[str]) -> None:
        """按主键列表清理临时测试切块。"""
        if chunk_ids:
            self.client.delete(collection_name=self.collection_name, ids=chunk_ids)

    def search(
        self,
        query_embedding: list[float],
        top_k: int = 20,
        allowed_doc_ids: list[int] | None = None,
        allowed_permissions: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """语义近邻检索：强制叠加 is_active == true 与权限标量过滤。"""
        conditions = ["is_active == true"]
        if allowed_doc_ids is not None:
            if not allowed_doc_ids:
                return []
            ids_str = ", ".join(str(int(d)) for d in allowed_doc_ids)
            conditions.append(f"document_id in [{ids_str}]")
        if allowed_permissions:
            perms_str = ", ".join(f'"{p}"' for p in allowed_permissions)
            conditions.append(f"permission_level in [{perms_str}]")

        filter_expr = " and ".join(conditions)
        results = self.client.search(
            collection_name=self.collection_name,
            data=[query_embedding],
            anns_field="embedding",
            limit=top_k,
            filter=filter_expr,
            search_params={"metric_type": "COSINE", "params": {"ef": 128}},
            output_fields=[
                "chunk_id",
                "document_id",
                "chunk_text",
                "title",
                "category",
                "version",
                "permission_level",
                "is_active",
                "token_count",
            ],
        )
        return list(results[0]) if results else []