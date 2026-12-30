"""阿里云百炼（DashScope / Qwen）API Key 连通性探针（对应文档 07a01）。

用法：
    python -m scripts.probe_qwen
"""

import asyncio
from langchain_openai import ChatOpenAI
from app.config.settings import settings


async def main() -> None:
    if not settings.DASHSCOPE_API_KEY or settings.DASHSCOPE_API_KEY.startswith("sk-your"):
        raise SystemExit("请先在 .env 中填入真实的 DASHSCOPE_API_KEY")

    print(f"正在测试阿里云百炼模型: {settings.LLM_MODEL_MAIN} ({settings.DASHSCOPE_BASE_URL}) ...")
    llm = ChatOpenAI(
        model=settings.LLM_MODEL_MAIN,
        api_key=settings.DASHSCOPE_API_KEY,
        base_url=settings.DASHSCOPE_BASE_URL,
        temperature=0.1,
    )
    resp = await llm.ainvoke("请用一句话自我介绍，说明你是企业 AI 数字员工助手。")
    print("\n[OK] 模型响应成功：")
    print(resp.content)


if __name__ == "__main__":
    asyncio.run(main())
