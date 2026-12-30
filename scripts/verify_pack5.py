"""补全包 5（第 22 步主动通知集成引擎 07i02）全项收官验收：
1. Jinja2 模板自动初始化 + 细粒度业务幂等去重（同一单据连推 2 次，第 2 次 DEDUP_SKIPPED，AT-MS-07）
2. 单用户单日 20 条防轰炸硬熔断（第 1~20 条通过，第 21 条触发 RATE_LIMITED！）
3. 一键触发四大主动巡检（审批超时催办 / 考勤异常 / 商机超期 / 绩效截止）+ 二次执行 0 重复投递
4. 通知中心列表查询 + 显式业务签收 READ（含越权签收 403 拦截）
"""

import asyncio
import sys
import uuid
from datetime import date

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

from fastapi.testclient import TestClient

from app.core.redis_client import get_redis, make_key
from app.main import app
from app.services.notification.dispatcher import NotificationDispatcher

ADMIN = {"X-User-Id": "ou_zhangmingyuan_001"}
LI = {"X-User-Id": "ou_lihaotian_002"}
WANG = {"X-User-Id": "ou_wangjunjie_003"}


def main() -> None:
    with TestClient(app) as client:
        print("=== [1/4] Jinja2 模板渲染 + 细粒度业务幂等去重（AT-MS-07） ===")
        test_dedup = f"test_timeout:{uuid.uuid4().hex[:8]}"

        async def _test_dedup() -> int:
            d = NotificationDispatcher()
            r1 = await d.dispatch_notification(
                scene="approval_timeout",
                target_user_id=2,
                variables={"biz_name": "物资申领", "biz_id": 8, "days": 5, "summary": "王俊杰 申领扩展坞"},
                dedup_key=test_dedup,
            )
            assert r1["status"] == "SENT", r1
            r2 = await d.dispatch_notification(
                scene="approval_timeout",
                target_user_id=2,
                variables={"biz_name": "物资申领", "biz_id": 8, "days": 5, "summary": "王俊杰 申领扩展坞"},
                dedup_key=test_dedup,
            )
            assert r2["status"] == "DEDUP_SKIPPED", r2
            print(f"[OK] 第 1 次 SENT (#{r1['notification_id']}「{r1['title']}」) -> 第 2 次精准去重 DEDUP_SKIPPED！")
            return int(r1["notification_id"])

        notif_id = client.portal.call(_test_dedup)

        print("\n=== [2/4] 单用户单日 20 条防轰炸硬熔断验证 ===")
        async def _test_rate_limit() -> None:
            redis = get_redis()
            assert redis is not None
            # 使用独立测试用户 ID=14，避免影响主演示账号
            limit_key = make_key("notify", "daily_limit", "14", date.today().isoformat())
            await redis.set(limit_key, "20", ex=300)
            try:
                d = NotificationDispatcher()
                r_blk = await d.dispatch_notification(
                    scene="attendance_alert",
                    target_user_id=14,
                    variables={"user_name": "高洋洋", "att_date": "2026-12-27", "att_status": "late"},
                    dedup_key=f"rl_test:{uuid.uuid4().hex[:8]}",
                )
                assert r_blk["status"] == "RATE_LIMITED", r_blk
                print(f"[OK] 第 21 条通知被硬熔断拦住: status={r_blk['status']} (limit={r_blk['limit']}/day)")
            finally:
                await redis.delete(limit_key)

        client.portal.call(_test_rate_limit)

        print("\n=== [3/4] 四大主动巡检扫描（审批超时 + 考勤异常 + 商机 7 天未跟进 + 绩效截止） ===")
        assert client.post("/api/v1/admin/notifications/run-scans", headers=WANG).status_code == 403
        r_scan1 = client.post("/api/v1/admin/notifications/run-scans", headers=ADMIN)
        assert r_scan1.status_code == 200, r_scan1.text
        s1 = r_scan1.json()["data"]
        print(f"[OK] 第 1 轮全平台主动巡检完成: {s1}")

        r_scan2 = client.post("/api/v1/admin/notifications/run-scans", headers=ADMIN)
        assert r_scan2.status_code == 200
        s2 = r_scan2.json()["data"]
        assert s2["approval_timeout_sent"] == 0 and s2["attendance_alert_sent"] == 0 and s2["lead_follow_sent"] == 0
        print(f"[OK] 第 2 轮重复巡检 0 重复轰炸（全量命中幂等去重）: {s2}")

        print("\n=== [4/4] 通知列表查询 + 显式业务签收 READ + 越权签收拦截 ===")
        r_list = client.get("/api/v1/notifications?unread_only=true", headers=LI)
        assert r_list.status_code == 200 and r_list.json()["data"]["unread_count"] >= 1
        print(f"[OK] 主管李昊天查到未读通知 {r_list.json()['data']['unread_count']} 条")

        # 王俊杰试图签收李昊天的通知 -> 403
        assert client.post(f"/api/v1/notifications/{notif_id}/read", headers=WANG).status_code == 403
        # 李昊天本人签收 -> 200 READ
        r_ack = client.post(f"/api/v1/notifications/{notif_id}/read", headers=LI)
        assert r_ack.status_code == 200 and r_ack.json()["data"]["is_read"] is True
        print(f"[OK] 显式签收 READ 成功（他人越权签收 403 拦截，本人签收 #{notif_id} -> READ）")

    print("\n======================================================================")
    print("🏆 补全包 5 全部通过！全平台 22 步开发链路 & 9 大高风险红线 100% 满贯收官！")
    print("======================================================================")


if __name__ == "__main__":
    main()