"""开发/演示专用：1 秒把你的真实飞书账号切换绑定为任意角色（无需重启飞书机器人！）。

用法：
    .\.venv\Scripts\python.exe -m scripts.switch_feishu_role --as employee   # 王俊杰（普通员工）
    .\.venv\Scripts\python.exe -m scripts.switch_feishu_role --as manager    # 李昊天（研发主管）
    .\.venv\Scripts\python.exe -m scripts.switch_feishu_role --as hr         # 黄美丽（HR 专员）
    .\.venv\Scripts\python.exe -m scripts.switch_feishu_role --as sales      # 郑晓丽（华东销售）
    .\.venv\Scripts\python.exe -m scripts.switch_feishu_role --as admin      # 张明远（管理员）
"""

import argparse
import asyncio
import sys

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

from sqlalchemy import text

from app.core.database import close_mysql, get_session_factory, init_mysql
from app.core.redis_client import close_redis, get_redis, init_redis, make_key

ROLE_TARGETS = {
    "employee": (3, "ou_wangjunjie_003", "王俊杰（普通员工 · 后端开发组）"),
    "manager": (2, "ou_lihaotian_002", "李昊天（部门主管 · 技术研发部）"),
    "hr": (10, "ou_huangmeili_010", "黄美丽（HR 负责人 · 人力资源部）"),
    "sales": (9, "ou_zhengxiaoli_009", "郑晓丽（销售 · 华东销售大区）"),
    "admin": (1, "ou_zhangmingyuan_001", "张明远（系统管理员）"),
}
ORIG_OPEN_IDS = {uid: orig for uid, orig, _ in ROLE_TARGETS.values()}


async def switch_role(role_key: str, explicit_open_id: str | None) -> None:
    await init_mysql()
    await init_redis()
    try:
        redis = get_redis()
        dev_key = make_key("dev", "my_real_feishu_open_id")
        my_open_id = explicit_open_id

        # 1. 自动发现你真实的飞书 open_id（首次从 t_user 新建记录中自动读取并记住）
        if not my_open_id and redis is not None:
            my_open_id = await redis.get(dev_key)

        factory = get_session_factory()
        async with factory() as session:
            if not my_open_id:
                row = (
                    await session.execute(
                        text(
                            "SELECT feishu_open_id FROM t_user "
                            "WHERE user_id > 15 AND feishu_open_id NOT LIKE 'ou_archived_%' "
                            "ORDER BY user_id DESC LIMIT 1"
                        )
                    )
                ).first()
                if not row:
                    raise SystemExit(
                        "未自动检测到你的飞书 open_id！请先在飞书给机器人发一句话，"
                        "或用 --open-id ou_你的真实open_id 手动指定一次。"
                    )
                my_open_id = row[0]

            if redis is not None:
                await redis.set(dev_key, my_open_id)

            target_uid, _, target_desc = ROLE_TARGETS[role_key]

            # 2. 先解除当前占用 my_open_id 的旧行绑定（避免唯一索引冲突，也不破坏外键）
            holder = (
                await session.execute(
                    text("SELECT user_id FROM t_user WHERE feishu_open_id = :oid"),
                    {"oid": my_open_id},
                )
            ).first()
            if holder is not None:
                holder_uid = int(holder[0])
                if holder_uid == target_uid:
                    print(f"你的飞书号 ({my_open_id}) 当前已经是：{target_desc}")
                else:
                    restored_oid = ORIG_OPEN_IDS.get(holder_uid, f"ou_archived_{holder_uid}")
                    await session.execute(
                        text("UPDATE t_user SET feishu_open_id = :roid WHERE user_id = :uid"),
                        {"roid": restored_oid, "uid": holder_uid},
                    )
                    await session.execute(
                        text("UPDATE t_user SET feishu_open_id = :oid WHERE user_id = :uid"),
                        {"oid": my_open_id, "uid": target_uid},
                    )
            else:
                await session.execute(
                    text("UPDATE t_user SET feishu_open_id = :oid WHERE user_id = :uid"),
                    {"oid": my_open_id, "uid": target_uid},
                )

            await session.commit()

        # 3. 秒级清除 Redis 角色缓存，下一条飞书消息立刻按新身份生效！
        if redis is not None:
            await redis.delete(make_key("auth", "role", my_open_id))

        print("==================================================")
        print(f"[OK] 切换成功！你的真实飞书号 ({my_open_id})")
        print(f"     当前已绑定身份 -> {target_desc}")
        print("     无需重启机器人，现在去飞书发消息立刻生效！")
        print("==================================================")
    finally:
        await close_redis()
        await close_mysql()


def main() -> None:
    parser = argparse.ArgumentParser(description="一键切换真飞书账号绑定的模拟角色")
    parser.add_argument(
        "--as",
        dest="role_key",
        required=True,
        choices=list(ROLE_TARGETS.keys()),
        help="目标角色: employee / manager / hr / sales / admin",
    )
    parser.add_argument("--open-id", default=None, help="可选：首次手动指定你的真实飞书 open_id")
    args = parser.parse_args()
    asyncio.run(switch_role(args.role_key, args.open_id))


if __name__ == "__main__":
    main()