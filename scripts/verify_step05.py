"""第 05 步验收脚本：对两份真实 Word 制度文档执行层级感知切块验收。"""

from app.services.knowledge.document_parser import parse_and_chunk_file


def main() -> None:
    print("=== [1/2] 解析《差旅报销制度.docx》===")
    expense_chunks = parse_and_chunk_file(
        file_path="data/policies/差旅报销制度.docx",
        doc_id="9",
        permission_level="internal",
    )
    assert len(expense_chunks) >= 5, f"切块数量偏少: {len(expense_chunks)}"
    for c in expense_chunks:
        assert c.token_count <= 512, f"切块超长: {c.chunk_id} ({c.token_count} tokens)"
        assert "【制度归属:" in c.chunk_text, f"缺少面包屑路径: {c.chunk_id}"
        assert c.chunk_id.startswith("doc:9:c:")

    # 关键验收：确认 Word 表格里的住宿标准 600 元/晚 被完整保留且带有章节路径！
    hotel_hits = [c for c in expense_chunks if "600 元/晚" in c.chunk_text]
    assert len(hotel_hits) >= 1, "未在切块中找到住宿费表格里的 '600 元/晚'！"
    print(f"[OK] 共生成 {len(expense_chunks)} 个合规切块，示例住宿条款切块：")
    print("-" * 55)
    print(f"chunk_id   : {hotel_hits[0].chunk_id}")
    print(f"token_count: {hotel_hits[0].token_count}")
    print(hotel_hits[0].chunk_text[:280])
    print("-" * 55)

    print("\n=== [2/2] 解析《员工考勤管理制度.docx》===")
    att_chunks = parse_and_chunk_file(
        file_path="data/policies/员工考勤管理制度.docx",
        doc_id="1",
        permission_level="public",
    )
    assert len(att_chunks) >= 5
    for c in att_chunks:
        assert c.token_count <= 512
        assert "【制度归属:" in c.chunk_text
    print(f"[OK] 共生成 {len(att_chunks)} 个合规切块！")

    print("\n==========================================")
    print("第 05 步（文档解析 + 表格提取 + 层级切块）验收通过！")
    print("==========================================")


if __name__ == "__main__":
    main()