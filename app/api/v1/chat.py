"""对话引擎路由接口：意图路由调试 (/route) + 统一数字员工对话总入口 (/send，含 Prompt 注入防火墙与日志脱敏)。"""

import logging

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from app.core.auth import get_current_user
from app.core.security_guard import (
    detect_prompt_injection,
    log_security_block,
    mask_pii_for_log,
)
from app.hermes.agent import get_hermes_agent
from app.hermes.router import get_skill_router
from app.schemas.auth import UserContext
from app.schemas.intent import ChatRouteRequest

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1/chat", tags=["对话引擎与统一总入口"])


class UnifiedChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=4000, description="员工自然语言消息")
    is_confirmed: bool = Field(default=False, description="是否点击了卡片上的【确认提交】按钮")


@router.post("/route")
async def route_user_message(
    payload: ChatRouteRequest,
    current_user: UserContext = Depends(get_current_user),
):
    """单步调试：仅执行意图识别与 MCP Tool 路由决策。"""
    decision = await get_skill_router().classify_and_route(payload.message)
    return {
        "code": 0,
        "message": "ok",
        "data": {
            "user": {
                "user_id": current_user.user_id,
                "name": current_user.name,
                "role": current_user.role,
            },
            "decision": decision.model_dump(),
        },
    }


@router.post("/send")
async def send_chat_message(
    payload: UnifiedChatRequest,
    current_user: UserContext = Depends(get_current_user),
):
    """统一对话总入口：先过安全防火墙（Prompt 注入拦截 + 敏感信息脱敏日志），再进 HermesAgent。"""
    logger.info(
        "[对话入口] user=%s(role=%s) | msg=「%s」",
        current_user.name,
        current_user.role,
        mask_pii_for_log(payload.message),
    )

    hit_rule = detect_prompt_injection(payload.message)
    if hit_rule is not None:
        await log_security_block(current_user, hit_rule, payload.message)
        return {
            "code": 0,
            "message": "ok",
            "data": {
                "user": {
                    "user_id": current_user.user_id,
                    "name": current_user.name,
                    "role": current_user.role,
                },
                "module": "security_guard",
                "type": "permission_denied",
                "reply": f"⛔ 安全防火墙拦截：检测到疑似越权或 Prompt 注入语句（命中规则：{hit_rule}），已拒绝执行并记入审计日志！",
                "data": {"blocked_rule": hit_rule},
            },
        }

    agent = get_hermes_agent()
    result = await agent.chat(
        user=current_user,
        message=payload.message,
        is_confirmed=payload.is_confirmed,
    )
    return {
        "code": 0,
        "message": "ok",
        "data": {
            "user": {
                "user_id": current_user.user_id,
                "name": current_user.name,
                "role": current_user.role,
            },
            **result,
        },
    }