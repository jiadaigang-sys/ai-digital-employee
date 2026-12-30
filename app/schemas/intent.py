"""第 03 步 · 12 大业务意图枚举与结构化路由契约（对应文档 07a03）。"""

from enum import Enum
from typing import Literal, Optional

from pydantic import BaseModel, Field


class BusinessIntent(str, Enum):
    """平台支持的 12 大标准业务意图枚举。"""

    REQUISITION_APPLY = "requisition_apply"       # 物资申领
    REQUISITION_STATUS = "requisition_status"     # 申领进度查询
    EXPENSE_REIMBURSE = "expense_reimburse"       # 差旅报销
    ATTENDANCE_QUERY = "attendance_query"         # 考勤打卡/假期余额查询
    LEAVE_APPLY = "leave_apply"                   # 请假申请
    CLOCK_CORRECTION = "clock_correction"         # 补卡申请
    POLICY_QUERY = "policy_query"                 # 规章制度检索（RAG）
    LEAD_QUERY = "lead_query"                     # 销售商机线索查询
    PERFORMANCE_QUERY = "performance_query"       # 绩效档案查询
    HOLIDAY_QUERY = "holiday_query"               # 节假日安排查询
    HOLIDAY_NOTICE = "holiday_notice_create"      # 节假日通知发布（HR/管理员）
    UNKNOWN = "unknown"                           # 模糊指令/闲聊/无法确定


class IntentClassificationResult(BaseModel):
    """大模型强契约结构化输出载荷（配合 with_structured_output 使用）。"""

    intent: BusinessIntent = Field(description="匹配的 12 大业务意图枚举之一")
    confidence: float = Field(
        ge=0.0,
        le=1.0,
        description="意图识别置信度（0.0~1.0）；模糊或闲聊必须低于 0.70",
    )
    clarification_options: list[str] = Field(
        default_factory=list,
        description="当意图不明确或疑似多意图时，给出 2~4 个可供员工点击的中文澄清选项",
    )
    reasoning: str = Field(description="一句话说明意图判别的语义依据")


class RouteDecision(BaseModel):
    """HermesSkillRouter 输出的最终路由决策。"""

    route_type: Literal["dispatch_mcp", "clarification"] = Field(
        description="dispatch_mcp=精准分发下游MCP工具；clarification=触发澄清引导卡片"
    )
    intent: str = Field(description="识别出的业务意图枚举值")
    confidence: float = Field(ge=0.0, le=1.0, description="置信度得分")
    reasoning: str = Field(description="语义判别依据")
    target_mcp_tool: Optional[str] = Field(
        default=None, description="目标业务 MCP Tool 名称（澄清时为 None）"
    )
    suggested_options: list[str] = Field(
        default_factory=list, description="澄清场景下的推荐选项列表"
    )


class ChatRouteRequest(BaseModel):
    """单轮意图路由测试请求体。"""

    message: str = Field(min_length=1, max_length=4000, description="员工自然语言消息")
