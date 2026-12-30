# AI 数字员工平台（ai-digital-employee）

基于 **Hermes（主智能体）+ MCP Server（业务工具与 LangGraph 状态机）+ FastAPI（管理与探针）** 的企业级智能办公助手平台。

## 当前进度：第 01 步 · 项目初始化与基础设施底座

- 工程骨架与配置中心：[app/config/settings.py](app/config/settings.py)
- 四套存储异步连接池：
  - MySQL 业务主库：[app/core/database.py](app/core/database.py)
  - PostgreSQL LangGraph Checkpointer：[app/core/postgres_pool.py](app/core/postgres_pool.py)
  - Redis 缓存与延迟队列：[app/core/redis_client.py](app/core/redis_client.py)
  - Milvus 知识向量库：[app/core/milvus_client.py](app/core/milvus_client.py)
- FastAPI 入口与 Lifespan 生命周期：[app/main.py](app/main.py)
- MySQL 28 张业务表与模拟数据脚本：`migrations/001_schema.sql`、`migrations/002_seed_data.sql`

## 快速启动与第 01 步验收

1. 编辑根目录 `.env`，填入你的 MySQL、PostgreSQL、Redis、Milvus 连接地址以及阿里云百炼 `DASHSCOPE_API_KEY`。
2. 一键建表并导入模拟数据（28 张表 + 15 名初始员工）：
   ```powershell
   .\.venv\Scripts\python.exe -m scripts.init_mysql_db
   ```
3. 测试阿里云百炼 Qwen 大模型连通性：
   ```powershell
   .\.venv\Scripts\python.exe -m scripts.probe_qwen
   ```
4. 启动 FastAPI 服务并验证探针：
   ```powershell
   .\.venv\Scripts\python.exe -m uvicorn app.main:app --host 0.0.0.0 --port 8000
   ```
   - 存活探针：`GET http://127.0.0.1:8000/api/v1/health`
   - 四库就绪探针：`GET http://127.0.0.1:8000/api/v1/ready`
   - Swagger 接口文档：`http://127.0.0.1:8000/docs`
