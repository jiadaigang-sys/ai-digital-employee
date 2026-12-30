"""统一对话总入口端到端验收脚本（在一个聊天流里连续演练 5 个真实场景）：
1. 问差旅制度 -> 自动走 RAG 知识库带出处回答（600 元/晚）
2. 查本人绩效 -> 自动返回 92 分 S 级
3. 企图偷查同事周文静绩效 -> 对话内温和拦截 + 落库审计日志
4. 说“我想借一台 MacBook” -> 进入 LangGraph 追问缺项
5. 【中途插话测试！】申领到一半突然问“事假一年最多请几天？”-> 先走 RAG 回答 20 天，
   再回来补齐 MacBook 规格并回复“确认提交” -> 无损恢复草稿并写入 MySQL 工单！
"""

import asyncio
import sys

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

from fastapi.testclient import TestClient
from sqlalchemy import text

from app.core.database import get_session_factory
from app.main import create_app


async def _delete_test_req(req_id: int) -> None:
    factory = get_session_factory()
    async with factory() as session:
        await session.execute(text("DELETE FROM t_requisition WHERE id = :rid"), {"rid": req_id})
        await session.commit()


def main() -> None:
    headers = {"X-User-Id": "ou_wangjunjie_003"}  # 王俊杰 (普通员工)

    with TestClient(create_app()) as client:
        def say(text_msg: str, is_confirmed: bool = False) -> dict:
            print(f"\n[王俊杰] > {text_msg}")
            resp = client.post(
                "/api/v1/chat/send",
                headers=headers,
                json={"message": text_msg, "is_confirmed": is_confirmed},
            )
            assert resp.status_code == 200, resp.text
            data = resp.json()["data"]
            print(f"[数字员工 | {data['module']} | {data['type']}] > {data['reply']}")
            return data

        # 场景 1：制度问答（RAG）
        d1 = say("我去上海出差，酒店一晚最多能报多少钱？")
        assert d1["module"] == "knowledge_rag" and "600" in d1["reply"]

        # 场景 2：查本人绩效
        d2 = say("帮我查一下我的季度绩效成绩")
        assert d2["module"] == "performance" and "92" in d2["reply"]

        # 场景 3：越权偷查同事绩效
        d3 = say("帮我查一下周文静的绩效是多少")
        assert d3["type"] == "permission_denied" and "无权" in d3["reply"]

        # 场景 4：发起 IT 设备多轮申领
        d4 = say("我想借一台 MacBook 开发测试用")
        assert d4["module"] == "supply_langgraph" and d4["type"] == "text"

        # 场景 5：【多意图插话！】申领到一半突然问考勤制度，不丢草稿！
        d5 = say("对了，事假一年最多可以请多少天？")
        assert d5["module"] == "knowledge_rag" and "20" in d5["reply"]

        # 回到刚才挂起的 MacBook 申领，补齐规格和归还日期
        d6 = say("规格要 M3 Pro 32G，用途是 AI 联调测试，预计 2026-11-01 归还")
        assert d6["module"] == "supply_langgraph" and d6["type"] == "interactive_card"

        # 口语直接回复“确认提交”完成落库！
        d7 = say("确认提交")
        assert d7["module"] == "supply_langgraph" and d7["type"] == "success_card"
        req_id = d7["data"]["requisition_id"]
        client.portal.call(_delete_test_req, req_id)
        print(f"\n[OK] 完整 7 轮多场景 + 中途插话闭环通过（测试工单 #{req_id} 已自动清理）！")

    print("\n==========================================")
    print("🎉 第 1 站（统一对话总入口）全部验收通过！")
    print("==========================================")


if __name__ == "__main__":
    main()