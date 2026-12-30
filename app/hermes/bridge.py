"""第 04 步 · Hermes 对话桥梁：衔接外层多轮会话与下游 MCP LangGraph 状态机（对应文档 07a04）。"""

import logging
from typing import Any, Protocol

from app.hermes.session_registry import (
    HermesSessionRegistry,
    SessionBusyError,
    SessionLimitExceededError,
)
from app.schemas.interaction import InteractionStatus, McpInteractionPayload

logger = logging.getLogger(__name__)

MAX_ASK_ROUNDS = 3  # 追问满 3 轮触发疲劳度熔断，自动降级为快捷表单卡片


class McpToolCaller(Protocol):
    """下游 MCP 客户端最小调用协议（方便接入真实 MCP Server 与单元测试）。"""

    async def call_tool(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]: ...


class HermesConversationBridge:
    """负责单轮用户输入到下游 MCP 状态机的路由、加锁、熔断与卡片组装。"""

    def __init__(
        self,
        mcp_client: McpToolCaller,
        session_registry: HermesSessionRegistry | None = None,
    ) -> None:
        self.mcp_client = mcp_client
        self.session_registry = session_registry or HermesSessionRegistry()

    async def handle_user_turn(
        self,
        user_id: int,
        business_code: str,
        user_input: str,
    ) -> dict[str, Any]:
        """处理一轮用户输入并驱动对应业务 MCP 状态机向前跃迁。"""
        # 1. 解析或创建权威 thread_id（含最多 2 个挂起事务上限校验）
        try:
            thread_id = await self.session_registry.resolve_or_create(user_id, business_code)
        except SessionLimitExceededError as exc:
            return {"type": "error", "content": str(exc), "thread_id": None}

        # 2. 获取会话级分布式排他锁，防止并发踩踏
        try:
            async with self.session_registry.acquire_lock(user_id, business_code):
                tool_name = f"mcp_{business_code}_process"
                raw_result = await self.mcp_client.call_tool(
                    tool_name,
                    {
                        "thread_id": thread_id,
                        "user_id": user_id,
                        "user_input": user_input,
                    },
                )
        except SessionBusyError as exc:
            return {"type": "error", "content": str(exc), "thread_id": thread_id}

        payload = McpInteractionPayload(**raw_result)

        # 3. 疲劳度熔断守护：追问满 3 轮仍缺要素 -> 降级为快捷填报卡片
        if (
            payload.status == InteractionStatus.NEED_MORE_INFO
            and payload.ask_count >= MAX_ASK_ROUNDS
        ):
            logger.warning(
                "用户 %s 业务 %s 追问已达 %d 轮，触发疲劳度熔断",
                user_id,
                business_code,
                payload.ask_count,
            )
            return {
                "type": "card",
                "thread_id": payload.thread_id,
                "content": "检测到您提供的信息仍有缺失。为节省您的时间，已为您生成快捷填报卡片，请点击快速补充：",
                "card_data": self._build_fallback_form_card(
                    business_code, payload.missing_slots
                ),
            }

        # 4. 按状态机返回类型组装交互载体
        if payload.status == InteractionStatus.NEED_MORE_INFO:
            return {
                "type": "text",
                "thread_id": payload.thread_id,
                "content": payload.prompt_message,
            }

        if payload.status == InteractionStatus.WAITING_CONFIRM:
            return {
                "type": "interactive_card",
                "thread_id": payload.thread_id,
                "content": payload.prompt_message,
                "card_data": payload.card_template,
            }

        if payload.status == InteractionStatus.COMPLETED:
            await self.session_registry.close_session(user_id, business_code)
            return {
                "type": "success_card",
                "thread_id": payload.thread_id,
                "content": payload.prompt_message,
                "card_data": payload.biz_result,
            }

        # FAILED 终态也释放挂起配额
        await self.session_registry.close_session(user_id, business_code)
        return {
            "type": "error",
            "thread_id": payload.thread_id,
            "content": payload.prompt_message,
        }

    def _build_fallback_form_card(
        self, business_code: str, missing_slots: list[str]
    ) -> dict[str, Any]:
        """组装 3 轮熔断后的保底快捷补全卡片。"""
        return {
            "title": "快捷要素补全卡片",
            "business": business_code,
            "fields": missing_slots,
            "action_button": "提交补全",
        }