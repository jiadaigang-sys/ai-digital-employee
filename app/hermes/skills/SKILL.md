# Hermes Skills 能力路由目录（对照文档 07a03）

本目录沉淀 AI 数字员工平台暴露给 Hermes 主智能体的标准业务技能契约，与 `app/hermes/router.py` 中的 `SKILL_MCP_TOOL_MAPPING` 一一对应：

| 业务意图 (`BusinessIntent`) | 目标 MCP Tool | 所属业务模块 | 典型口语触发示例 |
| :--- | :--- | :--- | :--- |
| `requisition_apply` | `mcp_oa_requisition_process` | 物资申领 | 帮我领一包 A4 纸 / 申请一台 27 寸显示器 |
| `requisition_status` | `mcp_oa_requisition_query` | 物资申领 | 我上次申领的键盘审批到哪了 |
| `expense_reimburse` | `mcp_expense_process` | 差旅报销 | 报销上周去上海出差的高铁票和住宿费 |
| `attendance_query` | `mcp_attendance_query_attendance` | 出勤管理 | 查一下我本月考勤 / 我还剩几天年假 |
| `leave_apply` | `mcp_attendance_leave_process` | 出勤管理 | 我明天下午想请半天事假 |
| `clock_correction` | `mcp_attendance_clock_correction` | 出勤管理 | 昨天晚上忘打下班卡了，帮我补卡 |
| `policy_query` | `mcp_knowledge_search` | 企业知识库 | 一线城市出差住宿标准是多少 / 事假一年能请几天 |
| `lead_query` | `mcp_crm_query_leads` | 销售线索 | 查一下华东区最近待跟进的客户线索 |
| `performance_query` | `mcp_performance_query` | 绩效考核 | 看看我上个季度的绩效得分和评语 |
| `holiday_query` | `mcp_holiday_query_notices` | 节假日通知 | 今年国庆放几天假 / 哪天调休补班 |
| `holiday_notice_create` | `mcp_holiday_create_notice` | 节假日通知 | 帮我给全员发一份中秋放假通知卡片 |
