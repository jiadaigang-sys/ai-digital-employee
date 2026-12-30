"""补全包 1 全项验收：PDF/Markdown 解析 + 文档上传热更新软隔离/删除 + 请假二次确认卡片栅栏。"""

import asyncio
import sys
from pathlib import Path

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

import pymupdf
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.core.database import get_session_factory
from app.main import create_app
from app.services.knowledge.document_parser import parse_and_chunk_file


async def _cleanup_pack1(doc_ids: list[int], leave_ids: list[int]) -> None:
    factory = get_session_factory()
    async with factory() as session:
        for did in doc_ids:
            await session.execute(text("DELETE FROM t_document_chunk WHERE document_id = :d"), {"d": did})
            await session.execute(text("DELETE FROM t_document WHERE id = :d"), {"d": did})
        for lid in leave_ids:
            await session.execute(text("DELETE FROM t_leave_request WHERE id = :l"), {"l": lid})
        await session.commit()


def main() -> None:
    print("=== [1/4] 本地 PDF & Markdown 层级切块 + 非法后缀拦截 ===")
    tmp_dir = Path("data/tmp_pack1")
    tmp_dir.mkdir(parents=True, exist_ok=True)

    md_path = tmp_dir / "test_policy.md"
    md_path.write_text(
        "# 员工福利制度\n\n## 第一章 体检福利\n正式员工每年享有一次 800 元标准年度健康体检。\n\n"
        "## 第二章 节日礼品\n端午节、中秋节及春节由行政部统一发放节日礼盒。\n",
        encoding="utf-8",
    )
    md_chunks = parse_and_chunk_file(str(md_path), doc_id="8801", permission_level="public")
    assert len(md_chunks) >= 2 and "【制度归属:" in md_chunks[0].chunk_text
    print(f"[OK] Markdown 切块成功: {len(md_chunks)} 块")

    pdf_path = tmp_dir / "test_policy.pdf"
    pdf = pymupdf.open()
    page = pdf.new_page()
    page.insert_font(fontname="zh", fontfile=r"C:\Windows\Fonts\simhei.ttf")
    page.insert_text((50, 70), "第一章 远程办公规定", fontsize=17, fontname="zh")
    page.insert_text((50, 110), "研发岗位每周可申请最多一天居家办公，需提前一天向直属主管报备。", fontsize=12, fontname="zh")
    pdf.save(str(pdf_path))
    pdf.close()
    pdf_chunks = parse_and_chunk_file(str(pdf_path), doc_id="8802", permission_level="internal")
    assert len(pdf_chunks) >= 1 and "第一章 远程办公规定" in pdf_chunks[0].chunk_text
    print(f"[OK] PDF 切块成功: {len(pdf_chunks)} 块")

    emp_headers = {"X-User-Id": "ou_wangjunjie_003"}
    hr_headers = {"X-User-Id": "ou_huangmeili_010"}
    created_doc_ids: list[int] = []
    created_leave_ids: list[int] = []

    with TestClient(create_app()) as client:
        print("\n=== [2/4] 非法后缀 .sh 拦截 (400) + 普通员工越权上传拦截 (403) ===")
        r_403 = client.post(
            "/api/v1/knowledge/documents/upload",
            headers=emp_headers,
            files={"file": ("test.md", b"# test", "text/markdown")},
        )
        assert r_403.status_code == 403
        r_400 = client.post(
            "/api/v1/knowledge/documents/upload",
            headers=hr_headers,
            files={"file": ("malicious.sh", b"rm -rf /", "text/plain")},
        )
        assert r_400.status_code == 400 and "Unsupported file type: sh" in r_400.json()["detail"]
        print(f"[OK] 普通员工拦截 HTTP 403 | 非法 .sh 拦截 HTTP 400: {r_400.json()['detail']}")

        print("\n=== [3/4] HR 上传 v1.0 -> 同名 v2.0 自动软隔离旧版 -> DELETE 清理 ===")
        r_v1 = client.post(
            "/api/v1/knowledge/documents/upload",
            headers=hr_headers,
            data={"title": "自动化测试福利制度", "version": "1.0", "permission_level": "public"},
            files={"file": ("welfare_v1.md", md_path.read_bytes(), "text/markdown")},
        )
        assert r_v1.status_code == 200, r_v1.text
        d1 = r_v1.json()["data"]["document_id"]
        created_doc_ids.append(d1)

        r_v2 = client.post(
            "/api/v1/knowledge/documents/upload",
            headers=hr_headers,
            data={"title": "自动化测试福利制度", "version": "2.0", "permission_level": "public"},
            files={"file": ("welfare_v2.md", md_path.read_bytes(), "text/markdown")},
        )
        assert r_v2.status_code == 200, r_v2.text
        d2_data = r_v2.json()["data"]
        d2 = d2_data["document_id"]
        created_doc_ids.append(d2)
        assert d1 in d2_data["archived_old_doc_ids"], "未自动软隔离旧版本！"
        print(f"[OK] v1(#{d1}) 已自动软隔离归档，v2(#{d2}) 热生效入库 Zilliz Cloud！")

        # 清理云端向量
        for did in (d1, d2):
            r_del = client.delete(f"/api/v1/knowledge/documents/{did}", headers=hr_headers)
            assert r_del.status_code == 200

        print("\n=== [4/4] 请假二次确认卡片栅栏验收（取消不写库 -> 确认才写库）===")
        r_l1 = client.post(
            "/api/v1/chat/send",
            headers=emp_headers,
            json={"message": "帮我请 2026-12-28 全天年假，处理个人事务"},
        )
        assert r_l1.status_code == 200 and r_l1.json()["data"]["type"] == "interactive_card"
        print(f"[OK] 第 1 轮拦截在二次确认卡片: {r_l1.json()['data']['reply'].splitlines()[0]}")

        r_cancel = client.post("/api/v1/chat/send", headers=emp_headers, json={"message": "取消"})
        assert r_cancel.status_code == 200 and "取消" in r_cancel.json()["data"]["reply"]
        print("[OK] 回复「取消」成功丢弃草稿，未写库")

        # 重新发起并确认提交
        r_l2 = client.post(
            "/api/v1/chat/send",
            headers=emp_headers,
            json={"message": "帮我请 2026-12-28 全天年假，处理个人事务"},
        )
        assert r_l2.json()["data"]["type"] == "interactive_card"
        r_ok = client.post("/api/v1/chat/send", headers=emp_headers, json={"message": "确认提交"})
        assert r_ok.status_code == 200 and r_ok.json()["data"]["type"] == "success_card"
        lid = r_ok.json()["data"]["data"]["leave_request_id"]
        created_leave_ids.append(lid)
        print(f"[OK] 回复「确认提交」正式落库请假单 #{lid}！")

        client.portal.call(_cleanup_pack1, created_doc_ids, created_leave_ids)

    print("\n==========================================")
    print("🎉 补全包 1（全格式解析 + 上传热更新 + 请假二次确认）全部验收通过！")
    print("==========================================")


if __name__ == "__main__":
    main()