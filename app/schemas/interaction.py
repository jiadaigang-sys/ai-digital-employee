"""第 04 步 · MCP 业务状态机与 Hermes 对话桥梁的交互契约（对应文档 07a04）。"""

from enum import Enum
from typing import Any, Optional

from pydantic import BaseModel, Field


class InteractionStatus(str, Enum):
    """MCP 业务状态机向 Hermes 返回的 4 种标准交互状态。"""

    NEED_MORE_INFO = "need_more_info"    # 缺少必填槽位，需要继续追问
    WAITING_CONFIRM = "waiting_confirm"  # 触发写操作前的人工确认栅栏（弹确认卡片）
    COMPLETED = "completed"              # 业务流程终态完成
    FAILED = "failed"                    # 校验失败或不可恢复异常


class McpInteractionPayload(BaseModel):
    """各业务 MCP 服务统一向 Hermes 回传的交互载荷。"""

    thread_id: str = Field(description="全局统一业务会话线程 ID")
    status: InteractionStatus = Field(description="当前状态机流转阶段")
    ask_count: int = Field(default=0, ge=0, description="当前业务累计追问轮次")
    missing_slots: list[str] = Field(
        default_factory=list, description="当前仍缺失的槽位名称列表"
    )
    prompt_message: str = Field(description="呈现给用户的自然语言提示或卡片标题")
    card_template: Optional[dict[str, Any]] = Field(
        default=None, description="飞书富文本或交互确认卡片结构体"
    )
    biz_result: Optional[dict[str, Any]] = Field(
        default=None, description="终态完成时的业务单据结果"
    )