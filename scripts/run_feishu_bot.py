"""真实飞书客户端长连接机器人终极版（文字 + 发票图片 OCR + 文档拖入热更新知识库 + 交互卡片回调）。

已完整支持：
1. 单聊与群聊 @机器人 文字对话 -> Prompt 注入拦截 -> HermesAgent 8大业务模块
2. 直接发送发票图片（msg_type == "image"）-> 拉取飞书原图 -> Qwen3-VL OCR + 差旅规则引擎 -> 回发核算卡片
3. 直接拖入 PDF/Word/Markdown 文档（msg_type == "file"）-> HR/管理员鉴权 -> 自动归档旧版 + 切块向量化入 Zilliz Cloud 热更新知识库！
4. 交互卡片按钮点击回调（物资/请假二次确认提交 + 主管逐条一键同意/驳回审批）
5. 开发演示模式斜杠指令 `/切角色 员工|主管|HR|销售|管理员`、`/通知`、`/我是谁`

用法：
    .\.venv\Scripts\python.exe -m scripts.run_feishu_bot
"""

import asyncio
import base64
import io
import json
import logging
import re
import sys
import threading
from dataclasses import asdict
from datetime import date

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

import lark_oapi as lark
from fastapi import HTTPException, UploadFile
from lark_oapi.api.im.v1 import (
    CreateMessageRequest,
    CreateMessageRequestBody,
    GetMessageResourceRequest,
    P2ImMessageReceiveV1,
    ReplyMessageRequest,
    ReplyMessageRequestBody,
)
from lark_oapi.event.callback.model.p2_card_action_trigger import (
    P2CardActionTrigger,
    P2CardActionTriggerResponse,
)

from app.api.v1.feishu_webhook import _is_duplicate_message, build_feishu_card
from app.api.v1.knowledge import upload_and_index_document
from app.config.settings import settings
from app.core.auth import enforce_whitelist, resolve_user_from_open_id
from app.core.database import close_mysql, init_mysql
from app.core.milvus_client import close_milvus, init_milvus
from app.core.postgres_pool import close_postgres_checkpointer, init_postgres_checkpointer
from app.core.redis_client import close_redis, init_redis
from app.core.security_guard import (
    detect_prompt_injection,
    log_security_block,
    mask_pii_for_log,
)
from app.hermes.agent import get_hermes_agent
from app.services.approval.approval_service import execute_approval_action
from app.services.dev_role_switcher import maybe_handle_dev_role_command
from app.services.expense.expense_service import list_my_expenses_and_trips
from app.services.expense.ocr_service import QwenVLOCRService
from app.services.expense.rule_engine import ExpenseRuleEngine

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
)
logger = logging.getLogger("feishu_bot")

_bg_loop: asyncio.AbstractEventLoop | None = None
_lark_api_client: lark.Client | None = None


def _start_background_loop() -> asyncio.AbstractEventLoop:
    ready_evt = threading.Event()
    loop_holder: list[asyncio.AbstractEventLoop] = []

    def _runner() -> None:
        loop = asyncio.SelectorEventLoop() if sys.platform == "win32" else asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        loop_holder.append(loop)
        ready_evt.set()
        loop.run_forever()

    t = threading.Thread(target=_runner, daemon=True, name="ai-employee-async-loop")
    t.start()
    ready_evt.wait()
    return loop_holder[0]


async def _init_all_infra() -> None:
    await init_postgres_checkpointer()
    await init_mysql()
    await init_redis()
    await init_milvus()
    logger.info("四套底层存储底座初始化完成，准备接收飞书实时消息（文字 + 发票图片 + 知识库文件 + 卡片回调）！")


async def _close_all_infra() -> None:
    await close_milvus()
    await close_redis()
    await close_mysql()
    await close_postgres_checkpointer()
    logger.info("四套底层存储资源已安全释放")


def _reply_card_to_message(message_id: str, card_dict: dict) -> None:
    assert _lark_api_client is not None
    req = (
        ReplyMessageRequest.builder()
        .message_id(message_id)
        .request_body(
            ReplyMessageRequestBody.builder()
            .msg_type("interactive")
            .content(json.dumps(card_dict, ensure_ascii=False))
            .build()
        )
        .build()
    )
    resp = _lark_api_client.im.v1.message.reply(req)
    if not resp.success():
        logger.error("回复飞书卡片失败: code=%s, msg=%s", resp.code, resp.msg)


def _send_card_to_chat(chat_id: str, card_dict: dict) -> None:
    assert _lark_api_client is not None
    req = (
        CreateMessageRequest.builder()
        .receive_id_type("chat_id")
        .request_body(
            CreateMessageRequestBody.builder()
            .receive_id(chat_id)
            .msg_type("interactive")
            .content(json.dumps(card_dict, ensure_ascii=False))
            .build()
        )
        .build()
    )
    resp = _lark_api_client.im.v1.message.create(req)
    if not resp.success():
        logger.error("推送飞书卡片失败: code=%s, msg=%s", resp.code, resp.msg)


def _download_feishu_resource(message_id: str, file_key: str, res_type: str) -> bytes:
    """调用飞书 GetMessageResource 接口下载图片（type='image'）或文档附件（type='file'）。"""
    assert _lark_api_client is not None
    req = (
        GetMessageResourceRequest.builder()
        .message_id(message_id)
        .file_key(file_key)
        .type(res_type)
        .build()
    )
    resp = _lark_api_client.im.v1.message_resource.get(req)
    if not resp.success() or not resp.file:
        raise RuntimeError(f"下载飞书资源({res_type})失败: code={resp.code}, msg={resp.msg}")
    return resp.file.read()


async def _process_file_message_async(
    open_id: str, message_id: str, file_key: str, file_name: str
) -> None:
    """异步处理飞书文件附件 -> HR/管理员鉴权 -> 解析 PDF/Word/MD -> 软归档旧版 + 向量化热更新知识库！"""
    try:
        if await _is_duplicate_message(message_id):
            return
        enforce_whitelist(open_id)
        user = await resolve_user_from_open_id(open_id)
        logger.info("[知识库热更新] 员工=%s(role=%s) | 文件=%s", user.name, user.role, file_name)

        if user.role not in {"admin", "hr"}:
            deny_card = build_feishu_card(
                {
                    "type": "permission_denied",
                    "module": "knowledge_hot_reload",
                    "reply": "⛔ 权限拦截：仅 HR 专员或系统管理员有权通过上传文档更新企业知识库！",
                }
            )
            await asyncio.to_thread(_reply_card_to_message, message_id, deny_card)
            return

        file_bytes = await asyncio.to_thread(
            _download_feishu_resource, message_id, file_key, "file"
        )
        upload = UploadFile(file=io.BytesIO(file_bytes), filename=file_name)
        resp = await upload_and_index_document(
            file=upload,
            title="",
            category="policy",
            version=f"feishu_{date.today().isoformat()}",
            permission_level="internal",
            current_user=user,
        )
        d = resp["data"]
        archived_tip = (
            f"已自动软下线旧版本文档 ID：`{d['archived_old_doc_ids']}`"
            if d["archived_old_doc_ids"]
            else "全新文档首次入库"
        )
        ok_card = build_feishu_card(
            {
                "type": "success_card",
                "module": "knowledge_hot_reload",
                "reply": (
                    f"📚 **企业知识库热更新成功！**\n"
                    f"- 文档标题：**{d['title']}**（`#{d['document_id']}`，格式：`{d['file_type']}`）\n"
                    f"- 版本状态：{archived_tip}\n"
                    f"- 向量索引：已完成切块并写入 Zilliz Cloud 共 **{d['chunk_count']} 个**知识分块\n\n"
                    f"现在全员直接在飞书提问即可检索到这份最新制度内容！"
                ),
            }
        )
        await asyncio.to_thread(_reply_card_to_message, message_id, ok_card)
    except HTTPException as exc:
        err_card = build_feishu_card(
            {
                "type": "permission_denied" if exc.status_code == 403 else "text",
                "module": "knowledge_hot_reload",
                "reply": f"⚠️ 文档入库被拒绝：{exc.detail}",
            }
        )
        await asyncio.to_thread(_reply_card_to_message, message_id, err_card)
    except Exception as exc:
        logger.exception("处理飞书文档热更新异常: %s", exc)
        err_card = build_feishu_card(
            {
                "type": "permission_denied",
                "module": "knowledge_hot_reload",
                "reply": f"⚠️ 文档解析或向量入库失败：{exc}",
            }
        )
        await asyncio.to_thread(_reply_card_to_message, message_id, err_card)


async def _process_image_message_async(
    open_id: str, message_id: str, image_key: str
) -> None:
    """异步处理飞书发票图片 -> Qwen3-VL 多模态 OCR -> 差标规则引擎校验 -> 回发核算卡片。"""
    try:
        if await _is_duplicate_message(message_id):
            return
        enforce_whitelist(open_id)
        user = await resolve_user_from_open_id(open_id)
        logger.info("[发票识图] 员工=%s | image_key=%s", user.name, image_key)

        img_bytes = await asyncio.to_thread(
            _download_feishu_resource, message_id, image_key, "image"
        )
        data_uri = f"data:image/jpeg;base64,{base64.b64encode(img_bytes).decode('ascii')}"

        ocr_svc = QwenVLOCRService()
        ocr_res = await ocr_svc.recognize_invoice(data_uri, request_id=f"FS_{image_key[:12]}")
        ocr_dict = asdict(ocr_res)

        info = await list_my_expenses_and_trips(user)
        trips = [t for t in info["trips"] if t["status"] in ("approved", "completed")]
        if trips:
            t0 = trips[0]
            dest = t0["destination"]
            t_start = date.fromisoformat(t0["start_date"][:10])
            t_end = date.fromisoformat(t0["end_date"][:10])
            days = max((t_end - t_start).days + 1, 1)
            nights = max((t_end - t_start).days, 1)
            trip_desc = f"#{t0['trip_id']} {dest}（{t_start} ~ {t_end}）"
        else:
            dest = "上海"
            t_start = date.fromisoformat(ocr_res.invoice_date) if ocr_res.invoice_date else date.today()
            t_end, days, nights = t_start, 1, 1
            trip_desc = f"默认参照行程（{dest} · {t_start}）"

        engine = ExpenseRuleEngine()
        report = await engine.check_invoice_against_trip(
            ocr_data=ocr_dict,
            destination=dest,
            trip_start=t_start,
            trip_end=t_end,
            nights=nights,
            days=days,
            user_role=user.role,
            position_level=user.position_level,
        )

        math_str = "✅ 价税自洽通过" if ocr_res.math_check_passed else "⚠️ 价税合计异常，请人工复核"
        if report.passed:
            rule_lines = "✅ 差标合规校验全部通过！"
            card_type = "success_card"
        else:
            v_str = "\n".join(f"  - [{v.rule_name}] {v.message}" for v in report.violations)
            rule_lines = f"⚠️ 差标预警/拦截：\n{v_str}"
            card_type = "text"

        reply = (
            f"🧾 **Qwen3-VL 多模态发票识别与差标预审结果**\n"
            f"- 发票类型：{ocr_res.invoice_type or '未识别'}（分类：{report.category}）\n"
            f"- 代码/号码：`{ocr_res.invoice_code or '-'}` / `{ocr_res.invoice_number or '-'}`\n"
            f"- 开票日期：{ocr_res.invoice_date or '-'}\n"
            f"- 购买方抬头：{ocr_res.buyer_name or '-'}\n"
            f"- 销售方：{ocr_res.seller_name or '-'}\n"
            f"- 票面金额：**¥{report.invoice_amount:.2f}**（{math_str}）\n"
            f"- 关联行程：{trip_desc}\n"
            f"- 自动派生免票餐补：**¥{report.meal_allowance:.2f}**｜预计可报销总计：**¥{report.total_reimbursable:.2f}**\n\n"
            f"{rule_lines}"
        )
        card = build_feishu_card({"type": card_type, "module": "expense_vl_ocr", "reply": reply})
        await asyncio.to_thread(_reply_card_to_message, message_id, card)
    except Exception as exc:
        logger.exception("处理飞书发票图片异常: %s", exc)
        err_card = build_feishu_card(
            {"type": "permission_denied", "module": "expense_vl_ocr", "reply": f"⚠️ 发票识别失败：{exc}"}
        )
        await asyncio.to_thread(_reply_card_to_message, message_id, err_card)


async def _process_text_message_async(
    open_id: str, message_id: str, text_msg: str
) -> None:
    """异步处理飞书文本消息：去重 -> 白名单 -> 角色切换 -> Prompt 注入护盾 -> HermesAgent。"""
    try:
        if await _is_duplicate_message(message_id):
            logger.info("命中飞书 5 分钟去重缓存，跳过重复消息: %s", message_id)
            return

        enforce_whitelist(open_id)

        switch_res = await maybe_handle_dev_role_command(open_id, text_msg)
        if switch_res is not None:
            card = build_feishu_card(switch_res)
            await asyncio.to_thread(_reply_card_to_message, message_id, card)
            return

        user = await resolve_user_from_open_id(open_id)
        logger.info(
            "[处理中] 员工=%s(id=%s, role=%s) | 脱敏内容=「%s」",
            user.name,
            user.user_id,
            user.role,
            mask_pii_for_log(text_msg),
        )

        # Prompt 注入安全防火墙（与 HTTP 入口完全对齐）
        hit_rule = detect_prompt_injection(text_msg)
        if hit_rule is not None:
            await log_security_block(user, hit_rule, text_msg)
            blk_card = build_feishu_card(
                {
                    "type": "permission_denied",
                    "module": "security_guard",
                    "reply": f"⛔ 安全防火墙拦截：检测到疑似越权或 Prompt 注入语句（命中规则：{hit_rule}），已拒绝执行并记入审计日志！",
                }
            )
            await asyncio.to_thread(_reply_card_to_message, message_id, blk_card)
            return

        result = await get_hermes_agent().chat(user=user, message=text_msg)
        card = build_feishu_card(result)
        await asyncio.to_thread(_reply_card_to_message, message_id, card)
    except Exception as exc:
        logger.exception("处理飞书消息异常: %s", exc)
        err_card = build_feishu_card(
            {"type": "permission_denied", "module": "gateway", "reply": f"⚠️ 处理异常：{exc}"}
        )
        await asyncio.to_thread(_reply_card_to_message, message_id, err_card)


async def _process_card_action_async(
    open_id: str, chat_id: str, payload_val: dict
) -> None:
    """异步处理飞书交互卡片按钮（物资/请假确认提交 + 主管逐条一键同意/驳回审批）。"""
    try:
        enforce_whitelist(open_id)
        user = await resolve_user_from_open_id(open_id)
        action_name = str(payload_val.get("action", "confirm"))

        if action_name in ("approve_biz", "reject_biz"):
            act = "approve" if action_name == "approve_biz" else "reject"
            res = await execute_approval_action(
                user=user,
                business_type=payload_val["business_type"],
                business_id=int(payload_val["business_id"]),
                action=act,
                comment="主管点击飞书卡片一键审批",
            )
            result = {"module": "approval", "type": "success_card", "reply": res["message"]}
        elif action_name == "confirm":
            result = await get_hermes_agent().chat(
                user=user, message="确认提交", is_confirmed=True
            )
        else:
            result = await get_hermes_agent().chat(
                user=user, message="取消", is_confirmed=False
            )

        card = build_feishu_card(result)
        if chat_id:
            await asyncio.to_thread(_send_card_to_chat, chat_id, card)
    except Exception as exc:
        logger.exception("处理飞书卡片回调异常: %s", exc)
        if chat_id:
            err_card = build_feishu_card(
                {"type": "permission_denied", "module": "approval", "reply": f"⚠️ 操作失败：{exc}"}
            )
            await asyncio.to_thread(_send_card_to_chat, chat_id, err_card)


def on_im_message_receive(data: P2ImMessageReceiveV1) -> None:
    """飞书长连接消息回调（3 秒内快速 ACK，重活全交后台异步循环）。"""
    event = data.event
    if not event or not event.message or not event.sender:
        return

    open_id = event.sender.sender_id.open_id if event.sender.sender_id else ""
    message_id = event.message.message_id or ""
    msg_type = event.message.message_type or ""
    raw_content = event.message.content or "{}"

    logger.info("[收到飞书消息] open_id=%s | msg_type=%s | message_id=%s", open_id, msg_type, message_id)
    assert _bg_loop is not None

    # 1. 文档附件消息（PDF / Word / Markdown）-> HR/管理员一键热更新企业知识库！
    if msg_type == "file":
        try:
            content_obj = json.loads(raw_content)
            file_key = content_obj.get("file_key", "")
            file_name = content_obj.get("file_name", "uploaded.md")
        except json.JSONDecodeError:
            file_key, file_name = "", ""
        if file_key and open_id:
            asyncio.run_coroutine_threadsafe(
                _process_file_message_async(open_id, message_id, file_key, file_name),
                _bg_loop,
            )
        return

    # 2. 图片消息 -> Qwen3-VL 多模态发票 OCR + 规则引擎预审！
    if msg_type == "image":
        try:
            image_key = json.loads(raw_content).get("image_key", "")
        except json.JSONDecodeError:
            image_key = ""
        if image_key and open_id:
            asyncio.run_coroutine_threadsafe(
                _process_image_message_async(open_id, message_id, image_key),
                _bg_loop,
            )
        return

    if msg_type != "text":
        tip_card = build_feishu_card(
            {
                "type": "text",
                "module": "feishu_bot",
                "reply": "支持「文字对话」「直接发发票照片 OCR」「HR/管理员拖入 PDF/Word/Markdown 热更新知识库」！",
            }
        )
        _reply_card_to_message(message_id, tip_card)
        return

    try:
        text_msg = json.loads(raw_content).get("text", "")
    except json.JSONDecodeError:
        text_msg = raw_content

    text_msg = re.sub(r"@_user_\d+\s*", "", text_msg).strip()
    if not text_msg or not open_id:
        return

    asyncio.run_coroutine_threadsafe(
        _process_text_message_async(open_id, message_id, text_msg),
        _bg_loop,
    )


def on_card_action_trigger(data: P2CardActionTrigger) -> P2CardActionTriggerResponse:
    """飞书交互卡片按钮点击回调。"""
    event = data.event
    open_id = event.operator.open_id if (event and event.operator) else ""
    chat_id = event.context.open_chat_id if (event and event.context) else ""
    val = (event.action.value or {}) if (event and event.action) else {}

    logger.info("[收到飞书卡片点击] open_id=%s | val=%s", open_id, val)
    assert _bg_loop is not None
    asyncio.run_coroutine_threadsafe(
        _process_card_action_async(open_id, chat_id, val),
        _bg_loop,
    )
    return P2CardActionTriggerResponse({"toast": {"type": "info", "content": "已收到操作，正在处理..."}})


def main() -> None:
    global _bg_loop, _lark_api_client

    if not settings.FEISHU_APP_ID or not settings.FEISHU_APP_SECRET:
        raise SystemExit("请先在项目根目录 .env 中填入真实的 FEISHU_APP_ID 和 FEISHU_APP_SECRET！")

    _bg_loop = _start_background_loop()
    asyncio.run_coroutine_threadsafe(_init_all_infra(), _bg_loop).result()

    _lark_api_client = (
        lark.Client.builder()
        .app_id(settings.FEISHU_APP_ID)
        .app_secret(settings.FEISHU_APP_SECRET)
        .log_level(lark.LogLevel.INFO)
        .build()
    )

    event_handler = (
        lark.EventDispatcherHandler.builder("", "")
        .register_p2_im_message_receive_v1(on_im_message_receive)
        .register_p2_card_action_trigger(on_card_action_trigger)
        .build()
    )

    ws_client = lark.ws.Client(
        app_id=settings.FEISHU_APP_ID,
        app_secret=settings.FEISHU_APP_SECRET,
        event_handler=event_handler,
        log_level=lark.LogLevel.INFO,
    )

    logger.info("正在建立飞书开放平台 WebSocket 长连接... (按 Ctrl+C 退出)")
    try:
        ws_client.start()
    except KeyboardInterrupt:
        logger.info("收到退出信号，正在关闭连接...")
    finally:
        asyncio.run_coroutine_threadsafe(_close_all_infra(), _bg_loop).result()
        _bg_loop.call_soon_threadsafe(_bg_loop.stop)


if __name__ == "__main__":
    main()