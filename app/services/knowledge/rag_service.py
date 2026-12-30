"""第 07 步 · 企业知识库 RAG 完整流水线（对应文档 07b03）。

五步闭环：
1. 服务端 RBAC 权限收敛（从 MySQL t_document 计算授权文档 ID，绝不由大模型传参）
2. Zilliz Cloud 向量粗召回（Top-20，强制 is_active == true）
3. 百炼 qwen3-rerank Cross-Encoder 精排打分
4. 阈值 τ=0.40 防幻觉熔断 + Token 预算（<= 3000）控制
5. qwen-plus（低温 0.2）生成带 [1] 编号与【依据条款】出处的回答 + 审计日志落库
"""

import asyncio
import logging
import re
from dataclasses import dataclass
from typing import Any

import httpx
from langchain_core.messages import HumanMessage, SystemMessage
from sqlalchemy import text

from app.config.settings import settings
from app.core.database import get_session_factory
from app.hermes.llm import create_qwen_model
from app.schemas.auth import UserContext
from app.services.knowledge.embedding_service import EmbeddingService
from app.services.knowledge.vector_store import KnowledgeVectorStore

logger = logging.getLogger(__name__)

RERANK_API_URL = "https://dashscope.aliyuncs.com/api/v1/services/rerank/text-rerank/text-rerank"
CANDIDATE_TOP_K = 20
FINAL_TOP_K = 5
MAX_CONTEXT_TOKENS = 3000
DEFAULT_MIN_SCORE = 0.40

RAG_SYSTEM_PROMPT = """你是一名严谨的企业制度知识库助手。请严格仅依据下方提供的【参考资料】回答员工的问题。
必须遵守以下红线：
1. 只能陈述参考资料中明确写出的规定、数字和流程，严禁依靠常识脑补或编造未提及的条款。
2. 如果参考资料只覆盖了部分问题，请如实说明未覆盖部分“参考资料中未收录此细节，请联系人力行政或财务部门核实”。
3. 回答要条理清晰、简明直接，在关键标准（如金额、天数）后标注资料编号，例如 [1]。
4. 回答最后必须单列一行【依据条款】，列出引用的文档名称与章节路径。"""

LOW_CONFIDENCE_REPLY = (
    "抱歉，在企业现有规章制度库中暂未检索到与您问题高度匹配的内容。"
    "建议您直接联系人力资源或行政部门获取权威指导。"
)


def mask_sensitive_text(raw: str) -> str:
    """审计日志入库前对手机号与身份证号进行正则脱敏。"""
    masked = re.sub(r"(?<!\d)(1[3-9]\d)\d{4}(\d{4})(?!\d)", r"\1****\2", raw)
    masked = re.sub(r"(?<!\d)(\d{6})\d{8}(\d{3}[\dXx])(?!\d)", r"\1********\2", masked)
    return masked[:1000]


@dataclass
class RankedChunk:
    chunk_id: str
    document_id: int
    doc_title: str
    chunk_text: str
    score: float
    token_count: int


class RerankService:
    """百炼 qwen3-rerank 重排序服务。"""

    def __init__(self) -> None:
        self.api_key = settings.DASHSCOPE_API_KEY
        self.model = settings.RERANK_MODEL
        self.client = httpx.AsyncClient(timeout=20.0)

    async def close(self) -> None:
        await self.client.aclose()

    async def rerank(
        self, query: str, documents: list[str], top_n: int = CANDIDATE_TOP_K
    ) -> list[dict[str, Any]]:
        if not documents:
            return []
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": self.model,
            "input": {"query": query, "documents": documents},
            "parameters": {"top_n": min(top_n, len(documents)), "return_documents": False},
        }
        resp = await self.client.post(RERANK_API_URL, json=payload, headers=headers)
        resp.raise_for_status()
        return resp.json().get("output", {}).get("results", [])


class RAGService:
    """企业知识库 RAG 核心调度器。"""

    def __init__(self, min_score: float = DEFAULT_MIN_SCORE) -> None:
        self.min_score = min_score
        self.embedder = EmbeddingService()
        self.vector_store = KnowledgeVectorStore()
        self.reranker = RerankService()
        # 低温 0.2：极大抑制大模型随机发挥和幻觉
        self.llm = create_qwen_model(temperature=0.2)

    async def close(self) -> None:
        await self.embedder.close()
        await self.reranker.close()
        self.vector_store.close()

    async def _get_authorized_doc_ids(self, user: UserContext) -> list[int]:
        """步骤 ①：按服务端真实角色从 MySQL t_document 计算允许检索的生效文档 ID。"""
        if user.role in {"admin", "hr", "manager"}:
            allowed_levels = ("public", "internal", "confidential")
        else:
            # 普通员工与销售绝不能检索机密文档（confidential）
            allowed_levels = ("public", "internal")

        factory = get_session_factory()
        async with factory() as session:
            placeholders = ", ".join(f":lvl{i}" for i in range(len(allowed_levels)))
            params = {f"lvl{i}": lvl for i, lvl in enumerate(allowed_levels)}
            rows = await session.execute(
                text(
                    f"SELECT id FROM t_document "
                    f"WHERE status = 'active' AND permission_level IN ({placeholders})"
                ),
                params,
            )
            return [int(r[0]) for r in rows.fetchall()]

    async def _record_audit_log(
        self,
        user_id: int,
        query: str,
        top_score: float,
        result_count: int,
        is_low_confidence: bool,
    ) -> None:
        """将每次问答检索指标写入 MySQL t_kb_search_log 供坏例复盘。"""
        try:
            factory = get_session_factory()
            async with factory() as session:
                await session.execute(
                    text(
                        """
                        INSERT INTO t_kb_search_log
                            (user_id, query, top_score, result_count, is_low_confidence)
                        VALUES
                            (:user_id, :query, :top_score, :result_count, :is_low_confidence)
                        """
                    ),
                    {
                        "user_id": user_id,
                        "query": mask_sensitive_text(query),
                        "top_score": round(top_score, 4),
                        "result_count": result_count,
                        "is_low_confidence": 1 if is_low_confidence else 0,
                    },
                )
                await session.commit()
        except Exception as exc:
            logger.warning("写入 t_kb_search_log 失败（不阻塞主流程）: %s", exc)

    async def search_and_answer(
        self, query: str, user: UserContext, top_k: int = FINAL_TOP_K
    ) -> dict[str, Any]:
        """执行完整五步 RAG 问答并返回答案 + 引用出处列表。"""
        # 1. 计算当前用户授权文档范围
        authorized_ids = await self._get_authorized_doc_ids(user)
        if not authorized_ids:
            await self._record_audit_log(user.user_id, query, 0.0, 0, True)
            return {"answer": LOW_CONFIDENCE_REPLY, "references": [], "is_low_confidence": True}

        # 2. 向量粗召回 Top-20（在线程池中调用同步 MilvusClient，避免阻塞事件循环）
        query_vec = await self.embedder.embed_query(query)
        raw_hits = await asyncio.to_thread(
            self.vector_store.search,
            query_embedding=query_vec,
            top_k=CANDIDATE_TOP_K,
            allowed_doc_ids=authorized_ids,
        )
        if not raw_hits:
            await self._record_audit_log(user.user_id, query, 0.0, 0, True)
            return {"answer": LOW_CONFIDENCE_REPLY, "references": [], "is_low_confidence": True}

        # 3. 百炼 qwen3-rerank Cross-Encoder 精排打分
        candidate_texts = [hit["entity"]["chunk_text"] for hit in raw_hits]
        rerank_results = await self.reranker.rerank(query, candidate_texts, top_n=CANDIDATE_TOP_K)

        # 4. 逐块执行阈值 τ 门禁 + 3000 Token 上下文预算过滤
        selected: list[RankedChunk] = []
        max_score = 0.0
        total_tokens = 0
        seen_chunks: set[str] = set()
        limit = max(1, min(top_k, FINAL_TOP_K))

        for item in sorted(rerank_results, key=lambda x: float(x["relevance_score"]), reverse=True):
            idx = int(item["index"])
            score = float(item["relevance_score"])
            max_score = max(max_score, score)
            if score < self.min_score:
                continue

            entity = raw_hits[idx]["entity"]
            cid = entity["chunk_id"]
            if cid in seen_chunks:
                continue

            tokens = int(entity.get("token_count") or 0)
            if total_tokens + tokens > MAX_CONTEXT_TOKENS:
                continue

            selected.append(
                RankedChunk(
                    chunk_id=cid,
                    document_id=int(entity["document_id"]),
                    doc_title=entity["title"],
                    chunk_text=entity["chunk_text"],
                    score=score,
                    token_count=tokens,
                )
            )
            seen_chunks.add(cid)
            total_tokens += tokens
            if len(selected) >= limit:
                break

        # 5. 低置信度熔断：无合格依据时绝不调用大模型，直接返回兜底话术！
        if not selected or max_score < self.min_score:
            logger.info("触发防幻觉阈值熔断 (max_score=%.4f < %.2f)", max_score, self.min_score)
            await self._record_audit_log(user.user_id, query, max_score, 0, True)
            return {
                "answer": LOW_CONFIDENCE_REPLY,
                "references": [],
                "is_low_confidence": True,
                "top_score": round(max_score, 4),
            }

        # 6. 组装带编号与出处的参考上下文，调用 qwen-plus 生成权威解答
        context_parts: list[str] = []
        references: list[dict[str, Any]] = []
        for i, chunk in enumerate(selected, start=1):
            context_parts.append(f"[{i}] （来源：{chunk.doc_title}）\n{chunk.chunk_text}")
            references.append(
                {
                    "index": i,
                    "chunk_id": chunk.chunk_id,
                    "document_id": chunk.document_id,
                    "doc_title": chunk.doc_title,
                    "score": round(chunk.score, 4),
                }
            )

        user_prompt = f"【参考资料】：\n" + "\n\n".join(context_parts) + f"\n\n【员工问题】：{query}"
        resp = await self.llm.ainvoke(
            [
                SystemMessage(content=RAG_SYSTEM_PROMPT),
                HumanMessage(content=user_prompt),
            ]
        )

        # 7. 记录审计日志并返回结果
        await self._record_audit_log(user.user_id, query, max_score, len(selected), False)
        return {
            "answer": resp.content,
            "references": references,
            "is_low_confidence": False,
            "top_score": round(max_score, 4),
        }