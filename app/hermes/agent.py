"""统一对话总控大脑（Hermes Host Agent Orchestrator · 全 8 大业务模块终版）。

已全部接通：
1. 企业知识库 RAG（制度问答 + Rerank 防幻觉）
2. 物资申领（LangGraph 状态机 + PostgreSQL 断点恢复 + 申领进度查询）
3. 差旅报销（行程与历史报销引导 + OCR/规则引擎落库）
4. 出勤管理（考勤与余额查询 + 请假校验 + 本人补卡）
5. 节假日通知（放假安排查询 + 回执确认）
6. 销售线索 CRM（权限隔离 + 超期跟进预警）
7. 绩效考核（三层行级安全权限防火墙 + 越权审计）
"""

import logging
from typing import Any

from fastapi import HTTPException
from sqlalchemy import text
from app.services.approval.approval_service import handle_approval_chat
from app.core.database import get_session_factory
from app.core.postgres_pool import get_checkpointer
from app.core.redis_client import get_redis, make_key
from app.hermes.bridge import HermesConversationBridge
from app.hermes.router import get_skill_router
from app.hermes.session_registry import HermesSessionRegistry
from app.mcp.supply.graph import build_supply_graph
from app.schemas.auth import UserContext
from app.schemas.intent import BusinessIntent
from app.services.attendance.attendance_service import (
    extract_clock_correction_from_text,
    extract_leave_from_text,
    query_attendance_and_balance,
    submit_clock_correction,
    submit_leave_request,
)
from app.services.expense.expense_service import list_my_expenses_and_trips
from app.services.knowledge.rag_service import RAGService
from app.services.ops.business_ops_service import (
    query_holiday_notices,
    query_sales_leads,
    scan_overdue_leads,
)
from app.services.performance.permission_service import (
    query_company_overview,
    query_my_performance,
    query_team_performance,
)
from app.services.attendance.leave_draft import (
    clear_leave_draft,
    get_leave_draft,
    prepare_leave_confirm_draft,
)
from app.services.notification.chat_notice_service import (
    handle_publish_notice_chat,
    is_publish_notice_intent,
)
logger = logging.getLogger(__name__)

CONFIRM_KEYWORDS = ("确认", "确认提交", "同意提交", "好的提交", "提交吧", "ok", "yes")
CANCEL_KEYWORDS = ("取消", "不领了", "算了", "放弃", "撤销")


class LocalMcpDispatcher:
    """本地进程内 MCP 调度器（直接驱动垂直业务 LangGraph 状态机）。"""

    def __init__(self, user: UserContext, is_confirmed: bool = False) -> None:
        self.user = user
        self.is_confirmed = is_confirmed

    async def call_tool(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if tool_name == "mcp_supply_process":
            checkpointer = get_checkpointer()
            if checkpointer is None:
                raise RuntimeError("PostgreSQL Checkpointer 未就绪")
            graph = build_supply_graph(checkpointer)
            config = {"configurable": {"thread_id": arguments["thread_id"]}}
            state = await graph.ainvoke(
                {
                    "thread_id": arguments["thread_id"],
                    "user_id": self.user.user_id,
                    "department_id": self.user.department_id,
                    "user_input": arguments["user_input"],
                    "is_confirmed": self.is_confirmed,
                },
                config=config,
            )
            return {
                "thread_id": arguments["thread_id"],
                "status": state["status"],
                "ask_count": int(state.get("ask_count") or 0),
                "missing_slots": list(state.get("missing_slots") or []),
                "prompt_message": state["prompt_message"],
                "card_template": state.get("card_template"),
                "biz_result": state.get("biz_result"),
            }
        raise ValueError(f"未注册的本地 MCP 工具: {tool_name}")


class HermesAgent:
    """AI 数字员工统一对话总入口（全模块打通）。"""

    def __init__(self) -> None:
        self.registry = HermesSessionRegistry()

    async def _has_active_business(self, user_id: int, business_code: str) -> bool:
        redis = get_redis()
        if redis is not None:
            try:
                return bool(
                    await redis.hget(make_key("sess", "active_biz", str(user_id)), business_code)
                )
            except Exception:
                return False
        return business_code in self.registry._mem_sessions.get(user_id, {})

    async def chat(
        self,
        user: UserContext,
        message: str,
        is_confirmed: bool = False,
    ) -> dict[str, Any]:
        """统一入口：自动完成活跃会话续接 / 多意图插话 / 全 8 大业务分发。"""
        msg = message.strip()
        has_supply = await self._has_active_business(user.user_id, "supply")
        # 1.0 若存在待确认的请假草稿，优先处理确认提交 / 取消
        leave_draft = await get_leave_draft(user.user_id)
        if leave_draft is not None:
            if any(k in msg for k in CANCEL_KEYWORDS):
                await clear_leave_draft(user.user_id)
                return {
                    "module": "attendance",
                    "type": "text",
                    "reply": "好的，已为您取消本次请假申请草稿（未写入考勤系统）。",
                    "data": None,
                }
            if is_confirmed or msg.lower() in CONFIRM_KEYWORDS or any(
                    k == msg for k in CONFIRM_KEYWORDS
            ):
                await clear_leave_draft(user.user_id)
                res = await submit_leave_request(
                    user=user,
                    leave_type=leave_draft["leave_type"],
                    start_time=leave_draft["start_time"],
                    end_time=leave_draft["end_time"],
                    duration=leave_draft["duration"],
                    reason=leave_draft["reason"],
                )
                return {
                    "module": "attendance",
                    "intent": BusinessIntent.LEAVE_APPLY.value,
                    "type": "success_card",
                    "reply": (
                        f"已为您正式提交【{res['leave_name']}】申请（单号 #{res['leave_request_id']}，"
                        f"{res['duration']} 天，{res['start_time']} ~ {res['end_time']}），"
                        f"已推送主管（ID:{res['approver_id']}）审批。"
                    ),
                    "data": res,
                }
        # 1. 活跃挂起流程优先处理取消 / 确认
        if has_supply:
            if any(k in msg for k in CANCEL_KEYWORDS):
                await self.registry.close_session(user.user_id, "supply")
                return {
                    "module": "supply",
                    "type": "text",
                    "reply": "好的，已为您取消当前未提交的物资申领草稿。",
                    "data": None,
                }
            if is_confirmed or msg.lower() in CONFIRM_KEYWORDS or any(
                k == msg for k in CONFIRM_KEYWORDS
            ):
                return await self._run_supply_turn(user, msg, is_confirmed=True)
        # 1.5 主管待办审批查询与自然语言审批（如“查待审批”、“同意王俊杰请假”、“驳回请假 #11”）
        if any(
                k in msg
                for k in ("待审批", "待办", "审批", "同意", "批准", "驳回", "准假", "打回")
        ) and not has_supply:
            return await handle_approval_chat(user, msg)

        # 1.6 HR / 管理员自然语言发全员通知或放假通知（允许插话，不受挂起会话阻塞）
        if is_publish_notice_intent(msg):
            return await handle_publish_notice_chat(user, msg)
        if any(
                k in msg
                for k in ("待审批", "待办", "审批", "同意", "批准", "驳回", "准假", "打回")
        ) and not has_supply:
            return await handle_approval_chat(user, msg)
        # 2. 意图识别与 Skills 路由
        decision = await get_skill_router().classify_and_route(msg)

        if has_supply and (
            decision.route_type == "clarification"
            or decision.intent == BusinessIntent.REQUISITION_APPLY.value
        ):
            return await self._run_supply_turn(user, msg, is_confirmed=is_confirmed)

        # 3. 模糊指令澄清拦截
        if decision.route_type == "clarification":
            opts = " / ".join(decision.suggested_options)
            return {
                "module": "router",
                "intent": decision.intent,
                "confidence": decision.confidence,
                "type": "clarification",
                "reply": f"我还不太确定您具体想办哪件事，您可以直接点选或补充说明：[{opts}]",
                "data": {"suggested_options": decision.suggested_options},
            }

        # 4. 全 8 大业务模块精准分发
        intent = decision.intent

        if intent == BusinessIntent.POLICY_QUERY.value:
            return await self._handle_policy_query(user, msg, decision.confidence)

        if intent == BusinessIntent.REQUISITION_APPLY.value:
            return await self._run_supply_turn(user, msg, is_confirmed=is_confirmed)

        if intent == BusinessIntent.REQUISITION_STATUS.value:
            return await self._handle_requisition_status(user, decision.confidence)

        if intent == BusinessIntent.EXPENSE_REIMBURSE.value:
            return await self._handle_expense_query(user, decision.confidence)

        if intent == BusinessIntent.ATTENDANCE_QUERY.value:
            return await self._handle_attendance_query(user, decision.confidence)

        if intent == BusinessIntent.LEAVE_APPLY.value:
            return await self._handle_leave_apply(user, msg, decision.confidence)

        if intent == BusinessIntent.CLOCK_CORRECTION.value:
            return await self._handle_clock_correction(user, msg, decision.confidence)

        if intent == BusinessIntent.LEAD_QUERY.value:
            return await self._handle_lead_query(user, msg, decision.confidence)

        if intent == BusinessIntent.PERFORMANCE_QUERY.value:
            return await self._handle_performance_query(user, msg, decision.confidence)

        if intent in (BusinessIntent.HOLIDAY_QUERY.value, BusinessIntent.HOLIDAY_NOTICE.value):
            return await self._handle_holiday_query(user, decision.confidence)

        return {
            "module": "router",
            "intent": intent,
            "confidence": decision.confidence,
            "type": "text",
            "reply": "暂未匹配到具体处理模块，请换一种说法试试。",
            "data": decision.model_dump(),
        }

    # -------------------- 各业务模块处理方法 --------------------

    async def _handle_policy_query(
        self, user: UserContext, query: str, confidence: float
    ) -> dict[str, Any]:
        rag = RAGService()
        try:
            res = await rag.search_and_answer(query=query, user=user)
            return {
                "module": "knowledge_rag",
                "intent": BusinessIntent.POLICY_QUERY.value,
                "confidence": confidence,
                "type": "rag_answer",
                "reply": res["answer"],
                "data": {
                    "references": res["references"],
                    "is_low_confidence": res["is_low_confidence"],
                    "top_score": res.get("top_score"),
                },
            }
        finally:
            await rag.close()

    async def _run_supply_turn(
        self, user: UserContext, user_input: str, is_confirmed: bool
    ) -> dict[str, Any]:
        dispatcher = LocalMcpDispatcher(user=user, is_confirmed=is_confirmed)
        bridge = HermesConversationBridge(mcp_client=dispatcher, session_registry=self.registry)
        res = await bridge.handle_user_turn(
            user_id=user.user_id,
            business_code="supply",
            user_input=user_input,
        )
        return {
            "module": "supply_langgraph",
            "intent": BusinessIntent.REQUISITION_APPLY.value,
            "type": res["type"],
            "thread_id": res.get("thread_id"),
            "reply": res["content"],
            "data": res.get("card_data"),
        }

    async def _handle_requisition_status(
        self, user: UserContext, confidence: float
    ) -> dict[str, Any]:
        factory = get_session_factory()
        async with factory() as session:
            rows = (
                await session.execute(
                    text(
                        """
                        SELECT id, item_category, item_name, quantity, status, created_at
                        FROM t_requisition
                        WHERE user_id = :uid
                        ORDER BY id DESC
                        LIMIT 5
                        """
                    ),
                    {"uid": user.user_id},
                )
            ).mappings().all()
        items = [
            {
                "requisition_id": int(r["id"]),
                "item_name": r["item_name"],
                "quantity": int(r["quantity"]),
                "status": r["status"],
                "created_at": str(r["created_at"]),
            }
            for r in rows
        ]
        summary = "；".join(
            f"#{i['requisition_id']} {i['item_name']}×{i['quantity']}({i['status']})"
            for i in items
        ) or "暂无申领记录"
        return {
            "module": "supply_status",
            "intent": BusinessIntent.REQUISITION_STATUS.value,
            "confidence": confidence,
            "type": "requisition_list",
            "reply": f"您最近的物资申领记录：{summary}",
            "data": items,
        }

    async def _handle_expense_query(
        self, user: UserContext, confidence: float
    ) -> dict[str, Any]:
        info = await list_my_expenses_and_trips(user)
        trips_str = "；".join(
            f"#{t['trip_id']} {t['destination']}({t['start_date']}~{t['end_date']}, {t['status']})"
            for t in info["trips"]
        ) or "暂无出差记录"
        reply = (
            f"【{user.name} 差旅报销引导】查到您名下的出差行程：{trips_str}；"
            f"历史报销单共 {len(info['expenses'])} 笔。"
            f"请上传发票图片调用 /api/v1/expense/invoice/ocr 与 /api/v1/expense/submit 完成报销提交！"
        )
        return {
            "module": "expense",
            "intent": BusinessIntent.EXPENSE_REIMBURSE.value,
            "confidence": confidence,
            "type": "expense_guide",
            "reply": reply,
            "data": info,
        }

    async def _handle_attendance_query(
        self, user: UserContext, confidence: float
    ) -> dict[str, Any]:
        summary = await query_attendance_and_balance(user)
        bal_str = (
            "、".join(
                f"{b['leave_name']}剩 {b['remaining_days']} 天"
                for b in summary["leave_balances"]
            )
            or "暂无余额记录"
        )
        reply = (
            f"【{user.name} 考勤与假期概览】近期共 {summary['total_records']} 条打卡记录"
            f"（异常 {summary['abnormal_count']} 次）；当前假期余额：{bal_str}。"
        )
        return {
            "module": "attendance",
            "intent": BusinessIntent.ATTENDANCE_QUERY.value,
            "confidence": confidence,
            "type": "attendance_summary",
            "reply": reply,
            "data": summary,
        }

    async def _handle_leave_apply(
            self, user: UserContext, message: str, confidence: float
    ) -> dict[str, Any]:
        parsed = await extract_leave_from_text(message)
        if not parsed.start_time or not parsed.end_time:
            return {
                "module": "attendance",
                "intent": BusinessIntent.LEAVE_APPLY.value,
                "confidence": confidence,
                "type": "text",
                "reply": "请补充具体的请假起止日期（例如：帮我请 2026-12-31 全天年假，家里有事）。",
                "data": None,
            }
        try:
            draft = await prepare_leave_confirm_draft(
                user=user,
                leave_type=parsed.leave_type,
                start_time=parsed.start_time,
                end_time=parsed.end_time,
                duration=parsed.duration,
                reason=parsed.reason,
            )
            rem_tip = f"（当前剩余 {draft['remaining_before']} 天）" if draft["remaining_before"] is not None else ""
            reply = (
                f"已核验余额与时间无冲突，请二次确认以下请假单：\n"
                f"- 假别：{draft['leave_name']}{rem_tip}\n"
                f"- 时间：{draft['start_time']} ~ {draft['end_time']}（共 {draft['duration']} 天）\n"
                f"- 事由：{draft['reason']}\n"
                f"确认无误请点击【确认提交】或回复「确认提交」，回复「取消」不落库。"
            )
            return {
                "module": "attendance",
                "intent": BusinessIntent.LEAVE_APPLY.value,
                "confidence": confidence,
                "type": "interactive_card",
                "reply": reply,
                "data": {
                    "title": "请假申请二次确认卡片",
                    "item_category": draft["leave_name"],
                    "item_name": f"{draft['start_time']} ~ {draft['end_time']}",
                    "quantity": draft["duration"],
                    "specification": draft["reason"],
                },
            }
        except HTTPException as exc:
            return {
                "module": "attendance",
                "intent": BusinessIntent.LEAVE_APPLY.value,
                "confidence": confidence,
                "type": "error",
                "reply": f"⚠️ 请假校验未通过：{exc.detail}",
                "data": {"status_code": exc.status_code},
            }

    async def _handle_clock_correction(
        self, user: UserContext, message: str, confidence: float
    ) -> dict[str, Any]:
        parsed = await extract_clock_correction_from_text(message)
        if not parsed.correction_date:
            return {
                "module": "attendance",
                "intent": BusinessIntent.CLOCK_CORRECTION.value,
                "confidence": confidence,
                "type": "text",
                "reply": "请说明您哪一天忘记打卡以及实际到岗/下班时间（例如：2026-08-25 忘打下班卡，实际 18:30 下班）。",
                "data": None,
            }
        try:
            res = await submit_clock_correction(
                user=user,
                correction_date=parsed.correction_date,
                clock_type=parsed.clock_type,
                actual_time=parsed.actual_time,
                reason=parsed.reason,
            )
            cn_type = "上班卡" if res["clock_type"] == "in" else "下班卡"
            reply = (
                f"已提交 {res['correction_date']} {cn_type}（{res['actual_time']}）补卡申请"
                f"（单号 #{res['correction_id']}），已发送主管审批。"
            )
            return {
                "module": "attendance",
                "intent": BusinessIntent.CLOCK_CORRECTION.value,
                "confidence": confidence,
                "type": "success_card",
                "reply": reply,
                "data": res,
            }
        except HTTPException as exc:
            return {
                "module": "attendance",
                "intent": BusinessIntent.CLOCK_CORRECTION.value,
                "confidence": confidence,
                "type": "error",
                "reply": f"⚠️ 补卡校验未通过：{exc.detail}",
                "data": {"status_code": exc.status_code},
            }

    async def _handle_lead_query(
        self, user: UserContext, message: str, confidence: float
    ) -> dict[str, Any]:
        try:
            if any(k in message for k in ("超期", "逾期", "未跟进", "催办")):
                leads = await scan_overdue_leads(user, overdue_days=7)
                desc = "；".join(
                    f"{l['company_name']}(已超期{l['overdue_days']}天, {l['priority']}级)"
                    for l in leads[:5]
                ) or "太棒了，当前没有超期未跟进的客户线索！"
                return {
                    "module": "sales_crm",
                    "intent": BusinessIntent.LEAD_QUERY.value,
                    "confidence": confidence,
                    "type": "lead_overdue",
                    "reply": f"【超期跟进预警】共 {len(leads)} 条超 7 天未跟进线索：{desc}",
                    "data": leads,
                }
            leads = await query_sales_leads(user)
            desc = "；".join(
                f"{l['company_name']}({l['status']}, 优先级:{l['priority']})"
                for l in leads[:5]
            ) or "暂无负责的客户线索"
            return {
                "module": "sales_crm",
                "intent": BusinessIntent.LEAD_QUERY.value,
                "confidence": confidence,
                "type": "lead_list",
                "reply": f"为您查到 {len(leads)} 条客户线索（按优先级排序）：{desc}",
                "data": leads,
            }
        except HTTPException as exc:
            return {
                "module": "sales_crm",
                "intent": BusinessIntent.LEAD_QUERY.value,
                "confidence": confidence,
                "type": "permission_denied",
                "reply": f"⛔ 权限拦截：{exc.detail}",
                "data": {"status_code": exc.status_code},
            }

    async def _handle_holiday_query(
        self, user: UserContext, confidence: float
    ) -> dict[str, Any]:
        notices = await query_holiday_notices()
        desc = "\n".join(
            f"- {n['holiday_name']}（{n['start_date']} ~ {n['end_date']}）：{n['workday_arrangement']}"
            for n in notices[:5]
        ) or "暂无已发布的节假日通知。"
        return {
            "module": "holiday",
            "intent": BusinessIntent.HOLIDAY_QUERY.value,
            "confidence": confidence,
            "type": "holiday_list",
            "reply": f"【公司已发布节假日放假安排】\n{desc}",
            "data": notices,
        }

    async def _handle_performance_query(
            self, user: UserContext, message: str, confidence: float
    ) -> dict[str, Any]:
        try:
            if any(k in message for k in ("全公司", "公司整体", "所有人绩效", "公司绩效分布")):
                ov = await query_company_overview(user)
                dist_str = " ｜ ".join(f"{k} 级 {v} 人" for k, v in ov["grade_distribution"].items())
                detail_lines = [
                    f"{idx}. **{r['user_name']}**（{r['dept_name']}）— **{r['score']} 分 / {r['grade']} 级**（部门第 {r.get('rank_in_dept') or '-'} 名）"
                    for idx, r in enumerate(ov.get("records") or [], start=1)
                ]
                reply = (
                        f"📊 **全公司 {ov['period']} 绩效总览**\n"
                        f"- 参评人数：**{ov['total_evaluated']} 人** ｜ 全员均分：**{ov['average_score']} 分**\n"
                        f"- 等级分布：{dist_str}\n\n"
                        f"**全员绩效明细（按分数降序）：**\n"
                        + ("\n".join(detail_lines) if detail_lines else "暂无绩效明细记录。")
                )
                return {
                    "module": "performance",
                    "intent": BusinessIntent.PERFORMANCE_QUERY.value,
                    "confidence": confidence,
                    "type": "performance_overview",
                    "reply": reply,
                    "data": ov,
                }

            mentioned_uid = await self._detect_mentioned_other_user(message, user.user_id)
            if mentioned_uid is not None:
                if user.role in {"manager", "hr", "admin"}:
                    team_recs = await query_team_performance(user, target_user_id=mentioned_uid)
                    if not team_recs:
                        return {
                            "module": "performance",
                            "intent": BusinessIntent.PERFORMANCE_QUERY.value,
                            "type": "text",
                            "reply": "未查询到该员工的绩效记录。",
                            "data": [],
                        }
                    r = team_recs[0]
                    return {
                        "module": "performance",
                        "intent": BusinessIntent.PERFORMANCE_QUERY.value,
                        "type": "performance_detail",
                        "reply": (
                            f"📋 **{r['user_name']}（{r['dept_name']}）{r['period']} 绩效详情**\n"
                            f"- 成绩：**{r['score']} 分（{r['grade']} 级）** ｜ 部门排名：第 {r.get('rank_in_dept')} 名\n"
                            f"- 主管评语：{r['reviewer_comment']}"
                        ),
                        "data": team_recs,
                    }
                await query_my_performance(user, target_user_id=mentioned_uid)

            if any(k in message for k in ("团队", "部门", "下属", "手下")):
                team_recs = await query_team_performance(user)
                if not team_recs:
                    return {
                        "module": "performance",
                        "intent": BusinessIntent.PERFORMANCE_QUERY.value,
                        "confidence": confidence,
                        "type": "text",
                        "reply": "暂未查询到您直属团队的绩效记录。",
                        "data": [],
                    }
                avg_team = round(sum(r["score"] for r in team_recs) / len(team_recs), 1)
                lines = [
                    f"{idx}. **{r['user_name']}**（{r['dept_name']}）— **{r['score']} 分 / {r['grade']} 级**（部门第 {r.get('rank_in_dept') or '-'} 名）\n   评语：{r['reviewer_comment']}"
                    for idx, r in enumerate(team_recs, start=1)
                ]
                reply = (
                        f"📊 **直属团队绩效明细（共 {len(team_recs)} 人，团队均分 {avg_team} 分）**\n"
                        + "\n".join(lines)
                )
                return {
                    "module": "performance",
                    "intent": BusinessIntent.PERFORMANCE_QUERY.value,
                    "confidence": confidence,
                    "type": "performance_team",
                    "reply": reply,
                    "data": team_recs,
                }

            my_recs = await query_my_performance(user)
            if not my_recs:
                return {
                    "module": "performance",
                    "intent": BusinessIntent.PERFORMANCE_QUERY.value,
                    "type": "text",
                    "reply": "暂未查询到您的历史绩效考核记录。",
                    "data": [],
                }
            r = my_recs[0]
            return {
                "module": "performance",
                "intent": BusinessIntent.PERFORMANCE_QUERY.value,
                "confidence": confidence,
                "type": "performance_my",
                "reply": (
                    f"📋 **您的 {r['period']} 个人绩效结果**\n"
                    f"- 成绩：**{r['score']} 分（{r['grade']} 级）**\n"
                    f"- 主管评语：「{r['reviewer_comment']}」"
                ),
                "data": my_recs,
            }
        except HTTPException as exc:
            return {
                "module": "performance",
                "intent": BusinessIntent.PERFORMANCE_QUERY.value,
                "confidence": confidence,
                "type": "permission_denied",
                "reply": f"⛔ 权限拦截：{exc.detail}",
                "data": {"status_code": exc.status_code},
            }

    @staticmethod
    async def _detect_mentioned_other_user(message: str, current_user_id: int) -> int | None:
        factory = get_session_factory()
        async with factory() as session:
            rows = (
                await session.execute(
                    text("SELECT user_id, name FROM t_user WHERE user_id != :uid"),
                    {"uid": current_user_id},
                )
            ).fetchall()
        for uid, name in rows:
            clean_name = name.replace(" ", "")
            if clean_name and (name in message or clean_name in message):
                return int(uid)
        return None


_agent_instance: HermesAgent | None = None


def get_hermes_agent() -> HermesAgent:
    global _agent_instance
    if _agent_instance is None:
        _agent_instance = HermesAgent()
    return _agent_instance