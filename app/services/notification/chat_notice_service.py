"""支持在飞书 / 网页聊天框里用自然语言直接发全员通知与节假日放假通知（仅 HR / 管理员可用）。

双通道实时触达：
1. 写入 MySQL t_notification_log（Vue 3 网页工作台 3 秒内自动弹窗）；
2. 自动识别已绑定真实飞书 open_id 的在职员工，实时调用飞书 OpenAPI 主动推送 Interactive Card！
"""

import json
import logging
import re
from datetime import date
from typing import Any, Optional

import httpx
from fastapi import HTTPException
from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel, Field
from sqlalchemy import text

from app.config.settings import settings
from app.core.database import get_session_factory
from app.hermes.llm import create_qwen_model
from app.schemas.auth import UserContext
from app.services.ops.pack2_extensions import create_holiday_notice

logger = logging.getLogger(__name__)
FEISHU_API_BASE = "https://open.feishu.cn/open-apis"
REAL_FEISHU_OPEN_ID_RE = re.compile(r"^ou_[0-9a-f]{32}$")


class ParsedNoticePublish(BaseModel):
    """从 HR / 管理员自然语言中提取的通知结构化参数。"""

    is_holiday: bool = Field(
        default=False, description="是否是节假日放假安排通知（含具体放假起止日期时为 True）"
    )
    title: str = Field(description="正式通知标题，如：关于2027年清明节放假安排的通知")
    content: str = Field(description="清晰、礼貌的通知正文内容")
    holiday_name: Optional[str] = Field(default=None, description="节日名称，如：清明节、五一劳动节")
    start_date: Optional[str] = Field(default=None, description="放假开始日期 YYYY-MM-DD")
    end_date: Optional[str] = Field(default=None, description="放假结束日期 YYYY-MM-DD")
    workday_arrangement: str = Field(default="无调休补班", description="调休或补班安排")


def is_publish_notice_intent(msg: str) -> bool:
    """判断用户是否在聊天中要求「发布通知 / 发全员公告」。"""
    if any(q in msg for q in ("怎么放假", "放几天", "什么时候放假", "有哪些假期", "查一下", "查看")):
        return False
    if any(k in msg for k in ("通知全员", "通知大家", "群发通知")):
        return True
    has_verb = any(v in msg for v in ("发", "推送", "广播", "下发"))
    has_noun = any(n in msg for n in ("通知", "公告", "放假安排"))
    return has_verb and has_noun


async def _fetch_feishu_token() -> str | None:
    """按当前 .env 中的 FEISHU_APP_ID 实时获取飞书 tenant_access_token。"""
    if not settings.FEISHU_APP_ID or not settings.FEISHU_APP_SECRET:
        return None
    try:
        async with httpx.AsyncClient(timeout=6.0) as client:
            resp = await client.post(
                f"{FEISHU_API_BASE}/auth/v3/tenant_access_token/internal",
                json={"app_id": settings.FEISHU_APP_ID, "app_secret": settings.FEISHU_APP_SECRET},
            )
            data = resp.json()
            if data.get("code") == 0:
                return data.get("tenant_access_token")
            logger.warning("获取飞书推送 Token 失败: %s", data)
    except Exception as exc:
        logger.warning("请求飞书 Token 异常: %s", exc)
    return None


async def _push_feishu_cards_to_real_users(
    open_ids: list[str], title: str, body: str
) -> int:
    """直接调用飞书 OpenAPI 向绑定了真实飞书 open_id 的用户主动推送交互卡片。"""
    real_oids = [oid for oid in open_ids if oid and REAL_FEISHU_OPEN_ID_RE.match(oid)]
    if not real_oids:
        return 0
    token = await _fetch_feishu_token()
    if not token:
        return 0

    card = {
        "config": {"wide_screen_mode": True},
        "header": {"template": "blue", "title": {"tag": "plain_text", "content": title[:60]}},
        "elements": [
            {"tag": "markdown", "content": body},
            {"tag": "note", "elements": [{"tag": "plain_text", "content": "AI 数字员工平台 · 实时全员广播"}]},
        ],
    }
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    pushed_feishu = 0
    async with httpx.AsyncClient(timeout=8.0) as client:
        for oid in set(real_oids):
            try:
                resp = await client.post(
                    f"{FEISHU_API_BASE}/im/v1/messages",
                    params={"receive_id_type": "open_id"},
                    headers=headers,
                    json={
                        "receive_id": oid,
                        "msg_type": "interactive",
                        "content": json.dumps(card, ensure_ascii=False),
                    },
                )
                d = resp.json()
                if d.get("code") == 0:
                    pushed_feishu += 1
                    logger.info("已向真实飞书用户 %s 主动推送通知卡片！", oid)
                else:
                    logger.warning("飞书主动推送失败 (%s): %s", oid, d)
            except Exception as exc:
                logger.warning("飞书主动推送异常 (%s): %s", oid, exc)
    return pushed_feishu


async def _broadcast_notification_to_all_active(
    scene: str, title: str, body: str, sender_name: str
) -> tuple[int, int]:
    """同时写入 MySQL 站内通知 + 实时推送真实飞书客户端卡片。"""
    factory = get_session_factory()
    open_ids: list[str] = []
    full_body = f"{body}\n\n发布人：{sender_name}"
    async with factory() as session:
        users = (
            await session.execute(
                text("SELECT user_id, feishu_open_id FROM t_user WHERE status = 'active'")
            )
        ).fetchall()
        for uid, oid in users:
            if oid:
                open_ids.append(str(oid))
            await session.execute(
                text(
                    """
                    INSERT INTO t_notification_log
                        (scene, target_user_id, title, body, channel, status, sent_at)
                    VALUES
                        (:sc, :uid, :title, :body, 'FEISHU', 'SENT', NOW())
                    """
                ),
                {
                    "sc": scene[:32],
                    "uid": int(uid),
                    "title": title[:250],
                    "body": full_body,
                },
            )
        await session.commit()

    feishu_cnt = await _push_feishu_cards_to_real_users(open_ids, title, full_body)
    return len(users), feishu_cnt


async def handle_publish_notice_chat(user: UserContext, message: str) -> dict[str, Any]:
    """处理 HR / 管理员在飞书或工作台发出的自然语言发通知请求。"""
    if user.role not in {"hr", "admin"}:
        return {
            "module": "holiday_notice",
            "type": "permission_denied",
            "reply": "⛔ 权限拦截：仅 HR 专员或系统管理员有权向全员发布通知/公告！",
            "data": {"status_code": 403},
        }

    llm = create_qwen_model(temperature=0.0).with_structured_output(ParsedNoticePublish)
    today_str = date.today().isoformat()
    parsed: ParsedNoticePublish = await llm.ainvoke(
        [
            SystemMessage(
                content=(
                    f"你是企业 HR 行政通知提取助手。今天日期是 {today_str}。"
                    "请从用户输入中准确提取通知标题、正文；如果是节假日放假通知，提取节日名、起止日期（YYYY-MM-DD，若未写年份默认推算为接下来最近的日期）和调休安排。"
                )
            ),
            HumanMessage(content=message),
        ]
    )

    if parsed.is_holiday and parsed.start_date and parsed.end_date:
        try:
            res = await create_holiday_notice(
                user=user,
                title=parsed.title,
                holiday_name=parsed.holiday_name or "法定节假日",
                start_date=parsed.start_date,
                end_date=parsed.end_date,
                workday_arrangement=parsed.workday_arrangement,
                notice_content=parsed.content,
            )
            total_u, feishu_u = await _broadcast_notification_to_all_active(
                scene="holiday_notice",
                title=f"📢 {parsed.title}",
                body=(
                    f"**放假时间**：{parsed.start_date} ~ {parsed.end_date}\n"
                    f"**调休安排**：{parsed.workday_arrangement}\n"
                    f"**通知内容**：{parsed.content}"
                ),
                sender_name=user.name,
            )
            return {
                "module": "holiday_notice",
                "type": "success_card",
                "reply": (
                    f"✅ 全员节假日通知已正式发布！（单号 #{res['notice_id']}）\n"
                    f"- 标题：{parsed.title}\n"
                    f"- 时间：{parsed.start_date} ~ {parsed.end_date}（{parsed.workday_arrangement}）\n"
                    f"- 触达结果：已覆盖全公司 **{total_u} 名**员工，并向 **{feishu_u} 位**真实飞书客户端主动推送了通知卡片！"
                ),
                "data": res,
            }
        except HTTPException as exc:
            return {
                "module": "holiday_notice",
                "type": "permission_denied" if exc.status_code == 403 else "error",
                "reply": f"⚠️ 发布失败：{exc.detail}",
                "data": None,
            }

    total_u, feishu_u = await _broadcast_notification_to_all_active(
        scene="company_notice",
        title=f"📢 {parsed.title}",
        body=parsed.content,
        sender_name=user.name,
    )
    return {
        "module": "notification_center",
        "type": "success_card",
        "reply": (
            f"✅ 全员通知已发送成功！\n"
            f"- 标题：{parsed.title}\n"
            f"- 内容：{parsed.content}\n"
            f"- 触达结果：已写入 **{total_u} 名**员工收件箱，并向 **{feishu_u} 位**真实飞书客户端实时推送了卡片！"
        ),
        "data": {"title": parsed.title, "pushed_count": total_u, "feishu_pushed": feishu_u},
    }