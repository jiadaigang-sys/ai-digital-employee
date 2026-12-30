# 🤖 企业级 AI 数字员工平台（AI Digital Employee Platform）

> 基于 **FastAPI + 阿里云千问全栈模型（Qwen-Plus / Qwen3-VL / Embedding-v3 / Qwen3-Rerank）+ LangGraph + 四套异构存储底座 + 飞书长连接机器人 + Vue 3 双屏工作台** 构建的企业级智能办公 Agent 平台。

将企业内分散在 6+ 个传统 OA 系统中的 **8 大高频办公场景** 收拢至统一对话入口（支持 **飞书单聊/群聊 `@机器人` / 交互卡片 / 发发票照片 / 拖文档热更新** 与 **Vue 3 实时演示工作台**），并落地完整 RBAC 三层行级安全防火墙、Prompt 注入防护、时态版本规则引擎与防骚扰主动通知治理。

---

## 🏗️ 系统整体架构

```mermaid
flowchart TB
    subgraph Client["前端与企业协作入口"]
        FS["飞书客户端（单聊 / 群聊@ / 卡片回调 / 发图 / 拖文档）"]
        WEB["Vue 3 交互工作台（5角色切换 / 一键审批 / 传发票 / 自动弹窗）"]
    end

    subgraph Security["网关与安全防线 (app/core)"]
        DEDUP["Redis 5分钟消息去重"]
        AUTH["身份鉴权中间件 (auth.py)<br/>白名单 + Redis 30m 缓存 + 飞书通讯录惰性建档"]
        GUARD["安全安检门 (security_guard.py)<br/>Prompt 注入拦截 + PII(身份证/银行卡/手机)日志脱敏"]
    end

    subgraph Brain["AI 总控编排大脑 (app/hermes)"]
        ROUTER["12 意图 Function Calling 路由<br/>置信度 < 0.70 模糊追问澄清"]
        BRIDGE["多轮桥接 & 会话注册表<br/>最多 2 并发会话 + Redis Lua 10s 分布式锁 + 3 轮熔断"]
        AGENT["HermesAgent 统一分发中枢 (agent.py)"]
    end

    subgraph Modules["8 大核心业务模块 + 平台治理 (app/services & app/mcp)"]
        M1["📚 企业知识库 RAG<br/>PDF/Word/MD + Rerank + τ=0.40 防幻觉"]
        M2["💻 物资申领状态机<br/>LangGraph 4节点 + PG 断点恢复"]
        M3["🧾 差旅报销 & OCR<br/>Qwen3-VL + 价税自洽 + 差标校验 + 财务终审"]
        M4["🗓️ 出勤与假勤<br/>请假二次确认 + 余额/重叠校验 + 补卡"]
        M5["⚖️ 统一审批中心<br/>同事务扣假 + 流水 + 结果通知回推"]
        M6["📊 绩效考核<br/>三层行级安全 + 防篡改 400 + 申诉"]
        M7["📈 销售线索 CRM<br/>归属隔离 + 脱敏 + 7天预警 + 管理员导出"]
        M8["🔔 规则热更新 & 主动通知<br/>时态追加写 + Pub/Sub + Jinja2 + 20条/日熔断"]
    end

    subgraph Storage["四套底层存储底座"]
        MYSQL[("MySQL 8.4<br/>28张强一致业务表")]
        PG[("PostgreSQL<br/>LangGraph Checkpointer 断点库")]
        REDIS[("Redis<br/>缓存 / Lua锁 / ZSET定时 / Pub-Sub / 限流")]
        MILVUS[("Milvus / Zilliz Cloud<br/>1024维语义向量库")]
    end

    Client --> DEDUP --> AUTH --> GUARD --> AGENT
    AGENT <--> ROUTER
    AGENT <--> BRIDGE
    AGENT --> Modules
    Modules --> Storage
```

---

## ✨ 核心功能矩阵（8 大业务模块 + 2 大治理引擎）

| 模块 | 核心能力与工程亮点 |
|---|---|
| **1. 对话引擎与安全护盾** | 12 意图结构化路由 + `0.70` 置信度追问门禁；入口 **Prompt 注入防火墙** + 身份证/银行卡/手机号日志脱敏；飞书 5 分钟去重与单聊/群聊 `@机器人` 适配 |
| **2. 企业知识库 RAG** | 支持 PDF / Word（保留表格语义与章节面包屑）/ Markdown 解析；RBAC 文档权限过滤 → Zilliz 向量初筛 Top-20 → **`qwen3-rerank`** 精排 → `τ=0.40` 防幻觉拒答；支持 **飞书直接拖文档软下线旧版（`is_active=0`）秒级热更新** |
| **3. 物资申领（LangGraph）** | 4 节点多轮状态机，动态读取品类必填字段（办公用品直出、IT 设备追问规格与归还日）；挂载 **PostgreSQL Checkpointer** 支持服务重启无损断点恢复；支持提交前二次确认卡片与审批中撤销 |
| **4. 出勤管理与审批闭环** | 考勤与假期余额查询、请假余额/日期重叠双校验 + 二次确认草稿、本人补卡（≤3 次/月）；主管飞书/网页逐条一键审批，**同事务更新单据 + 原子扣减年假 + 写入 `t_approval_record` + 反向推送结果通知** |
| **5. 差旅报销与多模态 OCR** | 飞书直接发发票照片 / 网页传图 → `Semaphore(3)` 限流调用 **`qwen3-vl-plus`** 零模板识图 → `0.85` 置信度与价税自洽双门禁；支持住宿单晚均摊、高铁一等座超标拦截、200 元/天免票餐补派生、Redis+MySQL 双层发票防重与 **财务部专属终审（403 隔离）** |
| **6. 绩效考核（行级安全）** | **三层行级安全防火墙**：角色门禁 + 基于 `t_department` 的 SQL 行级隔离 + 敏感字段脱敏（员工隐藏部门排名），所有越权 403 写入 `t_audit_log`；支持主管打分、已归档 400 防篡改与员工申诉 |
| **7. 销售线索 CRM** | 按 `assigned_to` 归属隔离与非负责人手机号脱敏、跟进记录回填、7 天未跟进商机预警、仅管理员可导出全量线索（带审计） |
| **8. 节假日与全员广播** | HR 支持接口或**聊天框大白话发布放假通知与全员公告**，自动生成全员回执、入 ZSET 定时调度队列，并同步通过飞书 OpenAPI 向在线客户端实时推送交互卡片 |
| **9. 业务规则引擎热更新** | 报销规则采用 **`SELECT ... FOR UPDATE` 行锁 + 时态版本追加写**（严禁原地覆盖旧金额破坏历史审计），发布后通过 **Redis Pub/Sub (`dep:rule:updated`)** 秒级广播失效缓存；审批流分档采用白名单算子杜绝 `eval()` |
| **10. 主动通知防骚扰治理** | 数据库 **Jinja2** 模板渲染 + 细粒度 `dedup_key` 幂等去重 + **单用户单日 20 条硬熔断**；严格区分 `SENT` 送达与 `READ` 显式签收；内置审批超时、考勤异常、商机超期、绩效截止四大主动巡检 |

---

## 🛠️ 技术栈与四套存储分工

| 层级 | 技术选型 | 核心职责 |
|---|---|---|
| **Web / 网关** | Python 3.13、FastAPI、Uvicorn、lark-oapi（飞书长连接）、Vue 3 | 异步 REST API、Swagger 文档、飞书 WebSocket 长连接与交互卡片、双屏演示工作台 |
| **AI 与编排** | LangChain、LangGraph、阿里云百炼（`qwen-plus` / `qwen3-vl-plus` / `text-embedding-v3` / `qwen3-rerank`） | 意图路由、结构化抽取、多轮状态机、多模态发票 OCR、RAG 向量化与精排 |
| **MySQL 8.4** | SQLAlchemy 2.x Async + `aiomysql` | 28 张强一致业务主表（组织/角色/请假/申领/报销/发票/绩效/规则/通知/审计） |
| **PostgreSQL** | `psycopg3` AsyncPool + `AsyncPostgresSaver` | LangGraph Checkpointer 专用状态快照库（`checkpoints` / `blobs` / `writes`） |
| **Redis** | `redis.asyncio` + Lua 脚本 | 角色缓存(30m)、消息去重(5m)、10s 分布式防连点锁、ZSET 延迟队列、Pub/Sub 热更新、20 条限流 |
| **Milvus** | Zilliz Cloud Serverless (`pymilvus`) | 1024 维知识向量存储与 `is_active` 版本软隔离检索 |

---

## 📂 项目目录结构

```text
ai-digital-employee/
├── app/
│   ├── main.py                # FastAPI 总入口（Lifespan 初始化四库 & 后台 Cron Worker）
│   ├── config/settings.py     # 统一环境变量配置中心
│   ├── core/                  # 四套存储连接池 + auth.py 鉴权门卫 + security_guard.py 安全护盾
│   ├── hermes/                # AI 总控大脑（agent / router / bridge / session_registry / SKILL.md）
│   ├── mcp/supply/graph.py    # LangGraph 物资申领 4 节点多轮状态机
│   ├── models/ & schemas/     # ORM 表模型与 Pydantic 强契约模型
│   ├── api/v1/                # 10 组 REST 路由与飞书交互卡片组装器
│   ├── services/              # 8 大业务领域服务（knowledge/attendance/approval/expense/performance/ops/rules/notification）
│   └── static/index.html      # Vue 3 交互与运维演示工作台
├── migrations/                # 001_schema.sql (28表) + 002_seed_data.sql (15员工模拟数据)
├── config/.env.example        # 环境变量配置模板（不含密钥）
├── data/                      # 示例企业制度 Word 与测试发票图片
└── scripts/                   # 启动入口 (run_server / run_feishu_bot) 与全套自动化验收脚本
```

---

## 🚀 快速启动指南

### 1. 环境准备与依赖安装
```powershell
python -m venv .venv
.\.venv\Scripts\pip.exe install -r requirements.txt
```

### 2. 配置环境变量
复制 `config/.env.example` 为项目根目录 `.env`，填入你的 MySQL、PostgreSQL、Redis、Milvus/Zilliz Cloud、阿里云百炼 `DASHSCOPE_API_KEY` 以及飞书 `FEISHU_APP_ID / FEISHU_APP_SECRET`。

### 3. 初始化数据库（28 张业务表 + 15 名模拟员工 + PG 断点表）
```powershell
.\.venv\Scripts\python.exe -m scripts.init_mysql_db
.\.venv\Scripts\python.exe -m scripts.init_postgres_db
```

### 4. 启动服务与飞书长连接机器人
```powershell
# 启动后端 API 与 Vue 3 工作台（Windows 下自动强制使用 SelectorEventLoop 兼容 psycopg3）
$env:APP_PORT="8001"; .\.venv\Scripts\python.exe -m scripts.run_server

# 新开终端启动真实飞书长连接机器人（无需公网 IP / 内网穿透）
.\.venv\Scripts\python.exe -m scripts.run_feishu_bot
```

启动后访问：
- 🌐 Vue 3 交互工作台：`http://127.0.0.1:8001/`
- 📖 Swagger 在线接口文档：`http://127.0.0.1:8001/docs`
- 🩺 四套存储实时探针：`http://127.0.0.1:8001/api/v1/ready`

### 5. 一键运行全链路验收脚本
```powershell
.\.venv\Scripts\python.exe -m scripts.verify_pack1
.\.venv\Scripts\python.exe -m scripts.verify_pack2
.\.venv\Scripts\python.exe -m scripts.verify_pack3
.\.venv\Scripts\python.exe -m scripts.verify_pack4
.\.venv\Scripts\python.exe -m scripts.verify_pack5
```