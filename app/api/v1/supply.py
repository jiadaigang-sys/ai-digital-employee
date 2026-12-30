"""第 12 步 · 物资申领多轮状态机接口（对应文档 07e01）。"""

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from app.core.auth import get_current_user
from app.mcp.supply.graph import build_supply_graph
from app.schemas.auth import UserContext
from app.schemas.interaction import InteractionStatus, McpInteractionPayload

router = APIRouter(prefix="/api/v1/supply", tags=["物资申领状态机 (LangGraph)"])


class SupplyTurnRequest(BaseModel):
    thread_id: str = Field(min_length=3, description="业务会话线程 ID（用于 PostgreSQL 断点恢复）")
    user_input: str = Field(default="", description="员工本轮自然语言输入")
    is_confirmed: bool = Field(default=False, description="是否在确认卡片上点击了【确认提交】")


@router.post("/process", response_model=McpInteractionPayload)
async def process_supply_turn(
    payload: SupplyTurnRequest,
    request: Request,
    current_user: UserContext = Depends(get_current_user),
):
    """驱动物资申领 LangGraph 状态机推进一轮，并自动持久化快照到 PostgreSQL。"""
    checkpointer = getattr(request.app.state, "checkpointer", None)
    if checkpointer is None:
        raise HTTPException(status_code=503, detail="PostgreSQL Checkpointer 未就绪")

    graph = build_supply_graph(checkpointer)
    config = {"configurable": {"thread_id": payload.thread_id}}
    inputs = {
        "thread_id": payload.thread_id,
        "user_id": current_user.user_id,
        "department_id": current_user.department_id,
        "user_input": payload.user_input,
        "is_confirmed": payload.is_confirmed,
    }
    final_state = await graph.ainvoke(inputs, config=config)

    return McpInteractionPayload(
        thread_id=payload.thread_id,
        status=InteractionStatus(final_state["status"]),
        ask_count=int(final_state.get("ask_count") or 0),
        missing_slots=list(final_state.get("missing_slots") or []),
        prompt_message=final_state["prompt_message"],
        card_template=final_state.get("card_template"),
        biz_result=final_state.get("biz_result"),
    )