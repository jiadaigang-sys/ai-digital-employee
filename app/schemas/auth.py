"""身份认证与安全上下文契约模型（对应文档 07a02 & 08c）。"""

from typing import Optional
from pydantic import BaseModel, Field


class UserContext(BaseModel):
    """MCP 工具与 API 层共享的不可篡改用户安全上下文。

    安全底线（文档 08c）：
    下游所有行级权限过滤（如 WHERE user_id = :current_user）必须严格取自本对象，
    严禁信任大模型从口语中提取的姓名或工号。
    """

    user_id: int = Field(description="本地业务库 t_user.user_id 主键")
    feishu_open_id: str = Field(description="飞书开放平台 open_id")
    name: str = Field(description="员工真实姓名")
    department_id: int = Field(description="所属部门 ID")
    role: str = Field(description="系统角色: employee/manager/hr/sales/admin")
    position_level: Optional[str] = Field(default=None, description="职级，如 P6/M1")
    status: str = Field(default="active", description="在职状态: active/inactive")


class GatewaySimulateRequest(BaseModel):
    """本地开发期模拟飞书 Gateway 消息的请求体。"""

    user_open_id: str = Field(description="发送消息的飞书 open_id")
    message: str = Field(min_length=1, max_length=4000, description="员工自然语言消息")
