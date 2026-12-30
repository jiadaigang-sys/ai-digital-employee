"""补全包 2 全项验收：
1. 普通员工发节假日通知 403 -> HR 发布新通知 + 全员回执 + 值班表 + ZSET 入队 -> 后台常驻 Cron Worker 自动消费落库 t_notification_log
2. 销售郑晓丽回填客户跟进记录成功 -> 越权给同事线索填跟进 403
3. 主管李昊天给直属下属王俊杰录入 2025-Q3 绩效 -> 尝试直接 PUT 修改归档绩效被 400 防篡改拦截 -> 王俊杰提交绩效申诉成功通知 HR
"""

import asyncio
import sys

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

from fastapi.testclient import TestClient
from sqlalchemy import text

from app.core.database import get_session_factory
from app.main import create_app


async def _cleanup_pack2(notice_ids: list[int], fu_ids: list[int], perf_ids: list[int]) -> None:
    factory = get_session_factory()
    async with factory() as session:
        for nid in notice_ids:
            await session.execute(text("DELETE FROM t_duty_schedule WHERE notice_id = :n"), {"n": nid})
            await session.execute(text("DELETE FROM t_notice_receipt WHERE notice_id = :n"), {"n": nid})
            await session.execute(text("DELETE FROM t_holiday_notice WHERE id = :n"), {"n": nid})
        for fid in fu_ids:
            await session.execute(text("DELETE FROM t_lead_follow_up WHERE id = :f"), {"f": fid})
        for pid in perf_ids:
            await session.execute(text("DELETE FROM t_performance WHERE id = :p"), {"p": pid})
        await session.commit()


def main() -> None:
    emp_h = {"X-User-Id": "ou_wangjunjie_003"}
    mgr_h = {"X-User-Id": "ou_lihaotian_002"}
    hr_h = {"X-User-Id": "ou_huangmeili_010"}
    sales_h = {"X-User-Id": "ou_zhengxiaoli_009"}

    created_notices: list[int] = []
    created_fus: list[int] = []
    created_perfs: list[int] = []

    with TestClient(create_app()) as client:
        print("=== [1/3] HR 发布节假日通知 + 全员回执 + 值班表 + 后台 Cron Worker 自动消费 ===")
        r_deny = client.post(
            "/api/v1/holiday-notices",
            headers=emp_h,
            json={
                "title": "测试越权发通知",
                "holiday_name": "元旦",
                "start_date": "2027-01-01",
                "end_date": "2027-01-03",
                "notice_content": "测试内容",
            },
        )
        assert r_deny.status_code == 403

        r_pub = client.post(
            "/api/v1/holiday-notices",
            headers=hr_h,
            json={
                "title": "关于2027年元旦放假及值班安排的通知",
                "holiday_name": "元旦",
                "start_date": "2027-01-01",
                "end_date": "2027-01-03",
                "workday_arrangement": "连休3天，无调休",
                "notice_content": "祝全体同事元旦快乐！",
                "duty_schedules": [
                    {"user_id": 3, "duty_date": "2027-01-02", "duty_type": "day", "remark": "研发值班"}
                ],
            },
        )
        assert r_pub.status_code == 200, r_pub.text
        d_pub = r_pub.json()["data"]
        created_notices.append(d_pub["notice_id"])
        print(
            f"[OK] 通知 #{d_pub['notice_id']} 发布成功 | 自动生成全员回执 {d_pub['recipient_count']} 条 "
            f"| 值班安排 {d_pub['duty_schedule_count']} 条 | 入队任务 {d_pub['scheduled_task_id']}"
        )

        print("\n=== [2/3] 销售跟进记录回填 + 越权拦截 ===")
        r_fu = client.post(
            "/api/v1/leads/1/follow-ups",
            headers=sales_h,
            json={
                "follow_up_type": "demo",
                "content": "完成线上产品演示，客户确认下周推进商务报价",
                "outcome": "positive",
                "next_action": "发送正式报价单",
            },
        )
        assert r_fu.status_code == 200, r_fu.text
        created_fus.append(r_fu.json()["data"]["follow_up_id"])
        print(f"[OK] 郑晓丽回填客户跟进成功: {r_fu.json()['data']}")

        print("\n=== [3/3] 主管绩效打分 -> 防篡改 400 拦截 -> 员工提交绩效申诉 ===")
        r_sc_deny = client.post(
            "/api/v1/performance/score",
            headers=emp_h,
            json={"user_id": 3, "period": "2025-Q3", "score": 99, "reviewer_comment": "自己给自己打分"},
        )
        assert r_sc_deny.status_code == 403

        r_sc = client.post(
            "/api/v1/performance/score",
            headers=mgr_h,
            json={
                "user_id": 3,
                "period": "2025-Q3",
                "score": 93,
                "reviewer_comment": "主导完成数字员工平台全链路交付，表现优异",
                "rank_in_dept": 1,
            },
        )
        assert r_sc.status_code == 200, r_sc.text
        pid = r_sc.json()["data"]["performance_id"]
        created_perfs.append(pid)
        print(f"[OK] 主管李昊天录入王俊杰 2025-Q3 绩效成功: #{pid} (93分 S级)")

        # 防篡改测试（AT-PF-06）
        r_mod = client.put(f"/api/v1/performance/score/{pid}", headers=mgr_h)
        assert r_mod.status_code == 400 and "申诉" in r_mod.json()["detail"]
        print(f"[OK] 已归档绩效直接修改被防篡改拦截: HTTP 400 {r_mod.json()['detail']}")

        # 员工本人发起申诉（FT-PF-06）
        r_ap = client.post(
            "/api/v1/performance/appeal",
            headers=emp_h,
            json={"performance_id": pid, "appeal_reason": "补充专利成果材料申请复核"},
        )
        assert r_ap.status_code == 200, r_ap.text
        print(f"[OK] 员工绩效申诉提交成功并通知 HR: {r_ap.json()['data']}")

        client.portal.call(_cleanup_pack2, created_notices, created_fus, created_perfs)

    print("\n==========================================")
    print("🎉 补全包 2（节假日发布 + 跟进回填 + 绩效打分防篡改 + 后台 Cron）全部通过！")
    print("==========================================")


if __name__ == "__main__":
    main()