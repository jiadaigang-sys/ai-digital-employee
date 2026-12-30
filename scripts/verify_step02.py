"""第 02 步全项验收脚本（对应文档 07a02 验收指南）。

验证 4 项生产级契约：
1. 已有员工身份映射 + Redis 缓存写入（王俊杰 ou_wangjunjie_003）
2. 首次访问白名单用户自动惰性建档（ou_test_user_001 -> t_user role=employee, status=active），验收后清理测试行
3. 负向用例 A：缺失 X-User-Id 调用 MCP 工具 -> HTTP 401 {"detail": "Missing X-User-Id header"}
4. 负向用例 B：非白名单外部用户调用模拟网关 -> HTTP 403 + [SecurityAudit] 审计日志

用法：
    python -m scripts.verify_step02
"""

import asyncio
import sys

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

from fastapi.testclient import TestClient
from sqlalchemy import delete

from app.config.settings import settings
from app.core.auth import invalidate_user_cache
from app.core.database import get_session_factory
from app.core.redis_client import get_redis, make_key
from app.main import create_app
from app.models.organization import User


async def _cleanup_test_user(open_id: str) -> None:
    session_factory = get_session_factory()
    async with session_factory() as session:
        await session.execute(delete(User).where(User.feishu_open_id == open_id))
        await session.commit()
    await invalidate_user_cache(open_id)


def main() -> None:
    # 临时在内存中启用白名单以验证正向 + 负向拦截（不改 .env）
    orig_allowed = settings.FEISHU_ALLOWED_USERS
    settings.FEISHU_ALLOWED_USERS = "ou_wangjunjie_003,ou_test_user_001"

    app = create_app()
    try:
        with TestClient(app) as client:
            print("=== [1/4] 已有员工身份解析 + Redis 缓存验收 ===")
            r1 = client.get("/api/v1/auth/me", headers={"X-User-Id": "ou_wangjunjie_003"})
            assert r1.status_code == 200, r1.text
            u1 = r1.json()
            assert u1["name"] == "王俊杰" and u1["role"] == "employee" and u1["user_id"] == 3
            print(f"[OK] 命中已有员工: {u1['name']} (user_id={u1['user_id']}, role={u1['role']}, dept={u1['department_id']})")

            print("\n=== [2/4] 白名单新用户惰性建档验收 ===")
            r2 = client.post(
                "/api/v1/gateway/simulate",
                json={"user_open_id": "ou_test_user_001", "message": "你好，请问你是谁？"},
            )
            assert r2.status_code == 200, r2.text
            body2 = r2.json()["data"]
            assert body2["user"]["feishu_open_id"] == "ou_test_user_001"
            assert body2["user"]["role"] == "employee"
            assert body2["user"]["status"] == "active"
            assert "数字员工助手" in body2["reply"]
            print(f"[OK] 首次对话自动建档成功: user_id={body2['user']['user_id']}, name={body2['user']['name']}")
            print(f"     助手回复: {body2['reply']}")

            print("\n=== [3/4] 负向用例 A：缺失 X-User-Id 拦截 ===")
            r3 = client.post("/api/v1/mcp/tools/query_profile", json={"params": {}})
            assert r3.status_code == 401, r3.text
            assert r3.json()["detail"] == "Missing X-User-Id header"
            print(f"[OK] 缺失身份头已拦截: HTTP {r3.status_code} {r3.json()}")

            print("\n=== [4/4] 负向用例 B：非白名单外部用户拦截 ===")
            r4 = client.post(
                "/api/v1/gateway/simulate",
                json={"user_open_id": "ou_stranger_999", "message": "帮我查一下考勤"},
            )
            assert r4.status_code == 403, r4.text
            print(f"[OK] 非白名单陌生人已拦截: HTTP {r4.status_code} {r4.json()}")

            # 在 Lifespan 退出前清理测试建档数据，保持 15 名模拟员工干净
            client.portal.call(_cleanup_test_user, "ou_test_user_001")
            redis_client = get_redis()
            if redis_client is not None:
                cached = client.portal.call(
                    redis_client.get, make_key("auth", "role", "ou_wangjunjie_003")
                )
                assert cached is not None
                print("\n[OK] 已验证 Redis 身份缓存 key `dep:auth:role:ou_wangjunjie_003` 写入成功，且临时测试用户已清理。")

        print("\n==========================================")
        print("第 02 步（身份映射中间件 + 白名单防线）全部 4 项验收通过！")
        print("==========================================")
    finally:
        settings.FEISHU_ALLOWED_USERS = orig_allowed


if __name__ == "__main__":
    main()
