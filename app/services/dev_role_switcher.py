"""开发演示专用：支持在飞书聊天窗口秒切全公司任意 15 位员工/角色，并自动弹出未读审批通知！

支持指令（仅当 APP_ENV=development 时生效）：
- /切角色 员工 | 主管 | HR | 销售 | 财务 | 管理员
- /切角色 <任意员工姓名或工号>（例如：/切角色 徐晶晶、/切角色 孙志强、/切角色 何建国、/切角色 周文静、/切角色 12）
- /通知（手动查收当前账号未读通知）
- /我是谁（查看当前绑定身份）
"""

from typing import Any

from sqlalchemy import text

from app.config.settings import settings
from app.core.auth import invalidate_user_cache, resolve_user_from_open_id
from app.core.database import get_session_factory
from app.core.redis_client import get_redis, make_key
from app.services.approval.approval_service import pop_unread_notifications

# 15 位预置员工的原始测试 open_id（切换离开时自动精准复原，防唯一键冲突）
ORIG_OPEN_IDS: dict[int, str] = {
    1: "ou_zhangmingyuan_001",
    2: "ou_lihaotian_002",
    3: "ou_wangjunjie_003",
    4: "ou_chenyuting_004",
    5: "ou_zhaoxinyi_005",
    6: "ou_sunzhiqiang_006",
    7: "ou_zhouwenjing_007",
    8: "ou_wuguoqiang_008",
    9: "ou_zhengxiaoli_009",
    10: "ou_huangmeili_010",
    11: "ou_linzhihao_011",
    12: "ou_xujingjing_012",
    13: "ou_machao_013",
    14: "ou_gaoyangyang_014",
    15: "ou_hejianguo_015",
}

ROLE_SHORTCUT_UID: dict[str, int] = {
    "employee": 3, "员工": 3, "普通员工": 3,
    "manager": 2, "主管": 2, "部门主管": 2, "研发主管": 2,
    "hr": 10, "人事": 10,
    "sales": 9, "销售": 9,
    "finance": 12, "财务": 12, "财务主管": 12,
    "admin": 1, "管理员": 1,
}

HELP_TEXT = (
    "当前处于开发演示模式，可在飞书直接发送以下指令秒切全公司任意 15 位员工：\n"
    "- 快捷角色：`/切角色 员工` / `主管` / `HR` / `销售` / `财务` / `管理员`\n"
    "- 指定任意人名：`/切角色 徐晶晶` / `孙志强` / `吴国强` / `赵心怡` / `周文静` / `何建国` / `林志豪` / `陈雨婷` 等\n"
    "- 辅助指令：`/通知`（查收未读通知）、`/我是谁`（查当前绑定身份）"
)


def _format_unread_section(unread: list[dict[str, Any]]) -> str:
    if not unread:
        return ""
    blocks = []
    for n in unread:
        body_one_line = (n.get("body") or "").replace("\n", " ｜ ")
        blocks.append(f"- **{n['title']}**\n  {body_one_line}")
    return f"\n\n---\n🔔 **您有 {len(unread)} 条新的审批/系统通知（已自动签收）：**\n" + "\n".join(blocks)


async def maybe_handle_dev_role_command(
    open_id: str, message: str
) -> dict[str, Any] | None:
    """若为开发期角色切换/查通知指令则处理并返回卡片载荷，否则返回 None 交由正常业务处理。"""
    if settings.APP_ENV.lower() != "development":
        return None

    msg = message.strip()
    if msg in ("/我是谁", "/whoami", "/角色"):
        user = await resolve_user_from_open_id(open_id)
        return {
            "module": "dev_role_switcher",
            "type": "text",
            "reply": (
                f"当前绑定身份：**{user.name}**（角色：`{user.role}`，部门 ID：`{user.department_id}`，"
                f"工号：`{user.user_id}`）\n\n{HELP_TEXT}"
            ),
        }

    if msg in ("/通知", "/消息", "/unread"):
        user = await resolve_user_from_open_id(open_id)
        unread = await pop_unread_notifications(user)
        if not unread:
            return {
                "module": "notification_center",
                "type": "text",
                "reply": f"{user.name}，当前没有新的未读系统通知。",
            }
        has_reject = any("驳回" in (n.get("title") or "") for n in unread)
        return {
            "module": "notification_center",
            "type": "permission_denied" if has_reject else "success_card",
            "reply": f"【{user.name} 消息通知中心】" + _format_unread_section(unread),
        }

    prefixes = ("/切角色", "/切换角色", "/切换", "/role")
    matched_prefix = next((p for p in prefixes if msg.lower().startswith(p)), None)
    if matched_prefix is None:
        return None

    raw_arg = msg[len(matched_prefix) :].strip()
    clean_arg = raw_arg.replace(" ", "")
    if not clean_arg:
        return {"module": "dev_role_switcher", "type": "text", "reply": HELP_TEXT}

    factory = get_session_factory()
    async with factory() as session:
        # 1. 解析目标员工：优先快捷别名 -> 工号数字 -> 数据库任意员工姓名（兼容“马 超”）
        target_uid = ROLE_SHORTCUT_UID.get(clean_arg.lower())
        if target_uid is None and clean_arg.isdigit():
            target_uid = int(clean_arg)

        if target_uid is not None:
            target_row = (
                await session.execute(
                    text(
                        """
                        SELECT u.user_id, u.name, u.role, d.name AS dept_name
                        FROM t_user u
                        LEFT JOIN t_department d ON u.department_id = d.department_id
                        WHERE u.user_id = :uid AND u.status = 'active'
                        """
                    ),
                    {"uid": target_uid},
                )
            ).mappings().first()
        else:
            target_row = (
                await session.execute(
                    text(
                        """
                        SELECT u.user_id, u.name, u.role, d.name AS dept_name
                        FROM t_user u
                        LEFT JOIN t_department d ON u.department_id = d.department_id
                        WHERE REPLACE(u.name, ' ', '') = :cname AND u.status = 'active'
                        LIMIT 1
                        """
                    ),
                    {"cname": clean_arg},
                )
            ).mappings().first()

        if target_row is None:
            return {
                "module": "dev_role_switcher",
                "type": "text",
                "reply": f"未找到名为或角色为「{raw_arg}」的在职员工。\n\n{HELP_TEXT}",
            }

        target_uid = int(target_row["user_id"])
        target_desc = f"{target_row['name']}（角色：{target_row['role']} · {target_row['dept_name'] or '公司'} · 工号#{target_uid}）"

        # 2. 安全切换 MySQL t_user.feishu_open_id（先清理可能残留的撞名临时行，再切换）
        holder = (
            await session.execute(
                text("SELECT user_id FROM t_user WHERE feishu_open_id = :oid"),
                {"oid": open_id},
            )
        ).first()
        if holder is not None:
            holder_uid = int(holder[0])
            if holder_uid != target_uid:
                restored_oid = ORIG_OPEN_IDS.get(holder_uid, f"ou_archived_{holder_uid}")
                # 若原 open_id 被某个临时自动建档小号占用了，先给小号改名避让
                await session.execute(
                    text(
                        "UPDATE t_user SET feishu_open_id = CONCAT('ou_tmp_', user_id) "
                        "WHERE feishu_open_id = :roid AND user_id != :huid"
                    ),
                    {"roid": restored_oid, "huid": holder_uid},
                )
                await session.execute(
                    text("UPDATE t_user SET feishu_open_id = :roid WHERE user_id = :uid"),
                    {"roid": restored_oid, "uid": holder_uid},
                )
                await session.execute(
                    text("UPDATE t_user SET feishu_open_id = :oid WHERE user_id = :uid"),
                    {"oid": open_id, "uid": target_uid},
                )
        else:
            await session.execute(
                text("UPDATE t_user SET feishu_open_id = :oid WHERE user_id = :uid"),
                {"oid": open_id, "uid": target_uid},
            )
        await session.commit()

    # 3. 秒级淘汰 Redis 角色缓存 & 清理挂起会话
    await invalidate_user_cache(open_id)
    redis = get_redis()
    if redis is not None:
        await redis.delete(make_key("sess", "active_biz", str(target_uid)))

    # 4. 自动拉取新绑定员工的未读通知并一并弹出！
    new_user = await resolve_user_from_open_id(open_id)
    unread = await pop_unread_notifications(new_user)
    notif_section = _format_unread_section(unread)
    has_reject = any("驳回" in (n.get("title") or "") for n in unread)

    return {
        "module": "dev_role_switcher",
        "type": "permission_denied" if has_reject else "success_card",
        "reply": (
            f"✅ 身份切换成功！\n"
            f"当前飞书已绑定为：**{target_desc}**\n"
            f"Redis 身份缓存已秒级刷新，现在直接发消息即可体验该员工权限！"
            f"{notif_section}"
        ),
    }