"""第 5 站 · 飞书开放平台 Webhook 事件与交互卡片回调适配（对应文档 05e / 09a / 10）。

实现标准生产契约：
1. url_verification：飞书开发者后台配置回调地址时的自动握手响应；
2. 5 分钟消息去重（Redis dep:sess:dedup:{message_id}）：抵御飞书网络重试导致的重复下单；
3. 白名单硬拦截 + 身份解析 + HermesAgent 全模块调度 + 飞书 Interactive Card 结构体组装。
"""

import json
import logging
from typing import Any

from fastapi import APIRouter, HTTPException, Request

from app.core.auth import enforce_whitelist, resolve_user_from_open_id
from app.core.redis_client import get_redis, make_key
from app.hermes.agent import get_hermes_agent

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/webhook", tags=["飞书开放平台回调"])

DEDUP_TTL_SECONDS = 300  # 5 分钟消息防重（文档 05e: dep:sess:dedup:{message_id}）


def build_feishu_card(agent_result: dict[str, Any]) -> dict[str, Any]:
    """将 HermesAgent 返回载荷转换为飞书官方 Interactive Card JSON（对应文档 09a）。"""
    res_type = agent_result.get("type", "text")
    reply = agent_result.get("reply", "")
    module = agent_result.get("module", "assistant")

    header_color = "blue"
    title = "AI 数字员工助手"
    if res_type == "permission_denied":
        header_color = "red"
        title = "重要提示 / 驳回或权限拦截"
    elif res_type == "interactive_card":
        header_color = "orange"
        title = "请核对并确认提交"
    elif res_type == "approval_card":
        header_color = "orange"
        title = "主管待办审批卡片"
    elif res_type == "success_card":
        header_color = "green"
        title = "业务办理成功"
    elif res_type == "rag_answer":
        header_color = "indigo"
        title = "企业制度知识库解答"

    elements: list[dict[str, Any]] = []

    if res_type == "approval_card":
        # 每条待办单独渲染一行明细 + 独立的【同意 #ID】【驳回 #ID】按钮（最多展示 5 条）
        all_pending = (agent_result.get("data") or {}).get("all_pending") or []
        elements.append(
            {
                "tag": "markdown",
                "content": f"共查到 **{len(all_pending)}** 条待您审批的单据（逐条点击下方按钮即可实时审批）：",
            }
        )
        for item in all_pending[:5]:
            bid = item["business_id"]
            btype = item["business_type"]
            bname = item["business_name"]
            elements.append({"tag": "hr"})
            elements.append(
                {
                    "tag": "markdown",
                    "content": f"**【{bname} #{bid}】** {item['summary']}",
                }
            )
            elements.append(
                {
                    "tag": "action",
                    "actions": [
                        {
                            "tag": "button",
                            "text": {"tag": "plain_text", "content": f"✅ 同意 #{bid}"},
                            "type": "primary",
                            "value": {
                                "action": "approve_biz",
                                "business_type": btype,
                                "business_id": bid,
                            },
                        },
                        {
                            "tag": "button",
                            "text": {"tag": "plain_text", "content": f"❌ 驳回 #{bid}"},
                            "type": "danger",
                            "value": {
                                "action": "reject_biz",
                                "business_type": btype,
                                "business_id": bid,
                            },
                        },
                    ],
                }
            )
        elements.append(
            {"tag": "note", "elements": [{"tag": "plain_text", "content": f"处理模块：{module}"}]}
        )
    else:
        elements.append({"tag": "markdown", "content": reply})
        elements.append(
            {"tag": "note", "elements": [{"tag": "plain_text", "content": f"处理模块：{module}"}]}
        )
        if res_type == "interactive_card":
            elements.append(
                {
                    "tag": "action",
                    "actions": [
                        {
                            "tag": "button",
                            "text": {"tag": "plain_text", "content": "确认提交"},
                            "type": "primary",
                            "value": {"action": "confirm", "thread_id": agent_result.get("thread_id")},
                        },
                        {
                            "tag": "button",
                            "text": {"tag": "plain_text", "content": "取消"},
                            "type": "default",
                            "value": {"action": "cancel", "thread_id": agent_result.get("thread_id")},
                        },
                    ],
                }
            )

    return {
        "config": {"wide_screen_mode": True},
        "header": {"template": header_color, "title": {"tag": "plain_text", "content": title}},
        "elements": elements,
    }


async def _is_duplicate_message(message_id: str) -> bool:
    """基于 Redis SET NX EX 300 实现飞书事件绝对幂等去重。"""
    if not message_id:
        return False
    redis = get_redis()
    if redis is None:
        return False
    key = make_key("sess", "dedup", message_id)
    is_new = await redis.set(key, "1", nx=True, ex=DEDUP_TTL_SECONDS)
    return not bool(is_new)


@router.post("/feishu")
async def feishu_event_webhook(request: Request):
    """飞书开放平台事件订阅统一入口（兼容 url_verification 与 im.message.receive_v1）。"""
    body: dict[str, Any] = await request.json()

    if body.get("type") == "url_verification" and "challenge" in body:
        return {"challenge": body["challenge"]}

    header = body.get("header") or {}
    event = body.get("event") or {}
    event_type = header.get("event_type", "")
    message = event.get("message") or {}
    sender = event.get("sender") or {}

    message_id = message.get("message_id") or header.get("event_id") or ""
    open_id = (sender.get("sender_id") or {}).get("open_id") or body.get("open_id") or ""

    if not open_id:
        raise HTTPException(status_code=400, detail="缺少合法的飞书发送者 open_id")

    raw_content = message.get("content") or "{}"
    if isinstance(raw_content, str):
        try:
            text_msg = json.loads(raw_content).get("text", raw_content)
        except json.JSONDecodeError:
            text_msg = raw_content
    else:
        text_msg = str(raw_content)

    if len(text_msg) > 4000:
        raise HTTPException(status_code=400, detail="消息长度超限（最多 4000 字符）")

    if await _is_duplicate_message(message_id):
        logger.info("命中飞书消息去重缓存，跳过重复执行: message_id=%s", message_id)
        return {"code": 0, "dedup": True, "message": "duplicate event ignored"}

    enforce_whitelist(open_id)
    user = await resolve_user_from_open_id(open_id)
    is_confirmed = bool((body.get("action") or {}).get("value", {}).get("action") == "confirm")

    agent_res = await get_hermes_agent().chat(
        user=user,
        message=text_msg,
        is_confirmed=is_confirmed,
    )
    card = build_feishu_card(agent_res)
    return {
        "code": 0,
        "dedup": False,
        "event_type": event_type or "im.message.receive_v1",
        "user": {"user_id": user.user_id, "name": user.name, "role": user.role},
        "agent_result": agent_res,
        "feishu_card": card,
    }