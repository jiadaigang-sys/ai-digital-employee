"""本地命令行交互体验脚本：像在飞书里一样与数字员工对话，实时观察身份鉴权与意图路由。

用法：
    python -m scripts.chat_cli
    python -m scripts.chat_cli --open-id ou_huangmeili_010   # 以 HR 黄美丽身份对话
"""

import argparse
import asyncio
import sys

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

from app.core.auth import resolve_user_from_open_id
from app.core.database import close_mysql, init_mysql
from app.core.redis_client import close_redis, init_redis
from app.hermes.router import get_skill_router


async def run_repl(open_id: str) -> None:
    await init_mysql()
    await init_redis()
    try:
        user = await resolve_user_from_open_id(open_id)
        router = get_skill_router()
        print("\n============================================================")
        print(f"已登录身份：{user.name} | 角色：{user.role} | 部门ID：{user.department_id} ({user.feishu_open_id})")
        print("直接输入任何办公口语（输入 exit / quit 退出）：")
        print("============================================================\n")

        while True:
            try:
                text = input(f"[{user.name}] > ").strip()
            except (EOFError, KeyboardInterrupt):
                break
            if not text or text.lower() in {"exit", "quit", "q"}:
                break

            decision = await router.classify_and_route(text)
            print(f"  [AI路由] 类型={decision.route_type} | 意图={decision.intent} | 置信度={decision.confidence:.2f}")
            print(f"  [判别依据] {decision.reasoning}")
            if decision.route_type == "dispatch_mcp":
                print(f"  [分发工具] -> {decision.target_mcp_tool}\n")
            else:
                print(f"  [澄清选项] -> {' / '.join(decision.suggested_options)}\n")
    finally:
        await close_redis()
        await close_mysql()


def main() -> None:
    parser = argparse.ArgumentParser(description="AI 数字员工本地交互式对话体验")
    parser.add_argument("--open-id", default="ou_wangjunjie_003", help="模拟员工的飞书 open_id")
    args = parser.parse_args()
    asyncio.run(run_repl(args.open_id))


if __name__ == "__main__":
    main()
