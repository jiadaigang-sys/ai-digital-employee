"""阿里云百炼（DashScope）统一大模型客户端工厂（对应文档 04d & 07a03）。

分层调用策略：
- 主模型（qwen-plus）：意图分类、槽位提取、RAG 回答生成
- 轻量模型（qwen-turbo）：简单格式化与摘要
- 视觉模型（qwen-vl-max）：差旅报销发票多模态 OCR
"""

from langchain_openai import ChatOpenAI

from app.config.settings import settings


def create_qwen_model(
    model_name: str | None = None,
    temperature: float = 0.0,
    timeout: float = 30.0,
) -> ChatOpenAI:
    """创建指向阿里云百炼 OpenAI 兼容端点的 ChatOpenAI 实例。"""
    if not settings.DASHSCOPE_API_KEY:
        raise RuntimeError("缺少 DASHSCOPE_API_KEY，请在 .env 中配置阿里云百炼 API Key")

    return ChatOpenAI(
        model=model_name or settings.LLM_MODEL_MAIN,
        api_key=settings.DASHSCOPE_API_KEY,
        base_url=settings.DASHSCOPE_BASE_URL,
        temperature=temperature,
        timeout=timeout,
    )
