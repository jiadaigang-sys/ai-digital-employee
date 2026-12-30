"""第 04 步验收脚本（对应文档 07a04 验收指南）。

验证 4 项核心机制（真实连接 Redis 会话注册表与分布式锁）：
1. 多轮追问 -> 补齐槽位 -> 弹出确认卡片，且两轮复用同一个 thread_id
2. 追问达到 3 轮触发疲劳度熔断，自动降级为快捷要素补全卡片
3. 同一用户最多挂起 2 个未结业务（第 3 个被拦截）
4. 业务完成后自动释放会话槽位，可以继续发起新业务
"""

import asyncio
import sys
from unittest.mock import AsyncMock

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

from app.core.redis_client import close_redis, init_redis
from app.hermes.bridge import HermesConversationBridge
from app.hermes.session_registry import HermesSessionRegistry


async def main() -> None:
    await init_redis()
    registry = HermesSessionRegistry()
    test_uid = 9999

    # 清理可能残留的测试会话
    for biz in ("supply", "expense", "leave"):
        await registry.close_session(test_uid, biz)

    try:
        mock_mcp = AsyncMock()
        bridge = HermesConversationBridge(mock_mcp, registry)

        print("=== [1/4] 多轮追问与 thread_id 复用验收 ===")
        # 第 1 轮：缺规格 -> 返回 text 追问
        async def turn1(tool_name, args):
            return {
                "thread_id": args["thread_id"],
                "status": "need_more_info",
                "ask_count": 1,
                "missing_slots": ["specification"],
                "prompt_message": "请问您申领的键盘需要什么轴体和型号呢？",
            }

        mock_mcp.call_tool.side_effect = turn1
        res1 = await bridge.handle_user_turn(test_uid, "supply", "我想领个键盘")
        assert res1["type"] == "text"
        assert "轴体和型号" in res1["content"]
        tid1 = res1["thread_id"]
        print(f"[OK] 第 1 轮追问成功: thread_id={tid1}, reply={res1['content']}")

        # 第 2 轮：补齐规格 -> 返回 interactive_card 等待确认，且 thread_id 必须一致
        async def turn2(tool_name, args):
            return {
                "thread_id": args["thread_id"],
                "status": "waiting_confirm",
                "ask_count": 1,
                "missing_slots": [],
                "prompt_message": "已为您整理申领明细，请确认提交：",
                "card_template": {"item": "机械键盘", "spec": "红轴"},
            }

        mock_mcp.call_tool.side_effect = turn2
        res2 = await bridge.handle_user_turn(test_uid, "supply", "红轴")
        assert res2["type"] == "interactive_card"
        assert res2["thread_id"] == tid1
        assert res2["card_data"]["spec"] == "红轴"
        print(f"[OK] 第 2 轮复用同一 thread_id={res2['thread_id']}，弹出确认卡片: {res2['card_data']}")

        print("\n=== [2/4] 三轮疲劳度熔断验收 ===")
        async def turn_fused(tool_name, args):
            return {
                "thread_id": args["thread_id"],
                "status": "need_more_info",
                "ask_count": 3,
                "missing_slots": ["specification", "workstation"],
                "prompt_message": "请问具体规格和工位是？",
            }

        mock_mcp.call_tool.side_effect = turn_fused
        res_fused = await bridge.handle_user_turn(test_uid, "supply", "不太清楚")
        assert res_fused["type"] == "card"
        assert res_fused["card_data"]["title"] == "快捷要素补全卡片"
        print(f"[OK] 触发 3 轮熔断，已降级为卡片: {res_fused['card_data']}")

        print("\n=== [3/4] 最多挂起 2 个未结事务上限验收 ===")
        # 此时已挂起 supply（第 1 个），再开 expense（第 2 个）应成功
        res_exp = await bridge.handle_user_turn(test_uid, "expense", "我要报销上海差旅")
        assert res_exp["type"] == "card"  # side_effect 仍是 turn_fused
        # 再开第 3 个 leave 应被拦截
        res_leave = await bridge.handle_user_turn(test_uid, "leave", "我要请假")
        assert res_leave["type"] == "error"
        assert "待办流程" in res_leave["content"]
        print(f"[OK] 第 3 个并发挂起事务已拦截: {res_leave['content']}")

        print("\n=== [4/4] 业务办结自动释放挂起槽位验收 ===")
        async def turn_done(tool_name, args):
            return {
                "thread_id": args["thread_id"],
                "status": "completed",
                "ask_count": 1,
                "missing_slots": [],
                "prompt_message": "物资申领单已提交主管审批！",
                "biz_result": {"requisition_id": 101, "status": "pending"},
            }

        mock_mcp.call_tool.side_effect = turn_done
        res_done = await bridge.handle_user_turn(test_uid, "supply", "确认提交")
        assert res_done["type"] == "success_card"
        # 释放后，现在再开 leave 就能成功了
        res_leave2 = await bridge.handle_user_turn(test_uid, "leave", "我要请假")
        assert res_leave2["type"] == "success_card"
        print("[OK] 终态自动释放槽位，新业务正常放行！")

        print("\n==========================================")
        print("第 04 步（多轮追问桥梁 + Redis 锁 + 熔断）全部 4 项验收通过！")
        print("==========================================")
    finally:
        for biz in ("supply", "expense", "leave"):
            await registry.close_session(test_uid, biz)
        await close_redis()


if __name__ == "__main__":
    asyncio.run(main())