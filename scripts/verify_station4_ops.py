"""第 4 站验收脚本：销售线索隔离与脱敏 + 超期扫描 + 节假日回执 + Redis ZSET 延迟任务调度器。"""

import asyncio
import sys

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

from fastapi.testclient import TestClient
from sqlalchemy import text

from app.core.database import get_session_factory
from app.main import create_app
from app.services.ops.business_ops_service import RedisCronScheduler


async def _test_zset_cron() -> str:
    scheduler = RedisCronScheduler()
    job = await scheduler.schedule_task(
        task_type="LEAD_OVERDUE_ALERT",
        payload={"user_id": 9, "message": "您有超 7 天未跟进客户，请及时回访"},
        delay_seconds=0.5,
    )
    await asyncio.sleep(0.8)

    # 第 1 次拉取：精准消费 1 条
    done1 = await scheduler.poll_and_execute_due_tasks()
    matched = [t for t in done1 if t["task_id"] == job["task_id"]]
    assert len(matched) == 1 and matched[0]["status"] == "COMPLETED"

    # 第 2 次拉取：幂等防重，绝不重复消费！
    done2 = await scheduler.poll_and_execute_due_tasks()
    assert not any(t["task_id"] == job["task_id"] for t in done2)

    # 校验 MySQL t_cron_task 双轨持久化状态同步更新为 COMPLETED，随后清理测试行
    factory = get_session_factory()
    async with factory() as session:
        st = (
            await session.execute(
                text("SELECT status FROM t_cron_task WHERE task_id = :tid"),
                {"tid": job["task_id"]},
            )
        ).scalar_one()
        assert st == "COMPLETED"
        await session.execute(
            text("DELETE FROM t_cron_task WHERE task_id = :tid"), {"tid": job["task_id"]}
        )
        await session.commit()
    return job["task_id"]


def main() -> None:
    sales_headers = {"X-User-Id": "ou_zhengxiaoli_009"}  # 销售 郑晓丽 (user_id=9)
    mgr_headers = {"X-User-Id": "ou_wuguoqiang_008"}     # 市场营销主管 吴国强 (user_id=8)
    hr_headers = {"X-User-Id": "ou_huangmeili_010"}      # HR 黄美丽 (user_id=10)
    emp_headers = {"X-User-Id": "ou_wangjunjie_003"}     # 员工 王俊杰 (user_id=3)

    with TestClient(create_app()) as client:
        print("=== [1/4] 销售线索权限隔离 + 非本人手机号脱敏 ===")
        r1 = client.get("/api/v1/leads", headers=sales_headers)
        assert r1.status_code == 200 and len(r1.json()["data"]) >= 1
        print(f"[OK] 郑晓丽名下线索数={len(r1.json()['data'])}，首条={r1.json()['data'][0]['company_name']}")

        # 销售越权查同事何建国(15) -> 403
        r1_deny = client.get("/api/v1/leads?assigned_to=15", headers=sales_headers)
        assert r1_deny.status_code == 403
        print(f"[OK] 销售越权查同事线索已拦截: HTTP {r1_deny.status_code}")

        # 主管看他人线索 -> 手机号自动脱敏为 139****9001
        r1_mgr = client.get("/api/v1/leads", headers=mgr_headers)
        assert r1_mgr.status_code == 200 and "****" in r1_mgr.json()["data"][0]["contact_phone"]
        print(f"[OK] 主管视角客户手机号已自动脱敏: {r1_mgr.json()['data'][0]['contact_phone']}")

        print("\n=== [2/4] 超期 7 天商机扫描（统一对话入口）===")
        r2 = client.post(
            "/api/v1/chat/send",
            headers=sales_headers,
            json={"message": "帮我查一下有哪些超期未跟进的客户线索"},
        )
        assert r2.status_code == 200
        print(f"回复: {r2.json()['data']['reply']}")
        assert r2.json()["data"]["module"] == "sales_crm"

        print("\n=== [3/4] 节假日查询 + 员工确认回执 + HR 精准统计 ===")
        r3_q = client.post(
            "/api/v1/chat/send",
            headers=emp_headers,
            json={"message": "今年中秋和国庆怎么放假调休？"},
        )
        assert r3_q.status_code == 200 and "国庆" in r3_q.json()["data"]["reply"]
        print(f"回复: {r3_q.json()['data']['reply'][:120]}...")

        r3_c = client.post("/api/v1/holiday-notices/1/confirm", headers=emp_headers)
        assert r3_c.status_code == 200 and r3_c.json()["data"]["confirmed"] is True

        r3_s = client.get("/api/v1/holiday-notices/1/stats", headers=hr_headers)
        assert r3_s.status_code == 200
        st = r3_s.json()["data"]
        print(
            f"[OK] HR 回执统计: 共 {st['total_recipients']} 人 | 已确认 {st['confirmed_count']} 人 "
            f"({st['confirm_rate_pct']}%) | 未确认名单={st['unconfirmed_users']}"
        )

        print("\n=== [4/4] Redis ZSET 延迟队列 + 分布式防重锁 + MySQL 双轨调度 ===")
        tid = client.portal.call(_test_zset_cron)
        print(f"[OK] 定时任务 {tid} 到期触发成功，二次轮询幂等拦截，MySQL t_cron_task 已同步 COMPLETED！")

    print("\n==========================================")
    print("🎉 第 4 站（销售线索 + 节假日回执 + ZSET 定时调度）全部验收通过！")
    print("==========================================")


if __name__ == "__main__":
    main()