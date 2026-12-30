"""第 02 步 · 身份认证与本地 Gateway 模拟接口（对应文档 07a02）。"""

from fastapi import APIRouter, Depends

from app.core.auth import enforce_whitelist, get_current_user, resolve_user_from_open_id
from app.hermes.router import get_skill_router
from app.schemas.auth import GatewaySimulateRequest, UserContext

router = APIRouter(prefix="/api/v1", tags=["身份鉴权与网关模拟"])


@router.get("/auth/me", response_model=UserContext)
async def get_my_profile(current_user: UserContext = Depends(get_current_user)):
    """验证 X-User-Id 身份头映射：返回当前认证员工的真实档案与角色。"""
    return current_user


@router.post("/mcp/tools/query_profile")
async def mcp_query_profile(current_user: UserContext = Depends(get_current_user)):
    """模拟 MCP 工具调用鉴权端点（对应文档 07a02 负向用例 A）。

    不带 X-User-Id 调用时将直接返回 HTTP 401 {"detail": "Missing X-User-Id header"}。
    """
    return {
        "code": 0,
        "message": "ok",
        "data": current_user.model_dump(),
    }


@router.post("/gateway/simulate")
async def simulate_feishu_gateway(payload: GatewaySimulateRequest):
    """本地开发期模拟飞书 Gateway 入口（白名单门禁 + 身份解析 + 意图路由）。"""
    enforce_whitelist(payload.user_open_id)
    user = await resolve_user_from_open_id(payload.user_open_id)
    decision = await get_skill_router().classify_and_route(payload.message)

    if decision.route_type == "dispatch_mcp":
        reply = (
            f"你好 {user.name}（角色：{user.role}），我是您的数字员工助手。"
            f"已识别意图【{decision.intent}】（置信度 {decision.confidence:.2f}），"
            f"即将调度业务工具 `{decision.target_mcp_tool}` 为您办理。"
        )
    else:
        opts = " / ".join(decision.suggested_options)
        reply = (
            f"你好 {user.name}，我是您的数字员工助手。"
            f"暂未完全明确您的具体需求，您是想办理以下哪项事务呢？[{opts}]"
        )

    return {
        "code": 0,
        "message": "ok",
        "data": {
            "user": user.model_dump(),
            "decision": decision.model_dump(),
            "reply": reply,
        },
    }
