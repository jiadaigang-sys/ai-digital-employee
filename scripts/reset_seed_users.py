"""一键还原 5 个核心演示账号的原始 feishu_open_id，并清理 Redis 身份缓存。

使用场景：
- 在飞书中使用 `/切角色` 调试后，如需恢复默认测试脚本账号（ou_lihaotian_002 等），运行本脚本即可。
"""

import asyncio
import sys

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.core.database import close_mysql, get_session_factory, init_mysql
from app.core.redis_client import close_redis, get_redis, init_redis, make_key

SEED_BINDINGS: list[tuple[int, str, str]] = [
    (1, "ou_zhangmingyuan_001", "张明远 (admin)"),
    (2, "ou_lihaotian_002", "李昊天 (manager)"),
    (3, "ou_wangjunjie_003", "王俊杰 (employee)"),
    (9, "ou_zhengxiaoli_009", "郑晓丽 (sales)"),
    (10, "ou_huangmeili_010", "黄美丽 (hr)"),
]


async def main() -> None:
    await init_mysql()
    await init_redis()
    try:
        factory = get_session_factory()
        async with factory() as session:
            # 1. 逐个清理占用演示 open_id 的临时账号（避免 IN 元组语法问题和外键冲突）
            for uid, oid, _ in SEED_BINDINGS:
                rows = (
                    await session.execute(
                        text(
                            "SELECT user_id FROM t_user "
                            "WHERE feishu_open_id = :oid AND user_id != :uid"
                        ),
                        {"oid": oid, "uid": uid},
                    )
                ).fetchall()
                for (conflict_uid,) in rows:
                    conflict_uid = int(conflict_uid)
                    if conflict_uid > 15:
                        try:
                            async with session.begin_nested():
                                await session.execute(
                                    text("DELETE FROM t_user WHERE user_id = :cid"),
                                    {"cid": conflict_uid},
                                )
                            print(f"[清理] 已删除撞名的临时建档账号: user_id={conflict_uid} ({oid})")
                        except IntegrityError:
                            await session.execute(
                                text(
                                    "UPDATE t_user SET feishu_open_id = :new_oid "
                                    "WHERE user_id = :cid"
                                ),
                                {"new_oid": f"ou_archived_{conflict_uid}", "cid": conflict_uid},
                            )
                            print(f"[归档] 临时账号 user_id={conflict_uid} 有业务关联，已改名避让")
                    else:
                        await session.execute(
                            text(
                                "UPDATE t_user SET feishu_open_id = :new_oid "
                                "WHERE user_id = :cid"
                            ),
                            {"new_oid": f"ou_temp_{conflict_uid}", "cid": conflict_uid},
                        )

            # 2. 还原 5 个核心演示员工的原始 feishu_open_id
            for uid, oid, label in SEED_BINDINGS:
                await session.execute(
                    text("UPDATE t_user SET feishu_open_id = :oid WHERE user_id = :uid"),
                    {"oid": oid, "uid": uid},
                )
                print(f"[还原] user_id={uid:<2} -> {oid:<22} ({label})")
            await session.commit()

        # 3. 清空 Redis 里所有角色身份缓存（dep:auth:role:*）
        redis = get_redis()
        if redis is not None:
            pattern = make_key("auth", "role", "*")
            keys = [k async for k in redis.scan_iter(match=pattern)]
            if keys:
                await redis.delete(*keys)
            print(f"[缓存] 已清理 Redis 身份缓存 key: {len(keys)} 个")

        print("\n✅ 演示账号与缓存已全部还原！")
    finally:
        await close_redis()
        await close_mysql()


if __name__ == "__main__":
    asyncio.run(main())