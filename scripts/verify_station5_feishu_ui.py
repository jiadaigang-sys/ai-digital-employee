"""第 5 站（收官站）验收脚本：飞书 Webhook 握手 + 5 分钟幂等去重 + Interactive Card + Vue 工作台首页。"""

import asyncio
import json
import sys
import uuid

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

from fastapi.testclient import TestClient

from app.main import create_app


def main() -> None:
    with TestClient(create_app()) as client:
        print("=== [1/4] 飞书 url_verification 握手挑战验收 ===")
        r1 = client.post(
            "/api/v1/webhook/feishu",
            json={"type": "url_verification", "challenge": "feishu_challenge_xyz_2026"},
        )
        assert r1.status_code == 200 and r1.json()["challenge"] == "feishu_challenge_xyz_2026"
        print(f"[OK] 握手通过: {r1.json()}")

        print("\n=== [2/4] 飞书消息事件全链路调用 + Interactive Card 返回 ===")
        msg_id = f"om_test_{uuid.uuid4().hex[:10]}"
        event_body = {
            "header": {"event_id": msg_id, "event_type": "im.message.receive_v1"},
            "event": {
                "sender": {"sender_id": {"open_id": "ou_wangjunjie_003"}},
                "message": {
                    "message_id": msg_id,
                    "content": json.dumps({"text": "事假一年最多可以请多少天？"}, ensure_ascii=False),
                },
            },
        }
        r2 = client.post("/api/v1/webhook/feishu", json=event_body)
        assert r2.status_code == 200, r2.text
        d2 = r2.json()
        assert d2["dedup"] is False
        assert "20" in d2["agent_result"]["reply"]
        assert d2["feishu_card"]["header"]["title"]["content"] == "企业制度知识库解答"
        print(f"[OK] 飞书事件触发 RAG 成功，卡片标题={d2['feishu_card']['header']['title']['content']}")

        print("\n=== [3/4] 飞书网络重推 5 分钟幂等去重拦截 ===")
        r3 = client.post("/api/v1/webhook/feishu", json=event_body)
        assert r3.status_code == 200 and r3.json()["dedup"] is True
        print(f"[OK] 相同 message_id={msg_id} 二次推送已幂等拦截: {r3.json()}")

        print("\n=== [4/4] Vue 3 可视化工作台首页验收 ===")
        r4 = client.get("/")
        assert r4.status_code == 200 and "AI 数字员工平台" in r4.text
        print("[OK] GET / 返回 HTTP 200，Vue 3 工作台页面就绪！")

    print("\n========================================================")
    print("🏆 恭喜！AI 数字员工平台全 5 站（8 大模块 + 飞书 + 前端）全部通关！")
    print("========================================================")


if __name__ == "__main__":
    main()