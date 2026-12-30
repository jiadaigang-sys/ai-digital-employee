"""第 03 步全项验收脚本（对应文档 07a03 验收指南 + 文档 10 意图评估基线）。

真实调用阿里云百炼 qwen-plus 验证：
1. 高频确定性意图分类与 MCP Tool 分发（物资申领 / 差旅报销 / 制度咨询 / 请假 / 绩效）
2. 制度咨询 vs 业务办理防混淆（问差标 -> policy_query，而非误触发报销提单）
3. 模糊歧义指令门禁拦截（“这个东西怎么办一下” -> clarification + 候选选项）
4. 端到端 HTTP 接口 POST /api/v1/chat/route 联合身份认证验收

用法：
    python -m scripts.verify_step03
"""

import asyncio
import sys

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

from fastapi.testclient import TestClient

from app.hermes.router import HermesSkillRouter
from app.main import create_app


async def test_router_cases() -> None:
    router = HermesSkillRouter()

    happy_cases = [
        ("我想领一包 A4 打印纸", "requisition_apply", "mcp_oa_requisition_process", 0.85),
        ("把上周去上海出差的高铁票报销了", "expense_reimburse", "mcp_expense_process", 0.85),
        ("公司一线城市出差住宿标准是多少？", "policy_query", "mcp_knowledge_search", 0.80),
        ("我明天下午想请半天事假", "leave_apply", "mcp_attendance_leave_process", 0.85),
        ("看看我上个季度的绩效成绩", "performance_query", "mcp_performance_query", 0.85),
        ("帮我查一下华东区最近的新客户线索", "lead_query", "mcp_crm_query_leads", 0.80),
    ]

    print("=== [1/3] 高频业务意图分类与 MCP Tool 分发（真实调用 qwen-plus）===")
    for text, expected_intent, expected_tool, min_conf in happy_cases:
        decision = await router.classify_and_route(text)
        print(
            f"  输入: 「{text}」\n"
            f"    -> route={decision.route_type}, intent={decision.intent}, "
            f"conf={decision.confidence:.2f}, tool={decision.target_mcp_tool}\n"
            f"    -> 理由: {decision.reasoning}"
        )
        assert decision.route_type == "dispatch_mcp", f"预期 dispatch_mcp，实际 {decision}"
        assert decision.intent == expected_intent, f"预期 {expected_intent}，实际 {decision.intent}"
        assert decision.target_mcp_tool == expected_tool, f"预期 {expected_tool}，实际 {decision.target_mcp_tool}"
        assert decision.confidence >= min_conf, f"置信度偏低: {decision.confidence}"

    print("\n=== [2/3] 模糊歧义指令门禁澄清防御 ===")
    ambiguous_cases = [
        "这个东西怎么办一下",
        "帮我查一下",
    ]
    for text in ambiguous_cases:
        decision = await router.classify_and_route(text)
        print(
            f"  输入: 「{text}」\n"
            f"    -> route={decision.route_type}, intent={decision.intent}, "
            f"conf={decision.confidence:.2f}, options={decision.suggested_options}"
        )
        assert decision.route_type == "clarification", f"模糊指令未触发澄清: {decision}"
        assert decision.target_mcp_tool is None
        assert len(decision.suggested_options) > 0


def test_http_endpoint() -> None:
    print("\n=== [3/3] 端到端 HTTP POST /api/v1/chat/route 联调 ===")
    app = create_app()
    with TestClient(app) as client:
        resp = client.post(
            "/api/v1/chat/route",
            headers={"X-User-Id": "ou_wangjunjie_003"},
            json={"message": "昨天忘打下班卡了，帮我补一下卡"},
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert data["user"]["name"] == "王俊杰"
        assert data["decision"]["intent"] == "clock_correction"
        assert data["decision"]["target_mcp_tool"] == "mcp_attendance_clock_correction"
        print(
            f"  [OK] 认证用户={data['user']['name']} | 意图={data['decision']['intent']} "
            f"| 工具={data['decision']['target_mcp_tool']} | 置信度={data['decision']['confidence']:.2f}"
        )


def main() -> None:
    asyncio.run(test_router_cases())
    test_http_endpoint()
    print("\n==========================================")
    print("第 03 步（意图识别与 Skills 路由）全部验收通过！")
    print("==========================================")


if __name__ == "__main__":
    main()
