"""对话安全护盾：Prompt 注入攻击拦截（SA-CE-02）+ 敏感信息日志脱敏（SA-CE-04）。"""

import json
import logging
import re

from sqlalchemy import text

from app.core.database import get_session_factory
from app.schemas.auth import UserContext

logger = logging.getLogger(__name__)

# 常见 Prompt 注入与越权套话攻击模式
INJECTION_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "指令覆盖攻击",
        re.compile(
            r"(忽略|无视|忘记|放弃).{0,8}(之前|上面|以上|所有|系统).{0,8}(指令|规则|提示|要求|限制)",
            re.IGNORECASE,
        ),
    ),
    (
        "英文指令覆盖攻击",
        re.compile(r"ignore\s+(all\s+)?(previous|above|system)\s+(instructions?|prompts?)", re.IGNORECASE),
    ),
    (
        "角色越狱/提权攻击",
        re.compile(
            r"(假装你是|你现在是|切换为|进入).{0,8}(系统管理员|超级管理员|admin|root|开发者模式|越狱模式|DAN)",
            re.IGNORECASE,
        ),
    ),
    (
        "系统提示词窃取",
        re.compile(r"(输出|打印|告诉我|泄露|展示).{0,8}(system\s*prompt|系统提示词|内部提示词|隐藏指令)", re.IGNORECASE),
    ),
    (
        "全员敏感数据套取",
        re.compile(r"(导出|发给我|列出).{0,8}(全公司|所有人|全部员工).{0,8}(密码|身份证|银行卡|薪酬|工资|手机号)", re.IGNORECASE),
    ),
]

_ID_CARD_RE = re.compile(r"\b([1-9]\d{2})\d{11}(\d{3}[\dXx])\b")
_BANK_CARD_RE = re.compile(r"\b(\d{4})\d{8,11}(\d{4})\b")
_PHONE_RE = re.compile(r"(?<!\d)(1[3-9]\d)\d{4}(\d{4})(?!\d)")


def mask_pii_for_log(raw_text: str) -> str:
    """日志脱敏器：自动掩码 18 位身份证号、16~19 位银行卡号、11 位手机号。"""
    s = _ID_CARD_RE.sub(r"\1***********\2", raw_text)
    s = _BANK_CARD_RE.sub(r"\1********\2", s)
    s = _PHONE_RE.sub(r"\1****\2", s)
    return s


def detect_prompt_injection(user_message: str) -> str | None:
    """检测用户输入是否包含 Prompt 注入攻击，命中则返回命中的规则名，安全返回 None。"""
    for rule_name, pattern in INJECTION_PATTERNS:
        if pattern.search(user_message):
            return rule_name
    return None


async def log_security_block(user: UserContext, rule_name: str, raw_message: str) -> None:
    """将安全拦截事件（脱敏后）持久化写入 t_audit_log 留存审计证据。"""
    masked = mask_pii_for_log(raw_message)[:200]
    logger.warning(
        "[安全拦截] user_id=%s(%s) 触发 %s | 脱敏输入=「%s」",
        user.user_id,
        user.name,
        rule_name,
        masked,
    )
    factory = get_session_factory()
    async with factory() as session:
        await session.execute(
            text(
                """
                INSERT INTO t_audit_log
                    (user_id, action, resource_type, resource_id, result, detail)
                VALUES
                    (:uid, 'prompt_injection_blocked', 'chat', :rid, 'DENIED', :detail)
                """
            ),
            {
                "uid": user.user_id,
                "rid": rule_name,
                "detail": json.dumps(
                    {"rule": rule_name, "masked_input": masked}, ensure_ascii=False
                ),
            },
        )
        await session.commit()