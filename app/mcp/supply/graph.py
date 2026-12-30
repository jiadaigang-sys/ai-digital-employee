"""第 12 步 · 物资申领 MCP 内部 LangGraph 状态机（对应文档 07e01）。

核心能力：
1. Redis 24h 缓存 + MySQL t_category_field_mapping 动态品类必填规则
2. Qwen 结构化增量槽位提取（只覆盖新提到的字段，不丢失历史槽位）
3. LangGraph 四节点状态图 + 写库前人工确认栅栏（waiting_confirm）
4. 挂载 PostgreSQL AsyncPostgresSaver，实现服务重启后按 thread_id 秒级断点恢复
"""

import json
import logging
from typing import Any, Literal, Optional, TypedDict

from langchain_core.messages import HumanMessage, SystemMessage
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.graph import END, StateGraph
from pydantic import BaseModel, Field
from sqlalchemy import text

from app.core.database import get_session_factory
from app.core.redis_client import get_redis, make_key
from app.hermes.llm import create_qwen_model

logger = logging.getLogger(__name__)

CATEGORY_CACHE_TTL = 24 * 3600  # 品类规则缓存 24 小时（对应文档 05e）

SLOT_EXTRACT_PROMPT = """你是企业物资申领表单提取助手。请从员工最新一句话中，提取明确提到的申领字段。
规则：
1. 只提取员工本轮话语中**明确给出**的信息，没有提到的字段一律返回 null，严禁猜测或编造！
2. item_category 只能从 ["办公用品", "IT设备", "劳保用品", "其他"] 中选一个（如电脑/笔记本/显示器/键盘/鼠标/服务器属于 "IT设备"；打印纸/笔/本子/椅子属于 "办公用品"）。
3. expected_return_date 若提到归还日期请尽量标准化为 YYYY-MM-DD。"""


class ExtractedSupplySlots(BaseModel):
    """大模型单轮增量槽位提取强契约。"""

    item_category: Optional[Literal["办公用品", "IT设备", "劳保用品", "其他"]] = Field(
        default=None, description="物资大类"
    )
    item_name: Optional[str] = Field(default=None, description="物资名称，如 A4打印纸、MacBook")
    specification: Optional[str] = Field(default=None, description="规格型号")
    quantity: Optional[int] = Field(default=None, ge=1, description="申领数量")
    reason: Optional[str] = Field(default=None, description="申领原因")
    purpose: Optional[str] = Field(default=None, description="IT设备用途说明")
    expected_return_date: Optional[str] = Field(default=None, description="预计归还日期 YYYY-MM-DD")
    size: Optional[str] = Field(default=None, description="劳保用品尺寸规格")


class SupplyRequisitionState(TypedDict, total=False):
    """LangGraph 状态图强类型状态定义（持久化存入 PostgreSQL Checkpointer）。"""

    thread_id: str
    user_id: int
    department_id: int
    user_input: str
    is_confirmed: bool
    item_category: str
    collected_slots: dict[str, Any]
    missing_slots: list[str]
    missing_labels: dict[str, str]
    ask_count: int
    status: str  # need_more_info | waiting_confirm | completed | failed
    prompt_message: str
    card_template: Optional[dict[str, Any]]
    biz_result: Optional[dict[str, Any]]


async def get_category_rules(category: str) -> list[dict[str, Any]]:
    """获取品类必填字段配置：优先读 Redis（24h），未命中回源 MySQL t_category_field_mapping。"""
    cache_key = make_key("cache", "category_rules", category)
    redis = get_redis()
    if redis is not None:
        try:
            cached = await redis.get(cache_key)
            if cached:
                return json.loads(cached)
        except Exception as exc:
            logger.warning("读取品类缓存失败，回源 MySQL: %s", exc)

    factory = get_session_factory()
    async with factory() as session:
        rows = await session.execute(
            text(
                """
                SELECT field_name, field_label, field_type, required, default_value, sort_order
                FROM t_category_field_mapping
                WHERE category = :cat
                ORDER BY sort_order ASC
                """
            ),
            {"cat": category},
        )
        rules = [
            {
                "field_name": r[0],
                "field_label": r[1],
                "field_type": r[2],
                "required": bool(r[3]),
                "default_value": r[4],
                "sort_order": int(r[5]),
            }
            for r in rows.fetchall()
        ]

    if redis is not None and rules:
        try:
            await redis.set(cache_key, json.dumps(rules, ensure_ascii=False), ex=CATEGORY_CACHE_TTL)
        except Exception:
            pass
    return rules


async def extract_and_validate_node(state: SupplyRequisitionState) -> dict[str, Any]:
    """节点 1：增量提取本轮口语槽位，并与品类动态必填规则求差集。"""
    # 若上一轮已是等待确认态，且员工本轮显式点击确认，直接放行给提交节点（省一次 LLM 调用）
    if state.get("status") == "waiting_confirm" and state.get("is_confirmed"):
        return {}

    collected = dict(state.get("collected_slots") or {})
    category = state.get("item_category") or ""
    user_input = (state.get("user_input") or "").strip()

    if user_input:
        llm = create_qwen_model(temperature=0.0).with_structured_output(
            ExtractedSupplySlots, method="function_calling"
        )
        extracted: ExtractedSupplySlots = await llm.ainvoke(
            [
                SystemMessage(content=SLOT_EXTRACT_PROMPT),
                HumanMessage(
                    content=(
                        f"已收集信息：{json.dumps(collected, ensure_ascii=False)}\n"
                        f"员工最新回复：{user_input}"
                    )
                ),
            ]
        )
        if extracted.item_category:
            category = extracted.item_category
        for field_name in (
            "item_name",
            "specification",
            "quantity",
            "reason",
            "purpose",
            "expected_return_date",
            "size",
        ):
            val = getattr(extracted, field_name)
            if val is not None and str(val).strip() != "":
                collected[field_name] = val

    category = category or "办公用品"
    collected.setdefault("quantity", 1)

    # 基础必填：item_name + 对应品类在 t_category_field_mapping 中配置的所有 required=1 字段
    rules = await get_category_rules(category)
    required_fields: list[tuple[str, str]] = [("item_name", "物资名称")]
    for rule in rules:
        if rule["required"]:
            required_fields.append((rule["field_name"], rule["field_label"]))

    missing: list[str] = []
    missing_labels: dict[str, str] = {}
    for fname, flabel in required_fields:
        if not collected.get(fname):
            missing.append(fname)
            missing_labels[fname] = flabel

    ask_count = int(state.get("ask_count") or 0) + (1 if missing else 0)
    return {
        "item_category": category,
        "collected_slots": collected,
        "missing_slots": missing,
        "missing_labels": missing_labels,
        "ask_count": ask_count,
    }


async def generate_ask_node(state: SupplyRequisitionState) -> dict[str, Any]:
    """节点 2：仍有缺失必填项，生成清晰温和的追问提示。"""
    missing = state.get("missing_slots") or []
    labels = state.get("missing_labels") or {}
    item_name = (state.get("collected_slots") or {}).get("item_name") or "该物资"
    missing_cn = "、".join(labels.get(f, f) for f in missing)
    return {
        "status": "need_more_info",
        "prompt_message": (
            f"您申领的【{item_name}】属于「{state.get('item_category')}」，"
            f"还需要补充以下必填信息：{missing_cn}，请直接回复我即可。"
        ),
        "card_template": None,
        "biz_result": None,
    }


async def prepare_confirm_node(state: SupplyRequisitionState) -> dict[str, Any]:
    """节点 3：槽位齐全，进入人工确认栅栏（waiting_confirm），绝不擅自写库。"""
    slots = state.get("collected_slots") or {}
    card = {
        "title": "物资申领核对确认卡片",
        "item_category": state.get("item_category"),
        "item_name": slots.get("item_name"),
        "specification": slots.get("specification") or "默认规格",
        "quantity": slots.get("quantity", 1),
        "purpose": slots.get("purpose"),
        "expected_return_date": slots.get("expected_return_date"),
        "reason": slots.get("reason"),
        "actions": ["确认提交", "取消"],
    }
    return {
        "status": "waiting_confirm",
        "prompt_message": (
            f"已整理好【{slots.get('item_name')} × {slots.get('quantity', 1)}】申领单，"
            f"请核对信息无误后点击【确认提交】。"
        ),
        "card_template": card,
        "biz_result": None,
    }


async def submit_requisition_node(state: SupplyRequisitionState) -> dict[str, Any]:
    """节点 4：员工显式确认后，查询直属主管并真实落库 MySQL t_requisition。"""
    slots = state.get("collected_slots") or {}
    user_id = int(state["user_id"])
    dept_id = int(state.get("department_id") or 1)

    extra_fields = {
        k: slots[k]
        for k in ("purpose", "expected_return_date", "size")
        if slots.get(k) is not None
    }

    factory = get_session_factory()
    async with factory() as session:
        # 自动查找所属部门直属主管作为审批人
        mgr_res = await session.execute(
            text("SELECT manager_user_id FROM t_department WHERE department_id = :did"),
            {"did": dept_id},
        )
        approver_id = mgr_res.scalar_one_or_none() or 1

        insert_res = await session.execute(
            text(
                """
                INSERT INTO t_requisition
                    (user_id, item_category, item_name, specification, quantity,
                     reason, extra_fields, status, approver_id)
                VALUES
                    (:user_id, :item_category, :item_name, :specification, :quantity,
                     :reason, :extra_fields, 'pending', :approver_id)
                """
            ),
            {
                "user_id": user_id,
                "item_category": state.get("item_category", "办公用品"),
                "item_name": slots.get("item_name"),
                "specification": slots.get("specification"),
                "quantity": int(slots.get("quantity", 1)),
                "reason": slots.get("reason") or slots.get("purpose") or "日常办公申领",
                "extra_fields": json.dumps(extra_fields, ensure_ascii=False) if extra_fields else None,
                "approver_id": int(approver_id),
            },
        )
        await session.commit()
        requisition_id = int(insert_res.lastrowid)

    return {
        "status": "completed",
        "prompt_message": f"物资申领单已成功提交！工单号：#{requisition_id}，已推送给主管（ID:{approver_id}）审批。",
        "card_template": None,
        "biz_result": {
            "requisition_id": requisition_id,
            "status": "pending",
            "approver_id": int(approver_id),
            "item_category": state.get("item_category"),
            "item_name": slots.get("item_name"),
            "extra_fields": extra_fields,
        },
    }


def route_after_validate(state: SupplyRequisitionState) -> str:
    """条件边路由：决定下一步去追问、弹确认卡，还是正式落库提交。"""
    if state.get("status") == "waiting_confirm" and state.get("is_confirmed"):
        return "submit_requisition"
    if state.get("missing_slots"):
        return "generate_ask"
    return "prepare_confirm"


def build_supply_graph(checkpointer: AsyncPostgresSaver):
    """组装并编译挂载 PostgreSQL Checkpointer 的物资申领状态图。"""
    builder = StateGraph(SupplyRequisitionState)
    builder.add_node("validate", extract_and_validate_node)
    builder.add_node("generate_ask", generate_ask_node)
    builder.add_node("prepare_confirm", prepare_confirm_node)
    builder.add_node("submit_requisition", submit_requisition_node)

    builder.set_entry_point("validate")
    builder.add_conditional_edges(
        "validate",
        route_after_validate,
        {
            "generate_ask": "generate_ask",
            "prepare_confirm": "prepare_confirm",
            "submit_requisition": "submit_requisition",
        },
    )
    builder.add_edge("generate_ask", END)
    builder.add_edge("prepare_confirm", END)
    builder.add_edge("submit_requisition", END)
    return builder.compile(checkpointer=checkpointer)