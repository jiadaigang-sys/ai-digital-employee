"""第 2 站验收脚本：出勤查询 + 请假余额/冲突校验 + 本人补卡（含统一对话入口联调）。"""

import asyncio
import sys

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

from fastapi.testclient import TestClient
from sqlalchemy import text

from app.core.database import get_session_factory
from app.main import create_app


async def _cleanup(leave_ids: list[int], corr_ids: list[int]) -> None:
    factory = get_session_factory()
    async with factory() as session:
        for lid in leave_ids:
            await session.execute(text("DELETE FROM t_leave_request WHERE id = :id"), {"id": lid})
        for cid in corr_ids:
            await session.execute(text("DELETE FROM t_clock_correction WHERE id = :id"), {"id": cid})
        await session.commit()


def main() -> None:
    headers = {"X-User-Id": "ou_wangjunjie_003"}  # 王俊杰 (user_id=3, 年假剩余 5.0 天)
    created_leaves: list[int] = []
    created_corrs: list[int] = []

    with TestClient(create_app()) as client:
        print("=== [1/4] 统一对话入口查考勤与假期余额 ===")
        r1 = client.post(
            "/api/v1/chat/send",
            headers=headers,
            json={"message": "帮我查一下我的考勤记录和剩余年假"},
        )
        assert r1.status_code == 200, r1.text
        d1 = r1.json()["data"]
        print(f"回复: {d1['reply']}")
        assert d1["module"] == "attendance" and "5.0" in d1["reply"]

        print("\n=== [2/4] 请假年假余额不足拦截验收（余额 5 天，申请 10 天）===")
        r2 = client.post(
            "/api/v1/attendance/leave-requests",
            headers=headers,
            json={
                "leave_type": "annual",
                "start_time": "2026-09-10 09:00:00",
                "end_time": "2026-09-20 18:00:00",
                "duration": 10.0,
                "reason": "出国旅游",
            },
        )
        assert r2.status_code == 400, r2.text
        print(f"[OK] 余额不足拦截成功: HTTP {r2.status_code} {r2.json()['detail']}")

        print("\n=== [3/4] 正常请假落库 + 同日期重叠冲突拦截验收 ===")
        r3_ok = client.post(
            "/api/v1/chat/send",
            headers=headers,
            json={"message": "帮我请 2026-09-10 全天年假，家里有事"},
        )
        assert r3_ok.status_code == 200, r3_ok.text
        d3 = r3_ok.json()["data"]
        print(f"[OK] 正常请假成功: {d3['reply']}")
        assert d3["type"] == "success_card"
        created_leaves.append(d3["data"]["leave_request_id"])

        r3_dup = client.post(
            "/api/v1/attendance/leave-requests",
            headers=headers,
            json={
                "leave_type": "annual",
                "start_time": "2026-09-10 09:00:00",
                "end_time": "2026-09-10 18:00:00",
                "duration": 1.0,
                "reason": "重复请假测试",
            },
        )
        assert r3_dup.status_code == 400, r3_dup.text
        print(f"[OK] 日期重叠冲突拦截成功: HTTP {r3_dup.status_code} {r3_dup.json()['detail']}")

        print("\n=== [4/4] 统一对话入口自然语言补卡验收 ===")
        r4 = client.post(
            "/api/v1/chat/send",
            headers=headers,
            json={"message": "2026-08-25 忘记打下班卡了，实际 18:30 下班，帮我补一下卡"},
        )
        assert r4.status_code == 200, r4.text
        d4 = r4.json()["data"]
        print(f"[OK] 补卡落库成功: {d4['reply']}")
        assert d4["type"] == "success_card"
        created_corrs.append(d4["data"]["correction_id"])

        client.portal.call(_cleanup, created_leaves, created_corrs)

    print("\n==========================================")
    print("🎉 第 2 站（出勤查询 + 请假校验 + 补卡闭环）全部验收通过！")
    print("==========================================")


if __name__ == "__main__":
    main()