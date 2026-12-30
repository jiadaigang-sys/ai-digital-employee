"""企业知识库 RAG 接口：问答 (/search) + 文档上传热更新 (/documents/upload) + 删除清理。"""

import asyncio
import uuid
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile, status
from pydantic import BaseModel, Field
from sqlalchemy import text

from app.config.settings import PROJECT_ROOT
from app.core.auth import get_current_user
from app.core.database import get_session_factory
from app.schemas.auth import UserContext
from app.services.knowledge.document_parser import ALLOWED_EXTENSIONS, parse_and_chunk_file
from app.services.knowledge.embedding_service import EmbeddingService
from app.services.knowledge.rag_service import RAGService
from app.services.knowledge.vector_store import KnowledgeVectorStore

router = APIRouter(prefix="/api/v1/knowledge", tags=["企业知识库 RAG"])

UPLOAD_DIR = PROJECT_ROOT / "data" / "uploads"


class KnowledgeSearchRequest(BaseModel):
    query: str = Field(min_length=1, max_length=1000, description="员工制度咨询提问")
    top_k: int = Field(default=5, ge=1, le=5, description="最多采纳的高相关引用条数")


@router.post("/search")
async def search_knowledge(
    payload: KnowledgeSearchRequest,
    current_user: UserContext = Depends(get_current_user),
):
    rag = RAGService()
    try:
        result = await rag.search_and_answer(
            query=payload.query, user=current_user, top_k=payload.top_k
        )
        return {"code": 0, "message": "ok", "data": result}
    finally:
        await rag.close()


@router.post("/documents/upload")
async def upload_and_index_document(
    file: UploadFile = File(...),
    title: str = Form(default=""),
    category: Literal["policy", "manual", "faq", "training"] = Form(default="policy"),
    version: str = Form(default="v2026.01"),
    permission_level: Literal["public", "internal", "confidential"] = Form(default="internal"),
    current_user: UserContext = Depends(get_current_user),
):
    """上传 PDF/Word/Markdown 制度并自动完成：旧版软隔离 -> 切块落库 -> Zilliz Cloud 向量化入库。"""
    if current_user.role not in {"admin", "hr"}:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="仅管理员或 HR 专员有权上传和更新企业知识库文档。",
        )

    filename = file.filename or ""
    ext = Path(filename).suffix.lower().lstrip(".")
    if ext not in ALLOWED_EXTENSIONS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unsupported file type: {ext}. Only pdf/docx/md allowed",
        )

    doc_title = title.strip() or Path(filename).stem
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    saved_path = UPLOAD_DIR / f"{uuid.uuid4().hex}_{filename}"
    content = await file.read()
    saved_path.write_bytes(content)

    store = KnowledgeVectorStore()
    embedder = EmbeddingService()
    archived_old_ids: list[int] = []

    try:
        factory = get_session_factory()
        async with factory() as session:
            # 1. 若存在同名生效旧版本：软隔离（MySQL 标 archived，Milvus 置 is_active=False）
            old_rows = (
                await session.execute(
                    text("SELECT id FROM t_document WHERE title = :t AND status = 'active'"),
                    {"t": doc_title},
                )
            ).fetchall()
            for (old_id,) in old_rows:
                archived_old_ids.append(int(old_id))
                await session.execute(
                    text("UPDATE t_document SET status = 'archived' WHERE id = :oid"),
                    {"oid": old_id},
                )
                await session.execute(
                    text("UPDATE t_document_chunk SET is_active = 0 WHERE document_id = :oid"),
                    {"oid": old_id},
                )

            # 2. 插入新版 t_document 元数据
            ins = await session.execute(
                text(
                    """
                    INSERT INTO t_document
                        (title, category, version, file_path, file_type, file_size,
                         status, permission_level, uploaded_by)
                    VALUES
                        (:title, :cat, :ver, :fpath, :ftype, :fsize, 'active', :perm, :uid)
                    """
                ),
                {
                    "title": doc_title,
                    "cat": category,
                    "ver": version,
                    "fpath": str(saved_path),
                    "ftype": ext,
                    "fsize": len(content),
                    "perm": permission_level,
                    "uid": current_user.user_id,
                },
            )
            new_doc_id = int(ins.lastrowid)

            # 3. 执行层级解析与切块，写入 t_document_chunk
            chunks = parse_and_chunk_file(
                file_path=str(saved_path),
                doc_id=str(new_doc_id),
                permission_level=permission_level,
            )
            if not chunks:
                raise HTTPException(status_code=400, detail="文档内容为空，无法生成有效知识切块")

            for c in chunks:
                await session.execute(
                    text(
                        """
                        INSERT INTO t_document_chunk
                            (document_id, chunk_id, chunk_index, title_path, chunk_text,
                             token_count, milvus_id, is_active)
                        VALUES
                            (:did, :cid, :cidx, :tpath, :ctext, :tokens, :mid, 1)
                        """
                    ),
                    {
                        "did": new_doc_id,
                        "cid": c.chunk_id,
                        "cidx": c.chunk_index + 1,
                        "tpath": c.title_path[:500],
                        "ctext": c.chunk_text,
                        "tokens": c.token_count,
                        "mid": c.chunk_id,
                    },
                )
            await session.commit()

        # 4. Zilliz Cloud 同步：先软隔离旧版向量，再批量写入新版向量
        for old_id in archived_old_ids:
            await asyncio.to_thread(store.deactivate_old_version, old_id)

        vectors = await embedder.embed_texts([c.chunk_text for c in chunks])
        await asyncio.to_thread(
            store.upsert_chunks,
            document_id=new_doc_id,
            chunks=chunks,
            embeddings=vectors,
            title=doc_title,
            category=category,
            version=version,
        )

        return {
            "code": 0,
            "message": "ok",
            "data": {
                "document_id": new_doc_id,
                "title": doc_title,
                "version": version,
                "file_type": ext,
                "chunk_count": len(chunks),
                "archived_old_doc_ids": archived_old_ids,
            },
        }
    finally:
        await embedder.close()
        store.close()


@router.delete("/documents/{doc_id}")
async def delete_knowledge_document(
    doc_id: int,
    current_user: UserContext = Depends(get_current_user),
):
    """删除文档并同步清理 Zilliz Cloud 向量（仅管理员/HR，非授权返回 403）。"""
    if current_user.role not in {"admin", "hr"}:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="仅管理员或 HR 有权删除知识库文档。",
        )

    factory = get_session_factory()
    async with factory() as session:
        rows = (
            await session.execute(
                text("SELECT chunk_id FROM t_document_chunk WHERE document_id = :did"),
                {"did": doc_id},
            )
        ).fetchall()
        chunk_ids = [r[0] for r in rows]

        await session.execute(
            text("UPDATE t_document_chunk SET is_active = 0 WHERE document_id = :did"),
            {"did": doc_id},
        )
        await session.execute(
            text("UPDATE t_document SET status = 'deleted' WHERE id = :did"),
            {"did": doc_id},
        )
        await session.commit()

    if chunk_ids:
        store = KnowledgeVectorStore()
        try:
            await asyncio.to_thread(store.delete_by_chunk_ids, chunk_ids)
        finally:
            store.close()

    return {"code": 0, "message": "ok", "data": {"deleted_doc_id": doc_id, "deleted_chunks": len(chunk_ids)}}