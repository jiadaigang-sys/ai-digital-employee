"""第 15~16 步 · 差旅报销单原子生成、超标特批与进度查询（对应文档 07f02/07f03）。

核心事务与风控：
1. 出差单归属权校验：禁止拿别人的出差单冒名报销；
2. 违规分级处理：
   - 抬头错误 / 重复发票 / 日期越界属于「硬违规」，绝不允许特批绕过；
   - 住宿差标超标属于「可特批项」，员工勾选 accept_override=True 并填报理由后，
     主表置 has_override=1，审批人自动升级至总监级（user_id=1）；
3. 同一 MySQL 事务内原子写入 t_expense + t_expense_item（发票项 + 自动派生免票餐补）+ t_invoice。
"""

import json
import logging
from datetime import datetime
from typing import Any, Optional

from fastapi import HTTPException, status
from sqlalchemy import text

from app.core.database import get_session_factory
from app.core.redis_client import get_redis, make_key
from app.schemas.auth import UserContext
from app.services.expense.rule_engine import ExpenseRuleEngine

logger = logging.getLogger(__name__)

# 硬违规规则名称（不允许通过超标特批绕过）
HARD_BLOCK_RULES = {"企业抬头校验", "开票日期区间", "全局发票防重"}


async def list_my_expenses_and_trips(user: UserContext) -> dict[str, Any]:
    """查询当前员工本人名下的出差申请与报销单列表（严格行级隔离）。"""
    factory = get_session_factory()
    async with factory() as session:
        trips = (
            await session.execute(
                text(
                    """
                    SELECT id, destination, trip_scope, start_date, end_date, purpose, status
                    FROM t_business_trip
                    WHERE user_id = :uid
                    ORDER BY start_date DESC
                    LIMIT 10
                    """
                ),
                {"uid": user.user_id},
            )
        ).mappings().all()

        expenses = (
            await session.execute(
                text(
                    """
                    SELECT id, trip_id, total_amount, has_override, override_reason,
                           status, approver_id, created_at
                    FROM t_expense
                    WHERE user_id = :uid
                    ORDER BY id DESC
                    LIMIT 10
                    """
                ),
                {"uid": user.user_id},
            )
        ).mappings().all()

    return {
        "trips": [
            {
                "trip_id": int(t["id"]),
                "destination": t["destination"],
                "start_date": str(t["start_date"]),
                "end_date": str(t["end_date"]),
                "purpose": t["purpose"],
                "status": t["status"],
            }
            for t in trips
        ],
        "expenses": [
            {
                "expense_id": int(e["id"]),
                "trip_id": int(e["trip_id"]) if e["trip_id"] else None,
                "total_amount": float(e["total_amount"]),
                "has_override": bool(e["has_override"]),
                "override_reason": e["override_reason"],
                "status": e["status"],
                "approver_id": int(e["approver_id"]) if e["approver_id"] else None,
                "created_at": str(e["created_at"]),
            }
            for e in expenses
        ],
    }


async def submit_expense_claim(
    user: UserContext,
    trip_id: int,
    invoice_ocr: dict[str, Any],
    image_url: str = "https://oss.xingyun-tech.com/invoice/uploaded.png",
    accept_override: bool = False,
    override_reason: Optional[str] = None,
) -> dict[str, Any]:
    """执行规则引擎核验并在同一数据库事务内原子落库 t_expense / t_expense_item / t_invoice。"""
    factory = get_session_factory()
    async with factory() as session:
        # 1. 校验出差单存在、已审批且确属当前员工本人
        trip = (
            await session.execute(
                text(
                    """
                    SELECT id, user_id, destination, start_date, end_date, status, approver_id
                    FROM t_business_trip
                    WHERE id = :tid
                    """
                ),
                {"tid": trip_id},
            )
        ).mappings().first()

        if trip is None:
            raise HTTPException(status_code=404, detail=f"出差申请单 #{trip_id} 不存在")
        if int(trip["user_id"]) != user.user_id:
            raise HTTPException(status_code=403, detail="禁止使用他人出差单提交报销！")
        if trip["status"] not in {"approved", "completed"}:
            raise HTTPException(status_code=400, detail="出差申请单尚未审批通过，暂不可报销")

        trip_start = trip["start_date"]
        trip_end = trip["end_date"]
        days = max(1, (trip_end - trip_start).days + 1)
        nights = max(1, (trip_end - trip_start).days)

        # 2. 调用可配置规则引擎执行全量校验
        engine = ExpenseRuleEngine()
        report = await engine.check_invoice_against_trip(
            ocr_data=invoice_ocr,
            destination=trip["destination"],
            trip_start=trip_start,
            trip_end=trip_end,
            nights=nights,
            days=days,
            user_role=user.role,
            position_level=user.position_level,
        )

        # 3. 区分硬违规 vs 可特批超标
        hard_violations = [v for v in report.violations if v.rule_name in HARD_BLOCK_RULES]
        if hard_violations:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="；".join(v.message for v in hard_violations),
            )

        has_override = 0
        if not report.passed:
            if not accept_override or not (override_reason and override_reason.strip()):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=(
                        "差旅标准校验未通过："
                        + "；".join(v.message for v in report.violations)
                        + "。如需特批加签，请设置 accept_override=true 并填写 override_reason。"
                    ),
                )
            has_override = 1

        # 正常单走直属主管审批；超标特批单自动升级审批人至总监级（user_id=1）
        approver_id = 1 if has_override else int(trip["approver_id"] or 2)

        # 4. 原子事务写入三张表：t_expense -> t_expense_item(2条) -> t_invoice
        exp_res = await session.execute(
            text(
                """
                INSERT INTO t_expense
                    (user_id, trip_id, total_amount, has_override, override_reason,
                     status, submitter_id, approver_id)
                VALUES
                    (:uid, :tid, :total, :has_ov, :ov_reason, 'submitted', :uid, :approver_id)
                """
            ),
            {
                "uid": user.user_id,
                "tid": trip_id,
                "total": report.total_reimbursable,
                "has_ov": has_override,
                "ov_reason": override_reason if has_override else None,
                "approver_id": approver_id,
            },
        )
        expense_id = int(exp_res.lastrowid)

        # 明细 1：发票对应费用项（如住宿/交通）
        item1_res = await session.execute(
            text(
                """
                INSERT INTO t_expense_item
                    (expense_id, category, amount, nights, invoice_no, invoice_date, description)
                VALUES
                    (:eid, :cat, :amt, :nights, :inv_no, :inv_date, :desc)
                """
            ),
            {
                "eid": expense_id,
                "cat": report.category,
                "amt": report.invoice_amount,
                "nights": nights if report.category == "住宿" else None,
                "inv_no": invoice_ocr.get("invoice_number"),
                "inv_date": invoice_ocr.get("invoice_date"),
                "desc": invoice_ocr.get("items_description") or f"{trip['destination']}出差{report.category}费",
            },
        )
        expense_item_id = int(item1_res.lastrowid)

        # 明细 2：自动派生免票餐饮包干补贴（invoice_no 为 NULL）
        await session.execute(
            text(
                """
                INSERT INTO t_expense_item
                    (expense_id, category, amount, nights, invoice_no, invoice_date, description)
                VALUES
                    (:eid, '餐饮', :meal, NULL, NULL, NULL, :desc)
                """
            ),
            {
                "eid": expense_id,
                "meal": report.meal_allowance,
                "desc": f"{trip['destination']}出差 {days} 天免票餐饮包干补贴",
            },
        )

        # 存证表：写入 t_invoice（受 uk_inv_code_number 复合唯一索引保护）
        inv_code = invoice_ocr.get("invoice_code") or ""
        inv_num = invoice_ocr.get("invoice_number") or ""
        inv_res = await session.execute(
            text(
                """
                INSERT INTO t_invoice
                    (expense_item_id, invoice_code, invoice_number, image_url,
                     ocr_result_json, verified, verified_by, verified_at)
                VALUES
                    (:item_id, :code, :num, :url, :ocr_json, 1, :uid, :now)
                """
            ),
            {
                "item_id": expense_item_id,
                "code": inv_code,
                "num": inv_num,
                "url": image_url,
                "ocr_json": json.dumps(invoice_ocr, ensure_ascii=False),
                "uid": user.user_id,
                "now": datetime.now(),
            },
        )
        invoice_id = int(inv_res.lastrowid)
        await session.commit()

    # 5. 回填 Redis 24h 防重快速标记
    redis = get_redis()
    if redis is not None and inv_num:
        try:
            await redis.set(make_key("tmp", "invoice_dup", inv_code, inv_num), "1", ex=86400)
        except Exception:
            pass

    return {
        "expense_id": expense_id,
        "expense_no": f"EXP-{expense_id:05d}",
        "trip_id": trip_id,
        "destination": trip["destination"],
        "invoice_id": invoice_id,
        "breakdown": {
            report.category: report.invoice_amount,
            "餐饮补贴(免票)": report.meal_allowance,
        },
        "total_amount": report.total_reimbursable,
        "has_override": bool(has_override),
        "approver_id": approver_id,
        "status": "submitted",
    }