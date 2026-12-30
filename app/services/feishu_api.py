"""飞书开放平台通讯录适配服务（对应文档 07a02）。

设计要点：
1. 当 .env 中配置了真实的 FEISHU_APP_ID / FEISHU_APP_SECRET 时，调用飞书开放平台获取员工姓名；
2. 封装 tenant_access_token Redis 缓存与降级兜底：网络波动或尚未配置飞书凭据时，
   平滑降级为基于 open_id 的临时占位信息，绝不阻断主链路。
"""

import logging
from typing import Any

import httpx

from app.config.settings import settings
from app.core.redis_client import get_redis, make_key

logger = logging.getLogger(__name__)

FEISHU_API_BASE = "https://open.feishu.cn/open-apis"


async def _get_tenant_access_token() -> str | None:
    """获取并缓存飞书 tenant_access_token（有效期约 2 小时，缓存 100 分钟）。"""
    if not settings.FEISHU_APP_ID or not settings.FEISHU_APP_SECRET:
        return None

    cache_key = make_key("auth", "feishu_tenant_token")
    redis = get_redis()
    if redis is not None:
        try:
            cached = await redis.get(cache_key)
            if cached:
                return cached
        except Exception:
            pass

    url = f"{FEISHU_API_BASE}/auth/v3/tenant_access_token/internal"
    payload = {
        "app_id": settings.FEISHU_APP_ID,
        "app_secret": settings.FEISHU_APP_SECRET,
    }
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.post(url, json=payload)
            data = resp.json()
            if data.get("code") == 0 and data.get("tenant_access_token"):
                token = data["tenant_access_token"]
                if redis is not None:
                    try:
                        await redis.set(cache_key, token, ex=6000)
                    except Exception:
                        pass
                return token
            logger.warning("获取飞书 tenant_access_token 失败: %s", data.get("msg"))
    except Exception as exc:
        logger.warning("请求飞书鉴权接口异常: %s", exc)
    return None


async def get_feishu_user_info(open_id: str, default_department_id: int = 1) -> dict[str, Any]:
    """根据飞书 open_id 查询员工基础资料；未配置飞书或限流时安全降级。"""
    fallback = {
        "name": f"飞书用户_{open_id[-6:]}",
        "department_id": default_department_id,
        "email": None,
        "phone": None,
    }

    token = await _get_tenant_access_token()
    if not token:
        logger.info("未配置飞书应用凭据，使用本地降级档案: open_id=%s", open_id)
        return fallback

    url = f"{FEISHU_API_BASE}/contact/v3/users/{open_id}"
    headers = {"Authorization": f"Bearer {token}"}
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(url, headers=headers, params={"user_id_type": "open_id"})
            data = resp.json()
            if data.get("code") == 0:
                user_data = data.get("data", {}).get("user", {})
                return {
                    "name": user_data.get("name") or fallback["name"],
                    "department_id": default_department_id,
                    "email": user_data.get("email"),
                    "phone": user_data.get("mobile"),
                }
            logger.warning("拉取飞书用户详情失败 (open_id=%s): %s", open_id, data.get("msg"))
    except Exception as exc:
        logger.warning("拉取飞书用户详情异常 (open_id=%s): %s", open_id, exc)

    return fallback
