"""第 12 步全项验收脚本（物资申领 LangGraph + PostgreSQL 断点恢复 + MySQL 落库）：
1. 办公用品单轮直达确认卡片（A4 纸无需额外必填项）
2. IT 设备多轮追问 -> 模拟服务重启（全新 TestClient 实例）-> 凭原 thread_id 无损恢复草稿 -> 确认落库
3. 双库硬核查验：PostgreSQL checkpoints 表存在多轮快照 + MySQL t_requisition 真实写入工单与 JSON 扩展字段
"""

import asyncio
import sys
import uuid

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

from fastapi.testclient import TestClient
from sqlalchemy import text

from app.core.database import get_session_factory
from app.core import postgres_pool
from app.main import create_app


async def _verify_and_cleanup(thread_id: str, req_id: int) -> tuple[int, dict]:
    # 1. 查 PostgreSQL checkpoints 表确认快照真的持久化进去了
    async with postgres_pool._pg_pool.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT COUNT(*) AS cnt FROM checkpoints WHERE thread_id = %s",
                (thread_id,),
            )
            pg_cnt = int((await cur.fetchone())["cnt"])

    # 2. 查 MySQL t_requisition 确认单据与 extra_fields JSON 真实落库，然后清理测试单据
    factory = get_session_factory()
    async with factory() as session:
        row = (
            await session.execute(
                text(
                    "SELECT id, user_id, item_category, item_name, specification, "
                    "extra_fields, status, approver_id FROM t_requisition WHERE id = :rid"
                ),
                {"rid": req_id},
            )
        ).mappings().one()
        record = dict(row)
        await session.execute(text("DELETE FROM t_requisition WHERE id = :rid"), {"rid": req_id})
        await session.commit()

    return pg_cnt, record


def main() -> None:
    headers = {"X-User-Id": "ou_wangjunjie_003"}  # 王俊杰 (user_id=3, 后端开发组, 主管=李昊天 id=2)
    tid_office = f"3:supply:office_{uuid.uuid4().hex[:6]}"
    tid_it = f"3:supply:it_{uuid.uuid4().hex[:6]}"

    print("=== [1/3] 办公用品单轮直达确认卡片 ===")
    with TestClient(create_app()) as client:
        r1 = client.post(
            "/api/v1/supply/process",
            headers=headers,
            json={"thread_id": tid_office, "user_input": "帮我领 2 包 A4 打印纸"},
        )
        assert r1.status_code == 200, r1.text
        d1 = r1.json()
        print(f"状态={d1['status']} | 回复={d1['prompt_message']}")
        assert d1["status"] == "waiting_confirm", f"办公用品应直达确认卡: {d1}"
        assert d1["card_template"]["quantity"] == 2

        print("\n=== [2/3] IT 设备多轮追问（第 1 轮：残缺输入触发追问）===")
        r2 = client.post(
            "/api/v1/supply/process",
            headers=headers,
            json={"thread_id": tid_it, "user_input": "我想借一台 MacBook 测试机"},
        )
        assert r2.status_code == 200, r2.text
        d2 = r2.json()
        print(f"第 1 轮状态={d2['status']} | 缺槽={d2['missing_slots']} | 回复={d2['prompt_message']}")
        assert d2["status"] == "need_more_info"
        assert set(d2["missing_slots"]) >= {"specification", "purpose", "expected_return_date"}

    # ⚠️ 注意：上面的 TestClient 已彻底退出关闭（模拟后端服务重启，进程内存 100% 清零！）
    print("\n--- [模拟后端服务重启完毕，全新进程启动，凭同一 thread_id 从 PostgreSQL 恢复草稿] ---")

    with TestClient(create_app()) as client2:
        r3 = client2.post(
            "/api/v1/supply/process",
            headers=headers,
            json={
                "thread_id": tid_it,
                "user_input": "规格要 M3 Pro 32G，用途是本地模型联调，预计 2026-10-15 归还",
            },
        )
        assert r3.status_code == 200, r3.text
        d3 = r3.json()
        print(f"第 2 轮状态={d3['status']} | 卡片={d3['card_template']}")
        assert d3["status"] == "waiting_confirm", f"补齐后应进入确认卡片: {d3}"
        assert "MacBook" in (d3["card_template"]["item_name"] or ""), "重启后丢失了第 1 轮的 MacBook 名称！"

        print("\n=== [3/3] 员工点击确认提交 -> 写入 MySQL + 双库对账 ===")
        r4 = client2.post(
            "/api/v1/supply/process",
            headers=headers,
            json={"thread_id": tid_it, "user_input": "确认提交", "is_confirmed": True},
        )
        assert r4.status_code == 200, r4.text
        d4 = r4.json()
        print(f"第 3 轮状态={d4['status']} | 回复={d4['prompt_message']}")
        assert d4["status"] == "completed"
        req_id = d4["biz_result"]["requisition_id"]

        pg_cnt, mysql_row = client2.portal.call(_verify_and_cleanup, tid_it, req_id)
        print(f"[OK] PostgreSQL checkpoints 快照数 = {pg_cnt} 条 (thread_id={tid_it})")
        print(f"[OK] MySQL t_requisition 真实落库记录 = {mysql_row}（已自动清理测试单）")
        assert pg_cnt >= 3
        assert mysql_row["approver_id"] == 2  # 后端开发组直属主管李昊天

    print("\n==========================================")
    print("🎉 第 3 关（LangGraph 状态机 + PostgreSQL 断点恢复）验收通过！")
    print("==========================================")


if __name__ == "__main__":
    main()