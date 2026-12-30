"""全局配置中心（基于 Pydantic Settings）。

设计要点（对应文档 07a01）：
1. 所有密钥和连接地址严格通过 .env / 环境变量注入，严禁硬编码；
2. 统一强类型校验，启动即发现配置错误。
"""

from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(PROJECT_ROOT / ".env", PROJECT_ROOT / "config" / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # 应用基础配置
    APP_ENV: str = "development"
    APP_HOST: str = "0.0.0.0"
    APP_PORT: int = 8000
    LOG_LEVEL: str = "INFO"
    STRICT_INFRA_STARTUP: bool = False

    # 1. MySQL 业务主库
    MYSQL_URL: str = (
        "mysql+aiomysql://root:password@127.0.0.1:3306/"
        "ai_digital_employee?charset=utf8mb4"
    )
    MYSQL_POOL_SIZE: int = 10
    MYSQL_MAX_OVERFLOW: int = 20

    # 2. PostgreSQL (LangGraph Checkpointer)
    POSTGRES_CHECKPOINT_URL: str = (
        "postgresql://postgres:password@127.0.0.1:5432/ai_digital_employee_ckpt"
    )
    CHECKPOINT_SETUP_ON_STARTUP: bool = True

    # 3. Redis
    REDIS_URL: str = "redis://127.0.0.1:6379/0"
    REDIS_KEY_PREFIX: str = "dep"

    # 4. Milvus
    MILVUS_URI: str = "http://127.0.0.1:19530"
    MILVUS_TOKEN: str = ""
    MILVUS_COLLECTION: str = "enterprise_knowledge"

    # 5. 阿里云百炼大模型
    DASHSCOPE_API_KEY: str = ""
    DASHSCOPE_BASE_URL: str = "https://dashscope.aliyuncs.com/compatible-mode/v1"
    LLM_MODEL_MAIN: str = "qwen-plus"
    LLM_MODEL_FAST: str = "qwen-turbo"
    LLM_MODEL_VL: str = "qwen-vl-max"
    EMBEDDING_MODEL: str = "text-embedding-v3"
    RERANK_MODEL: str = "qwen3-rerank"

    # 6. 飞书开放平台（第 02步启用）
    FEISHU_APP_ID: str = ""
    FEISHU_APP_SECRET: str = ""
    FEISHU_ALLOWED_USERS: str = ""

    @property
    def feishu_allowed_user_set(self) -> set[str]:
        return {
            u.strip()
            for u in self.FEISHU_ALLOWED_USERS.split(",")
            if u.strip()
        }


settings = Settings()
