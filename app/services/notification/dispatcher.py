"""第 22 步（07i02）· 统一主动通知投递引擎与四大定时巡检扫描器。

核心工程防线：
1. 数据库 Jinja2 模板渲染（t_notification_template），文案与业务代码完全解耦；
2. 细粒度业务幂等键 dedup_key（Redis SET NX 24h），同一单据同一催办档位绝不双发（AT-MS-07）；
3. 单用户单日 20 条防轰炸硬熔断（Redis INCR + 24h TTL），杜绝告警疲劳；
4. 严格区分「投递成功 SENT」与「业务已读签收 READ」（07i02 第 7.1 节避坑规范）；
5. 四大主动巡检：审批超时催办（>3 天）/ 考勤异常提醒 / 商机 7 天未跟进 / 绩效截止催办。
"""

import json
import logging
from datetime import date, datetime, timedelta
from typing import Any

from fastapi import HTTPException
from jinja2 import Template
from sqlalchemy import text

from app.core.database import get_session_factory
from app.core.redis_client import get_redis, make_key
from app.schemas.auth import UserContext

logger = logging.getLogger(__name__)

DAILY_NOTIFY_HARD_LIMIT = 20
DEDUP_TTL_SECONDS = 86400

DEFAULT_TEMPLATES: list[dict[str, Any]] = [
    {
        "scene": "approval_timeout",
        "title_template": "【审批超时催办】{{ biz_name }} #{{ biz_id }} 已停留超过 {{ days }} 天",
        "body_template": "单据类型：{{ biz_name }} #{{ biz_id }}\n详情：{{ summary }}\n请尽快登录工作台或飞书完成审批处理。",
        "cron_expr": "0 9 * * 1-5",
    },
    {
        "scene": "attendance_alert",
        "title_template": "【考勤异常提醒】{{ att_date }} 考勤状态为 {{ att_status }}",
        "body_template": "您好 {{ user_name }}，系统检测到您 {{ att_date }} 的打卡记录异常（{{ att_status }}），如属漏打卡请及时提交补卡申请。",
        "cron_expr": "30 9 * * 1-5",
    },
    {
        "scene": "lead_follow",
        "title_template": "【商机防流失预警】客户「{{ company_name }}」已超 {{ days }} 天未跟进",
        "body_template": "线索 #{{ lead_id }}（{{ company_name }}，当前状态：{{ status }}）上次跟进时间为 {{ last_follow }}，请尽快回访并更新跟进记录！",
        "cron_expr": "0 9 * * 1-5",
    },
    {
        "scene": "review_deadline",
        "title_template": "【绩效考核催办】{{ period }} 季度尚有 {{ pending_count }} 位下属未完成评分",
        "body_template": "主管 {{ manager_name }} 您好，{{ period }} 考核周期临近截止，您部门尚有 {{ pending_count }} 名成员待录入绩效，请尽快完成评分。",
        "cron_expr": "0 10 * * 1-5",
    },
]


async def ensure_default_templates() -> int:
    """幂等初始化 t_notification_template 中的 4 套官方 Jinja2 通知模板。"""
    factory = get_session_factory()
    inserted = 0
    async with factory() as session:
        for tpl in DEFAULT_TEMPLATES:
            res = await session.execute(
                text(
                    """
                    INSERT IGNORE INTO t_notification_template
                        (scene, title_template, body_template, actions, cron_expr, retry_max, is_active)
                    VALUES
                        (:scene, :title, :body, :actions, :cron, 3, 1)
                    """
                ),
                {
                    "scene": tpl["scene"],
                    "title": tpl["title_template"],
                    "body": tpl["body_template"],
                    "actions": json.dumps([{"label": "立即查看", "action_id": "view"}], ensure_ascii=False),
                    "cron": tpl["cron_expr"],
                },
            )
            inserted += res.rowcount or 0
        await session.commit()
    return inserted


class NotificationDispatcher:
    """统一主动通知投递中心（Jinja2 模板渲染 + 细粒度去重 + 单日 20 条硬熔断）。"""

    async def dispatch_notification(
        self,
        scene: str,
        target_user_id: int,
        variables: dict[str, Any],
        *,
        dedup_key: str,
        channel: str = "WORKBENCH",
    ) -> dict[str, Any]:
        if not dedup_key:
            raise ValueError("必须提供业务级 dedup_key 保证投递幂等！")

        redis = get_redis()

        # 1. 细粒度业务幂等防重（同一单据同一档位 24h 内绝不双发）
        if redis is not None:
            dk = make_key("notify", "dedup", dedup_key)
            acquired = await redis.set(dk, "1", nx=True, ex=DEDUP_TTL_SECONDS)
            if not acquired:
                return {"status": "DEDUP_SKIPPED", "dedup_key": dedup_key}

        # 2. 单用户单日 20 条硬熔断防骚扰
        today_str = date.today().isoformat()
        if redis is not None:
            limit_key = make_key("notify", "daily_limit", str(target_user_id), today_str)
            cnt = await redis.incr(limit_key)
            if cnt == 1:
                await redis.expire(limit_key, 86400)
            if cnt > DAILY_NOTIFY_HARD_LIMIT:
                logger.warning(
                    "用户 %s 今日通知已达 %s 条硬上限，触发防轰炸熔断 (dedup=%s)",
                    target_user_id,
                    DAILY_NOTIFY_HARD_LIMIT,
                    dedup_key,
                )
                return {
                    "status": "RATE_LIMITED",
                    "daily_count": int(cnt),
                    "limit": DAILY_NOTIFY_HARD_LIMIT,
                }

        # 3. 从数据库加载激活的 Jinja2 模板并渲染
        await ensure_default_templates()
        factory = get_session_factory()
        async with factory() as session:
            tpl = (
                await session.execute(
                    text(
                        "SELECT title_template, body_template FROM t_notification_template "
                        "WHERE scene = :sc AND is_active = 1 LIMIT 1"
                    ),
                    {"sc": scene},
                )
            ).mappings().first()

            if tpl is None:
                title = f"【系统提醒】{scene}"
                body = json.dumps(variables, ensure_ascii=False)
            else:
                title = Template(tpl["title_template"]).render(**variables)
                body = Template(tpl["body_template"]).render(**variables)

            # 4. 持久化写入 t_notification_log（status='SENT'，等待用户显式签收 READ）
            res = await session.execute(
                text(
                    """
                    INSERT INTO t_notification_log
                        (scene, target_user_id, title, body, channel, status, sent_at)
                    VALUES
                        (:sc, :uid, :title, :body, :ch, 'SENT', NOW())
                    """
                ),
                {
                    "sc": scene[:32],
                    "uid": target_user_id,
                    "title": title[:256],
                    "body": body,
                    "ch": channel[:16],
                },
            )
            log_id = int(res.lastrowid)
            await session.commit()

        return {
            "status": "SENT",
            "notification_id": log_id,
            "target_user_id": target_user_id,
            "title": title,
            "dedup_key": dedup_key,
        }


async def run_all_proactive_scans(period: str = "2025-Q3") -> dict[str, Any]:
    """一键执行 07i02 四大主动巡检扫描（审批超时催办 / 考勤异常 / 商机超期 / 绩效截止）。"""
    await ensure_default_templates()
    dispatcher = NotificationDispatcher()
    factory = get_session_factory()
    today_str = date.today().isoformat()
    now_dt = datetime.now()
    cutoff_3d = now_dt - timedelta(days=3)
    cutoff_7d = now_dt - timedelta(days=7)

    stats = {
        "approval_timeout_sent": 0,
        "approval_timeout_dedup": 0,
        "attendance_alert_sent": 0,
        "lead_follow_sent": 0,
        "review_deadline_sent": 0,
    }

    async with factory() as session:
        # 1. 审批超时催办（物资申领 pending > 3 天 & 报销 submitted > 3 天，同时提醒审批人与申请人）
        overdue_reqs = (
            await session.execute(
                text(
                    """
                    SELECT r.id, r.user_id, u.name AS uname, r.item_name, r.quantity,
                           r.approver_id, r.created_at
                    FROM t_requisition r
                    JOIN t_user u ON r.user_id = u.user_id
                    WHERE r.status = 'pending' AND r.created_at <= :cut
                    """
                ),
                {"cut": cutoff_3d},
            )
        ).mappings().all()

        for r in overdue_reqs:
            days = max((now_dt - r["created_at"]).days, 3)
            summary = f"{r['uname']} 申领 {r['item_name']} × {r['quantity']}"
            for target_uid, role_tag in (
                (int(r["approver_id"] or 2), "approver"),
                (int(r["user_id"]), "applicant"),
            ):
                res = await dispatcher.dispatch_notification(
                    scene="approval_timeout",
                    target_user_id=target_uid,
                    variables={"biz_name": "物资申领", "biz_id": int(r["id"]), "days": days, "summary": summary},
                    dedup_key=f"approval_timeout:req:{r['id']}:{target_uid}:{role_tag}",
                )
                if res["status"] == "SENT":
                    stats["approval_timeout_sent"] += 1
                elif res["status"] == "DEDUP_SKIPPED":
                    stats["approval_timeout_dedup"] += 1

        overdue_exps = (
            await session.execute(
                text(
                    """
                    SELECT e.id, e.user_id, u.name AS uname, e.total_amount,
                           e.approver_id, e.created_at
                    FROM t_expense e
                    JOIN t_user u ON e.user_id = u.user_id
                    WHERE e.status = 'submitted' AND e.created_at <= :cut
                    """
                ),
                {"cut": cutoff_3d},
            )
        ).mappings().all()

        for e in overdue_exps:
            days = max((now_dt - e["created_at"]).days, 3)
            summary = f"{e['uname']} 差旅报销 ¥{float(e['total_amount']):.2f}"
            target_uid = int(e["approver_id"] or 2)
            res = await dispatcher.dispatch_notification(
                scene="approval_timeout",
                target_user_id=target_uid,
                variables={"biz_name": "差旅报销", "biz_id": int(e["id"]), "days": days, "summary": summary},
                dedup_key=f"approval_timeout:exp:{e['id']}:{target_uid}:approver",
            )
            if res["status"] == "SENT":
                stats["approval_timeout_sent"] += 1
            elif res["status"] == "DEDUP_SKIPPED":
                stats["approval_timeout_dedup"] += 1

        # 2. 考勤异常提醒（迟到 / 早退 / 缺卡）
        abn_att = (
            await session.execute(
                text(
                    """
                    SELECT a.id, a.user_id, u.name AS uname, a.date, a.status
                    FROM t_attendance a
                    JOIN t_user u ON a.user_id = u.user_id
                    WHERE a.status IN ('late', 'early_leave', 'absent')
                    ORDER BY a.date DESC LIMIT 10
                    """
                )
            )
        ).mappings().all()
        for a in abn_att:
            res = await dispatcher.dispatch_notification(
                scene="attendance_alert",
                target_user_id=int(a["user_id"]),
                variables={"user_name": a["uname"], "att_date": str(a["date"]), "att_status": a["status"]},
                dedup_key=f"attendance_alert:{a['id']}:{a['user_id']}",
            )
            if res["status"] == "SENT":
                stats["attendance_alert_sent"] += 1

        # 3. 商机 7 天未跟进防流失预警
        overdue_leads = (
            await session.execute(
                text(
                    """
                    SELECT id, company_name, status, assigned_to, last_follow_up
                    FROM t_lead
                    WHERE status NOT IN ('won', 'lost')
                      AND (last_follow_up IS NULL OR last_follow_up <= :cut)
                    """
                ),
                {"cut": cutoff_7d},
            )
        ).mappings().all()
        for ld in overdue_leads:
            days = (now_dt - ld["last_follow_up"]).days if ld["last_follow_up"] else 99
            res = await dispatcher.dispatch_notification(
                scene="lead_follow",
                target_user_id=int(ld["assigned_to"]),
                variables={
                    "lead_id": int(ld["id"]),
                    "company_name": ld["company_name"],
                    "status": ld["status"],
                    "days": days,
                    "last_follow": str(ld["last_follow_up"] or "从未跟进"),
                },
                dedup_key=f"lead_follow:{ld['id']}:{ld['assigned_to']}:{today_str}",
            )
            if res["status"] == "SENT":
                stats["lead_follow_sent"] += 1

        # 4. 绩效考核截止催办（扫描本周期尚有未打分下属的部门主管）
        managers = (
            await session.execute(
                text(
                    """
                    SELECT d.manager_user_id AS mgr_id, m.name AS mgr_name, COUNT(u.user_id) AS cnt
                    FROM t_user u
                    JOIN t_department d ON u.department_id = d.department_id
                    JOIN t_user m ON d.manager_user_id = m.user_id
                    LEFT JOIN t_performance p ON p.user_id = u.user_id AND p.period = :per
                    WHERE u.role = 'employee' AND u.status = 'active' AND p.id IS NULL
                    GROUP BY d.manager_user_id, m.name
                    """
                ),
                {"per": period},
            )
        ).mappings().all()
        for mg in managers:
            res = await dispatcher.dispatch_notification(
                scene="review_deadline",
                target_user_id=int(mg["mgr_id"]),
                variables={
                    "manager_name": mg["mgr_name"],
                    "period": period,
                    "pending_count": int(mg["cnt"]),
                },
                dedup_key=f"review_deadline:{period}:{mg['mgr_id']}:{today_str}",
            )
            if res["status"] == "SENT":
                stats["review_deadline_sent"] += 1

    return stats


async def list_my_notifications(
    user: UserContext, unread_only: bool = False, limit: int = 20
) -> dict[str, Any]:
    """查询个人通知流水（严格区分 SENT 送达与 READ 已读签收）。"""
    factory = get_session_factory()
    where = "WHERE target_user_id = :uid" + (" AND status != 'READ'" if unread_only else "")
    async with factory() as session:
        rows = (
            await session.execute(
                text(
                    f"""
                    SELECT id, scene, title, body, channel, status, created_at, read_at
                    FROM t_notification_log
                    {where}
                    ORDER BY id DESC
                    LIMIT :lim
                    """
                ),
                {"uid": user.user_id, "lim": limit},
            )
        ).mappings().all()

        unread_cnt = (
            await session.execute(
                text(
                    "SELECT COUNT(*) FROM t_notification_log "
                    "WHERE target_user_id = :uid AND status != 'READ'"
                ),
                {"uid": user.user_id},
            )
        ).scalar_one()

    return {
        "total": len(rows),
        "unread_count": int(unread_cnt or 0),
        "notifications": [
            {
                "id": int(r["id"]),
                "scene": r["scene"],
                "title": r["title"],
                "body": r["body"],
                "channel": r["channel"],
                "status": r["status"],
                "is_read": r["status"] == "READ",
                "created_at": str(r["created_at"]),
                "read_at": str(r["read_at"]) if r["read_at"] else None,
            }
            for r in rows
        ],
    }


async def mark_notification_read(user: UserContext, notification_id: int) -> dict[str, Any]:
    """显式业务签收单条通知为 READ（禁止越权签收他人通知）。"""
    factory = get_session_factory()
    async with factory() as session:
        row = (
            await session.execute(
                text("SELECT id, target_user_id, status FROM t_notification_log WHERE id = :nid"),
                {"nid": notification_id},
            )
        ).mappings().first()
        if row is None:
            raise HTTPException(status_code=404, detail=f"通知 #{notification_id} 不存在")
        if int(row["target_user_id"]) != user.user_id and user.role != "admin":
            raise HTTPException(status_code=403, detail="无权签收他人的系统通知！")

        await session.execute(
            text("UPDATE t_notification_log SET status = 'READ', read_at = NOW() WHERE id = :nid"),
            {"nid": notification_id},
        )
        await session.commit()

    return {"notification_id": notification_id, "status": "READ", "is_read": True}