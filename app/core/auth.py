"""MCP 身份解析中间件与飞书白名单防线（对应文档 07a02 & 08c）。

核心职责：
1. 白名单硬拦截：检查 FEISHU_ALLOWED_USERS，拒绝未授权外部用户消耗 Token；
2. 身份映射与缓存：从请求头 X-User-Id（飞书 open_id）解析本地 t_user，
   优先走 Redis 缓存（dep:auth:role:{open_id}，TTL 30 分钟），未命中查 MySQL；
3. 开发双端防撞：开发模式下，网页工作台使用的 5 个演示 open_id 直连原始 user_id，
   与飞书真机 `/切角色` 永远互不覆盖；
4. 惰性建档：首次交互的合法白名单用户，自动补全信息并落库 t_user（默认角色 employee）。
"""

import json
import logging
from collections.abc import Mapping

from fastapi import HTTPException, Request, status
from sqlalchemy import select

from app.config.settings import settings
from app.core.database import get_session_factory
from app.core.redis_client import get_redis, make_key
from app.models.organization import Department, User
from app.schemas.auth import UserContext
from app.services.feishu_api import get_feishu_user_info

logger = logging.getLogger(__name__)

ROLE_CACHE_TTL_SECONDS = 1800  # 30 分钟（对应文档 05e: dep:auth:role:{user_id}）

# 开发演示双端防撞映射：确保网页工作台 5 角色与飞书 /切角色 永远互不干扰
DEV_SEED_OPEN_ID_TO_UID: dict[str, int] = {
    "ou_zhangmingyuan_001": 1,
    "ou_lihaotian_002": 2,
    "ou_wangjunjie_003": 3,
    "ou_zhengxiaoli_009": 9,
    "ou_huangmeili_010": 10,
}


def is_user_whitelisted(open_id: str, allowed_override: set[str] | None = None) -> bool:
    """检查飞书 open_id 是否在灰度白名单中。"""
    allowed = allowed_override if allowed_override is not None else settings.feishu_allowed_user_set
    if not allowed:
        return True
    return open_id in allowed


def enforce_whitelist(open_id: str, allowed_override: set[str] | None = None) -> None:
    """执行白名单拦截并记录安全审计日志（对齐文档 07a02 验收口径）。"""
    if not is_user_whitelisted(open_id, allowed_override=allowed_override):
        logger.warning("[SecurityAudit] User %s rejected by whitelist filter", open_id)
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"User {open_id} is not in FEISHU_ALLOWED_USERS whitelist",
        )


async def invalidate_user_cache(open_id: str) -> None:
    """当通讯录角色/部门变更时，秒级主动淘汰 Redis 身份缓存（对应文档 08c）。"""
    redis = get_redis()
    if redis is None:
        return
    try:
        await redis.delete(make_key("auth", "role", open_id))
    except Exception as exc:
        logger.warning("清理用户身份缓存失败 (open_id=%s): %s", open_id, exc)


async def resolve_user_from_open_id(open_id: str) -> UserContext:
    """根据飞书 open_id 解析或惰性创建本地 t_user，返回不可篡改的 UserContext。"""
    open_id = open_id.strip()
    if not open_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing X-User-Id header",
        )

    is_dev = settings.APP_ENV.lower() == "development"
    dev_seed_uid = DEV_SEED_OPEN_ID_TO_UID.get(open_id) if is_dev else None

    cache_key = make_key("auth", "role", open_id)
    redis = get_redis()

    # 1. 优先读 Redis 身份缓存（若发现旧缓存是撞名自动建档的错号则自动穿透自愈）
    if redis is not None:
        try:
            cached_raw = await redis.get(cache_key)
            if cached_raw:
                ctx = UserContext.model_validate(json.loads(cached_raw))
                if dev_seed_uid is None or ctx.user_id == dev_seed_uid:
                    if ctx.status != "active":
                        raise HTTPException(
                            status_code=status.HTTP_403_FORBIDDEN,
                            detail="当前员工账号已停用，无权访问",
                        )
                    return ctx
        except HTTPException:
            raise
        except Exception as exc:
            logger.warning("读取 Redis 身份缓存失败，回源 MySQL: %s", exc)

    # 2. 查询 MySQL t_user
    session_factory = get_session_factory()
    async with session_factory() as session:
        if dev_seed_uid is not None:
            result = await session.execute(
                select(User).where(User.user_id == dev_seed_uid)
            )
        else:
            result = await session.execute(
                select(User).where(User.feishu_open_id == open_id)
            )
        user = result.scalar_one_or_none()

        # 3. 首次访问用户：调用飞书通讯录（或降级占位）自动惰性建档
        if user is None:
            dept_res = await session.execute(
                select(Department.department_id)
                .order_by(Department.department_id.asc())
                .limit(1)
            )
            default_dept_id = dept_res.scalar_one_or_none() or 1
            feishu_info = await get_feishu_user_info(
                open_id, default_department_id=default_dept_id
            )
            user = User(
                feishu_open_id=open_id,
                name=feishu_info["name"],
                department_id=feishu_info["department_id"],
                role="employee",
                phone=feishu_info.get("phone"),
                email=feishu_info.get("email"),
                status="active",
            )
            session.add(user)
            await session.commit()
            await session.refresh(user)
            logger.info(
                "首次访问用户已自动建档: user_id=%s, open_id=%s, name=%s",
                user.user_id,
                user.feishu_open_id,
                user.name,
            )

        if user.status != "active":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="当前员工账号已停用，无权访问",
            )

        ctx = UserContext(
            user_id=user.user_id,
            feishu_open_id=user.feishu_open_id,
            name=user.name,
            department_id=user.department_id,
            role=user.role,
            position_level=user.position_level,
            status=user.status,
        )

    # 4. 回填 Redis 缓存（失败不阻断主流程）
    if redis is not None:
        try:
            await redis.set(
                cache_key,
                ctx.model_dump_json(),
                ex=ROLE_CACHE_TTL_SECONDS,
            )
        except Exception as exc:
            logger.warning("回填 Redis 身份缓存失败: %s", exc)

    return ctx


async def resolve_user_from_headers(headers: Mapping[str, str]) -> UserContext:
    """从 HTTP / MCP 请求头提取 X-User-Id 并解析为本地 UserContext。"""
    open_id = ""
    for k, v in headers.items():
        if k.lower() == "x-user-id":
            open_id = v.strip()
            break

    if not open_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing X-User-Id header",
        )
    return await resolve_user_from_open_id(open_id)


async def get_current_user(request: Request) -> UserContext:
    """FastAPI 路由统一鉴权依赖：从请求头 X-User-Id 注入不可篡改的当前用户上下文。"""
    return await resolve_user_from_headers(request.headers)