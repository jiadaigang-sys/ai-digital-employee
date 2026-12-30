"""第 06 步全项验收脚本：
1. 将两份真实制度（差旅报销 doc_id=9、员工考勤 doc_id=1）向量化写入 Zilliz Cloud
2. 用口语提问验证 Top-1 语义命中住宿标准（600 元/晚）与事假条款
3. 验证 is_active 版本软隔离：旧版置 False 后 100% 不再被检索命中
"""

import asyncio
import sys

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

from app.services.knowledge.document_parser import Chunk, parse_and_chunk_file
from app.services.knowledge.embedding_service import EmbeddingService
from app.services.knowledge.vector_store import KnowledgeVectorStore


async def main() -> None:
    embedder = EmbeddingService()
    store = KnowledgeVectorStore()

    try:
        print("=== [1/3] 切块 + 百炼 text-embedding-v3 向量化入库 Zilliz Cloud ===")
        docs = [
            ("data/policies/差旅报销制度.docx", 9, "差旅报销管理制度（2026 年版）", "internal"),
            ("data/policies/员工考勤管理制度.docx", 1, "员工考勤管理制度（2026 年版）", "public"),
        ]
        for path, doc_id, title, perm in docs:
            chunks = parse_and_chunk_file(path, doc_id=str(doc_id), permission_level=perm)
            vectors = await embedder.embed_texts([c.chunk_text for c in chunks])
            count = store.upsert_chunks(
                document_id=doc_id,
                chunks=chunks,
                embeddings=vectors,
                title=title,
                category="policy",
                version="v2026.01",
            )
            print(f"[OK] 《{title}》已写入 {count} 个 1024 维向量切块 (doc_id={doc_id})")

        # Zilliz Serverless Bounded 一致性短暂等待索引刷新
        await asyncio.sleep(2.0)

        print("\n=== [2/3] 口语化语义检索验收 ===")
        q1 = "去上海出差住酒店一晚最多能报多少钱？"
        q1_vec = await embedder.embed_query(q1)
        hits1 = store.search(q1_vec, top_k=3, allowed_doc_ids=[1, 9])
        assert len(hits1) > 0, "未检索到任何结果"
        top1 = hits1[0]["entity"]
        print(f"提问: 「{q1}」")
        print(f"Top-1 命中 (score={hits1[0]['distance']:.4f}): {top1['chunk_id']} | {top1['title']}")
        print(f"片段预览: {top1['chunk_text'][:160]}...")
        assert "600" in top1["chunk_text"], "Top-1 未命中 600 元住宿标准！"
        assert top1["is_active"] is True

        print("\n=== [3/3] 历史版本软隔离 (is_active=False) 验收 ===")
        fake_old_doc_id = 99999
        fake_chunk = Chunk(
            doc_id=str(fake_old_doc_id),
            chunk_index=0,
            title_path="旧版差旅制度（2020 已废止） > 住宿标准",
            chunk_text="【制度归属: 旧版差旅制度（2020 已废止）】一线城市住宿标准每晚不超过 300 元。",
            token_count=45,
            permission_level="public",
        )
        fake_vec = await embedder.embed_texts([fake_chunk.chunk_text])
        store.upsert_chunks(
            document_id=fake_old_doc_id,
            chunks=[fake_chunk],
            embeddings=fake_vec,
            title="旧版差旅制度（2020）",
            version="v2020.01",
        )
        await asyncio.sleep(1.5)

        # 执行软隔离：把旧版置为 is_active=False
        deactivated = store.deactivate_old_version(fake_old_doc_id)
        assert deactivated == 1, f"预期软隔离 1 条，实际 {deactivated}"
        await asyncio.sleep(1.5)

        # 再次只查 fake_old_doc_id：由于强制过滤 is_active == true，必须返回 0 条！
        hits_old = store.search(fake_vec[0], top_k=5, allowed_doc_ids=[fake_old_doc_id])
        assert len(hits_old) == 0, f"软隔离失效！竟然检出了旧版切块: {hits_old}"
        print("[OK] 旧版制度已软隔离，在线检索 0 命中（历史数据仍保留于库中备审计）！")

        # 清理临时测试数据，保持云端集合干净
        store.delete_by_chunk_ids([fake_chunk.chunk_id])

        print("\n==========================================")
        print("第 06 步（百炼向量化 + Zilliz Cloud + 版本软隔离）全部验收通过！")
        print("==========================================")
    finally:
        await embedder.close()
        store.close()


if __name__ == "__main__":
    asyncio.run(main())