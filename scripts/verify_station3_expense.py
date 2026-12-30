"""第 3 站验收脚本：
1. 统一对话总入口识别报销意图 -> 精准查出王俊杰名下已审批的成都出差单 #5
2. 合规报销原子写入三张表（t_expense + t_expense_item 含免票餐补 + t_invoice）
3. 重复提交同一张发票 -> 被 Redis + MySQL 双重防重 100% 拦截 HTTP 400
4. 超标报销测试（成都 2 晚 1000 元 = 500/晚 > 400）：默认拦截 -> 勾选特批加签后成功落库且审批人升级至总监(1)
"""

import asyncio
import sys
import uuid

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

from fastapi.testclient import TestClient
from sqlalchemy import text

from app.core.database import get_session_factory
from app.core.redis_client import get_redis, make_key
from app.main import create_app


async def _cleanup_expenses(expense_ids: list[int], dup_keys: list[tuple[str, str]]) -> None:
    factory = get_session_factory()
    async with factory() as session:
        for eid in expense_ids:
            await session.execute(
                text(
                    "DELETE FROM t_invoice WHERE expense_item_id IN "
                    "(SELECT id FROM t_expense_item WHERE expense_id = :eid)"
                ),
                {"eid": eid},
            )
            await session.execute(text("DELETE FROM t_expense_item WHERE expense_id = :eid"), {"eid": eid})
            await session.execute(text("DELETE FROM t_expense WHERE id = :eid"), {"eid": eid})
        await session.commit()

    redis = get_redis()
    if redis is not None:
        for code, num in dup_keys:
            await redis.delete(make_key("tmp", "invoice_dup", code, num))


def main() -> None:
    headers = {"X-User-Id": "ou_wangjunjie_003"}  # 王俊杰 (user_id=3)，出差单 #5 = 成都 2025-07-20~22 (2晚3天)
    created_ids: list[int] = []
    created_dups: list[tuple[str, str]] = []
    suffix = uuid.uuid4().hex[:6].upper()

    with TestClient(create_app()) as client:
        print("=== [1/4] 统一对话总入口触发差旅报销引导 ===")
        r1 = client.post(
            "/api/v1/chat/send",
            headers=headers,
            json={"message": "我要报销上次去成都出差的费用"},
        )
        assert r1.status_code == 200, r1.text
        d1 = r1.json()["data"]
        print(f"回复: {d1['reply']}")
        assert d1["module"] == "expense" and "成都" in d1["reply"]

        print("\n=== [2/4] 合规报销原子三表落库（成都 2 晚 760 元 = 380/晚 <= 400）===")
        inv1_code, inv1_num = "5101", f"TESTCD{suffix}1"
        created_dups.append((inv1_code, inv1_num))
        r2 = client.post(
            "/api/v1/expense/submit",
            headers=headers,
            json={
                "trip_id": 5,
                "invoice_ocr": {
                    "invoice_code": inv1_code,
                    "invoice_number": inv1_num,
                    "invoice_date": "2025-07-22",
                    "total_amount": 760.0,
                    "buyer_name": "星云科技有限公司",
                    "items_description": "住宿费",
                },
            },
        )
        assert r2.status_code == 200, r2.text
        d2 = r2.json()["data"]
        created_ids.append(d2["expense_id"])
        print(
            f"[OK] 报销单 {d2['expense_no']} 落库成功 | 明细={d2['breakdown']} "
            f"| 总计={d2['total_amount']} | 审批人={d2['approver_id']}"
        )
        assert d2["total_amount"] == 1360.0  # 760 住宿 + 3天*200 餐补
        assert d2["has_override"] is False and d2["approver_id"] == 2

        print("\n=== [3/4] 同一张发票二次提交防重拦截 ===")
        r3 = client.post(
            "/api/v1/expense/submit",
            headers=headers,
            json={
                "trip_id": 5,
                "invoice_ocr": {
                    "invoice_code": inv1_code,
                    "invoice_number": inv1_num,
                    "invoice_date": "2025-07-22",
                    "total_amount": 760.0,
                    "buyer_name": "星云科技有限公司",
                    "items_description": "住宿费",
                },
            },
        )
        assert r3.status_code == 400, r3.text
        print(f"[OK] 重复发票被拦截: HTTP {r3.status_code} {r3.json()['detail']}")

        print("\n=== [4/4] 超标住宿拦截 -> 开启特批加签升级审批人至总监(1) ===")
        inv2_code, inv2_num = "5101", f"TESTCD{suffix}2"
        created_dups.append((inv2_code, inv2_num))
        over_ocr = {
            "invoice_code": inv2_code,
            "invoice_number": inv2_num,
            "invoice_date": "2025-07-22",
            "total_amount": 1000.0,  # 2晚 1000元 = 500/晚 > 成都标准 400/晚
            "buyer_name": "星云科技有限公司",
            "items_description": "住宿费",
        }
        r4_block = client.post(
            "/api/v1/expense/submit",
            headers=headers,
            json={"trip_id": 5, "invoice_ocr": over_ocr, "accept_override": False},
        )
        assert r4_block.status_code == 400
        print(f"[OK] 未填特批被拦截: {r4_block.json()['detail']}")

        r4_ok = client.post(
            "/api/v1/expense/submit",
            headers=headers,
            json={
                "trip_id": 5,
                "invoice_ocr": over_ocr,
                "accept_override": True,
                "override_reason": "展会期间客户指定酒店价格上浮",
            },
        )
        assert r4_ok.status_code == 200, r4_ok.text
        d4 = r4_ok.json()["data"]
        created_ids.append(d4["expense_id"])
        assert d4["has_override"] is True and d4["approver_id"] == 1
        print(f"[OK] 特批加签提交成功: {d4['expense_no']} | has_override=True | 审批人已自动升级为总监 ID:{d4['approver_id']}")

        client.portal.call(_cleanup_expenses, created_ids, created_dups)

    print("\n==========================================")
    print("🎉 第 3 站（差旅报销原子三表落库 + 防重 + 特批升级）全部验收通过！")
    print("==========================================")


if __name__ == "__main__":
    main()