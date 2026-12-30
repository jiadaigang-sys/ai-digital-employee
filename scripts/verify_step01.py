"""第 01 步全项一键验收脚本（数据库探针 + 阿里云百炼探针 + FastAPI Lifespan 验收）。

用法：
    python -m scripts.verify_step01
"""

import asyncio
import json
import sys

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

from fastapi.testclient import TestClient
from langchain_openai import ChatOpenAI

from app.config.settings import settings
from app.main import create_app


async def check_qwen() -> None:
    print("\n=== [2/2] 阿里云百炼大模型探针 ===")
    key = settings.DASHSCOPE_API_KEY
    if not key or key.startswith("sk-your"):
        print("[FAIL] DASHSCOPE_API_KEY 尚未配置")
        return

    print(f"当前配置: prefix={key[:6]}... (len={len(key)}), base_url={settings.DASHSCOPE_BASE_URL}, model={settings.LLM_MODEL_MAIN}")
    try:
        llm = ChatOpenAI(
            model=settings.LLM_MODEL_MAIN,
            api_key=key,
            base_url=settings.DASHSCOPE_BASE_URL,
            temperature=0.1,
            max_retries=0,
            timeout=15,
        )
        resp = await llm.ainvoke("请用15字以内回复：连接成功")
        print(f"[OK] 百炼模型连通成功: {resp.content}")
    except Exception as exc:
        print(f"[FAIL] 默认端点调用失败: {type(exc).__name__}: {exc}")
        if key.startswith("sk-ws-") and "coding.dashscope" not in settings.DASHSCOPE_BASE_URL:
            print("检测到 sk-ws- 前缀 Key，尝试探测 Coding Plan 端点 https://coding.dashscope.aliyuncs.com/v1 ...")
            try:
                llm2 = ChatOpenAI(
                    model=settings.LLM_MODEL_MAIN,
                    api_key=key,
                    base_url="https://coding.dashscope.aliyuncs.com/v1",
                    temperature=0.1,
                    max_retries=0,
                    timeout=15,
                )
                resp2 = await llm2.ainvoke("请用15字以内回复：连接成功")
                print(f"[HINT] Coding Plan 端点可用！响应: {resp2.content}")
            except Exception as exc2:
                print(f"[INFO] Coding Plan 端点也未通过: {type(exc2).__name__}: {exc2}")


def main() -> None:
    print("=== [1/2] FastAPI Lifespan + 四套存储探针验收 ===")
    app = create_app()
    with TestClient(app) as client:
        h = client.get("/api/v1/health")
        print(f"GET /api/v1/health -> HTTP {h.status_code}: {json.dumps(h.json(), ensure_ascii=False)}")

        r = client.get("/api/v1/ready")
        print(f"GET /api/v1/ready  -> HTTP {r.status_code}:")
        print(json.dumps(r.json(), ensure_ascii=False, indent=2))

    asyncio.run(check_qwen())


if __name__ == "__main__":
    main()
