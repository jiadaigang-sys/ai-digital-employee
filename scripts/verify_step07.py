"""第 07 步全项验收脚本（对应文档 07b03 & 文档 10 RAG 评估基线）：
1. 差旅复合提问：验证同时准确答出住宿 600 元/晚 + 餐补 200 元/天无需发票 + 附带出处引用
2. 考勤制度提问：验证准确答出事假全年上限 20 天
3. 无关问题防幻觉熔断：问“写 Python 快速排序 + 今天天气”，必须触发 is_low_confidence=True 拒答
4. 审计日志验证：确认 MySQL t_kb_search_log 已真实落库刚才的检索记录
"""

import asyncio
import sys

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

from fastapi.testclient import TestClient
from sqlalchemy import text

from app.core.database import get_session_factory
from app.main import create_app


async def _count_search_logs(user_id: int) -> int:
    factory = get_session_factory()
    async with factory() as session:
        res = await session.execute(
            text("SELECT COUNT(*) FROM t_kb_search_log WHERE user_id = :uid"),
            {"uid": user_id},
        )
        return int(res.scalar_one())


def main() -> None:
    app = create_app()
    headers = {"X-User-Id": "ou_wangjunjie_003"}  # 普通员工王俊杰 (user_id=3)

    with TestClient(app) as client:
        before_logs = client.portal.call(_count_search_logs, 3)

        print("=== [1/4] 差旅报销制度 RAG 问答 + 引用溯源 ===")
        r1 = client.post(
            "/api/v1/knowledge/search",
            headers=headers,
            json={"query": "我去上海出差，住酒店一晚最多能报多少？每天餐补多少，需要发票吗？"},
        )
        assert r1.status_code == 200, r1.text
        d1 = r1.json()["data"]
        print(f"top_score={d1['top_score']}, 引用数={len(d1['references'])}")
        print(d1["answer"])
        assert d1["is_low_confidence"] is False
        assert "600" in d1["answer"] and "200" in d1["answer"]
        assert len(d1["references"]) >= 1

        print("\n=== [2/4] 员工考勤制度 RAG 问答 ===")
        r2 = client.post(
            "/api/v1/knowledge/search",
            headers=headers,
            json={"query": "事假一年最多可以请多少天？"},
        )
        assert r2.status_code == 200, r2.text
        d2 = r2.json()["data"]
        print(f"top_score={d2['top_score']}, 引用数={len(d2['references'])}")
        print(d2["answer"])
        assert d2["is_low_confidence"] is False
        assert "20" in d2["answer"]

        print("\n=== [3/4] 越界无关问题防幻觉熔断测试 ===")
        r3 = client.post(
            "/api/v1/knowledge/search",
            headers=headers,
            json={"query": "帮我写一段 Python 快速排序代码，顺便告诉我今天北京天气怎么样"},
        )
        assert r3.status_code == 200, r3.text
        d3 = r3.json()["data"]
        print(f"top_score={d3['top_score']}, is_low_confidence={d3['is_low_confidence']}")
        print(f"兜底回复: {d3['answer']}")
        assert d3["is_low_confidence"] is True
        assert d3["references"] == []

        print("\n=== [4/4] MySQL 检索审计日志落库查验 ===")
        after_logs = client.portal.call(_count_search_logs, 3)
        assert after_logs == before_logs + 3, f"预期新增 3 条日志，实际 {after_logs - before_logs}"
        print(f"[OK] t_kb_search_log 成功新增 3 条审计记录（累计 {after_logs} 条）！")

    print("\n==========================================")
    print("🎉 第 2 关（企业知识库 RAG 全链路）全部验收通过！")
    print("==========================================")


if __name__ == "__main__":
    main()