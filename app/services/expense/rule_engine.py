"""第 15 步 + 补全包 4 · 可配置差旅报销规则引擎（对应文档 07f02 / 07i01 / FT-EX-04）。

核心能力：
1. 差标金额全部来自 MySQL t_expense_rule + Redis 缓存，支持按消费日期回溯历史版本；
2. 住宿费按「总金额 ÷ 入住晚数」折算单晚均价，按城市分档(tier1/tier2)与职级比对；
3. 交通座次/舱位校验（FT-EX-04）：普通员工/经理乘坐高铁一等座/商务座或头等舱自动拦截；
4. 餐饮补贴按规则表（200 元/天）自动免票派生；
5. 基于 (invoice_code, invoice_number) 做 Redis + MySQL 双层全局发票防重。
"""

import json
import logging
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Optional

from sqlalchemy import text

from app.core.database import get_session_factory
from app.core.redis_client import get_redis, make_key

logger = logging.getLogger(__name__)

COMPANY_LEGAL_NAME = "星云科技有限公司"
TIER1_CITIES = ("北京", "上海", "广州", "深圳")
RULE_CACHE_TTL_SECONDS = 60
PREMIUM_TRANSPORT_KEYWORDS = ("一等座", "商务座", "特等座", "头等舱", "公务舱", "商务舱")


@dataclass
class RuleViolation:
    rule_name: str
    severity: str  # "block" 阻断 | "warn" 警告
    message: str
    suggestion: str = ""


@dataclass
class ExpenseCheckReport:
    passed: bool
    category: str
    invoice_amount: float
    meal_allowance: float
    total_reimbursable: float
    violations: list[RuleViolation] = field(default_factory=list)


class ExpenseRuleEngine:
    """企业差旅报销规则引擎。"""

    async def load_active_rules(self, target_date: Optional[date] = None) -> list[dict[str, Any]]:
        """优先从 Redis 读取当前生效规则；若指定历史日期则直查 MySQL 回溯历史版本。"""
        query_date = target_date or date.today()
        use_cache = target_date is None
        cache_key = make_key("rule", "expense")
        redis = get_redis()
        if use_cache and redis is not None:
            try:
                cached = await redis.get(cache_key)
                if cached:
                    return json.loads(cached)
            except Exception:
                pass

        factory = get_session_factory()
        async with factory() as session:
            status_clause = "status = 'active'" if use_cache else "status IN ('active', 'inactive')"
            rows = await session.execute(
                text(
                    f"""
                    SELECT id, rule_category, city_tier, position_level,
                           expense_type, max_amount, version
                    FROM t_expense_rule
                    WHERE {status_clause}
                      AND effective_date <= :qdate
                      AND (expiry_date IS NULL OR expiry_date >= :qdate)
                    ORDER BY id DESC
                    """
                ),
                {"qdate": query_date},
            )
            rules = [
                {
                    "id": int(r[0]),
                    "rule_category": r[1],
                    "city_tier": r[2],
                    "position_level": r[3],
                    "expense_type": r[4],
                    "max_amount": float(r[5]),
                    "version": r[6],
                }
                for r in rows.fetchall()
            ]

        if use_cache and redis is not None and rules:
            try:
                await redis.set(
                    cache_key, json.dumps(rules, ensure_ascii=False), ex=RULE_CACHE_TTL_SECONDS
                )
            except Exception:
                pass
        return rules

    async def is_duplicate_invoice(self, invoice_code: Optional[str], invoice_number: Optional[str]) -> bool:
        """全局发票防重：先查 Redis 快照，再查 MySQL t_invoice（底层唯一索引兜底）。"""
        if not invoice_number:
            return False
        code = invoice_code or ""
        dup_key = make_key("tmp", "invoice_dup", code, invoice_number)
        redis = get_redis()
        if redis is not None:
            try:
                if await redis.exists(dup_key):
                    return True
            except Exception:
                pass

        factory = get_session_factory()
        async with factory() as session:
            res = await session.execute(
                text(
                    "SELECT id FROM t_invoice "
                    "WHERE invoice_code = :code AND invoice_number = :num LIMIT 1"
                ),
                {"code": code, "num": invoice_number},
            )
            exists = res.scalar_one_or_none() is not None

        if exists and redis is not None:
            try:
                await redis.set(dup_key, "1", ex=86400)
            except Exception:
                pass
        return exists

    @staticmethod
    def _classify_category(desc: str) -> str:
        if any(w in desc for w in ("住宿", "客房", "酒店", "房费")):
            return "住宿"
        if any(w in desc for w in ("高铁", "铁路", "火车", "机票", "航空", "出租车", "打车", "一等座", "二等座", "商务座", "头等舱")):
            return "交通"
        return "其他"

    @staticmethod
    def _map_role_to_rule_level(role: str, position_level: Optional[str]) -> str:
        if position_level and position_level.upper().startswith("M3"):
            return "director"
        if role in {"manager", "admin"}:
            return "manager"
        return "employee"

    async def check_invoice_against_trip(
        self,
        ocr_data: dict[str, Any],
        destination: str,
        trip_start: date,
        trip_end: date,
        nights: int,
        days: int,
        user_role: str = "employee",
        position_level: Optional[str] = "P6",
    ) -> ExpenseCheckReport:
        """按 6 道规则全量核验单张发票，并自动派生免票餐饮补贴。"""
        rules = await self.load_active_rules()
        violations: list[RuleViolation] = []

        # 1. 购买方抬头比对
        buyer_name = (ocr_data.get("buyer_name") or "").strip()
        if buyer_name and buyer_name != COMPANY_LEGAL_NAME:
            violations.append(
                RuleViolation(
                    rule_name="企业抬头校验",
                    severity="block",
                    message=f"发票抬头「{buyer_name}」与公司全称「{COMPANY_LEGAL_NAME}」不一致",
                    suggestion="请联系开票方重开正确抬头的发票",
                )
            )

        # 2. 开票日期区间校验（允许出差起止前后宽限 1 天）
        inv_date_str = ocr_data.get("invoice_date")
        if inv_date_str:
            try:
                inv_date = datetime.strptime(inv_date_str, "%Y-%m-%d").date()
                if not (trip_start - timedelta(days=1) <= inv_date <= trip_end + timedelta(days=1)):
                    violations.append(
                        RuleViolation(
                            rule_name="开票日期区间",
                            severity="block",
                            message=f"开票日期 {inv_date_str} 不在本次出差区间 ({trip_start}~{trip_end}) ±1 天内",
                            suggestion="请核对是否误传了其他行程的发票",
                        )
                    )
            except ValueError:
                violations.append(
                    RuleViolation(rule_name="日期格式", severity="warn", message=f"日期格式异常: {inv_date_str}")
                )

        # 3. 全局发票防重（拦截二次报销）
        code = ocr_data.get("invoice_code")
        number = ocr_data.get("invoice_number")
        if await self.is_duplicate_invoice(code, number):
            violations.append(
                RuleViolation(
                    rule_name="全局发票防重",
                    severity="block",
                    message=f"发票（代码:{code} / 号码:{number}）已报销过，严禁重复提交！",
                    suggestion="请移除重复发票",
                )
            )

        # 4. 住宿单晚均摊折算 & 动态限额校验
        amount = float(ocr_data.get("total_amount") or 0.0)
        desc = f"{ocr_data.get('items_description') or ''} {ocr_data.get('seller_name') or ''} {ocr_data.get('seat_class') or ''}"
        category = self._classify_category(desc)
        city_tier = "tier1" if any(c in destination for c in TIER1_CITIES) else "tier2"
        rule_level = self._map_role_to_rule_level(user_role, position_level)

        if category == "住宿":
            per_night = amount / max(nights, 1)
            matched = [
                r
                for r in rules
                if r["rule_category"] == "住宿"
                and r["city_tier"] == city_tier
                and r["position_level"] in (rule_level, "all")
            ]
            if matched:
                limit = matched[0]["max_amount"]
                if per_night > limit:
                    over = per_night - limit
                    violations.append(
                        RuleViolation(
                            rule_name="住宿差标限额",
                            severity="block",
                            message=(
                                f"{destination}({city_tier}) 住宿标准为 ≤{limit:.0f} 元/晚，"
                                f"当前共住 {nights} 晚均价 {per_night:.2f} 元/晚，每晚超标 {over:.2f} 元"
                            ),
                            suggestion="超标部分可自费扣减，或补充说明走主管特批加签通道",
                        )
                    )

        # 5. 交通座次/舱位标准校验（FT-EX-04：员工/经理仅限高铁二等座、飞机经济舱）
        if category == "交通" and rule_level != "director":
            hit_seat = next((kw for kw in PREMIUM_TRANSPORT_KEYWORDS if kw in desc), None)
            if hit_seat:
                violations.append(
                    RuleViolation(
                        rule_name="交通座次标准",
                        severity="block",
                        message=f"检测到超标交通舱位/座次【{hit_seat}】，当前职级标准应为高铁二等座或飞机经济舱！",
                        suggestion="请按标准差额自费，或补充说明走总监特批通道",
                    )
                )

        # 6. 按规则表自动派生免票餐饮包干补贴（200 元/天）
        meal_rules = [r for r in rules if r["rule_category"] == "餐饮"]
        daily_meal = meal_rules[0]["max_amount"] if meal_rules else 200.0
        meal_allowance = round(daily_meal * max(days, 1), 2)

        passed = not any(v.severity == "block" for v in violations)
        return ExpenseCheckReport(
            passed=passed,
            category=category,
            invoice_amount=round(amount, 2),
            meal_allowance=meal_allowance,
            total_reimbursable=round(amount + meal_allowance, 2),
            violations=violations,
        )