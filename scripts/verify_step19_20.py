"""第 19~20 步安全权限全项验收脚本（对齐文档 10 高风险阻断项 H-01 & SA-PF-01~05）：
1. 普通员工王俊杰查本人绩效 -> 200 OK，且字段级脱敏隐藏 rank_in_dept
2. 越权演练 A：王俊杰尝试查同事(user_id=7)或调 /team -> 100% 返回 403
3. 主管李昊天查直属研发团队 -> 200 OK（含 rank_in_dept）；但跨部门查销售郑晓丽(user_id=9)或调 /overview -> 100% 返回 403
4. HR 黄美丽查全公司大盘 /overview -> 200 OK，返回 10 人数据与 S/A/B 分布矩阵
5. MySQL t_audit_log 审计核验：确认本次 4 次越权攻击全部留痕 result='DENIED'
"""

import asyncio
import sys

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

from fastapi.testclient import TestClient
from sqlalchemy import text

from app.core.database import get_session_factory
from app.main import create_app


async def _count_denied_logs() -> int:
    factory = get_session_factory()
    async with factory() as session:
        res = await session.execute(
            text("SELECT COUNT(*) FROM t_audit_log WHERE result = 'DENIED'")
        )
        return int(res.scalar_one())


def main() -> None:
    emp_headers = {"X-User-Id": "ou_wangjunjie_003"}   # 普通员工 王俊杰 (user_id=3, 后端开发组)
    mgr_headers = {"X-User-Id": "ou_lihaotian_002"}    # 部门主管 李昊天 (user_id=2, 管技术部/后端/前端)
    hr_headers = {"X-User-Id": "ou_huangmeili_010"}    # HR 负责人 黄美丽 (user_id=10)

    with TestClient(create_app()) as client:
        before_denied = client.portal.call(_count_denied_logs)

        print("=== [1/5] 普通员工查本人绩效 + 字段级脱敏 ===")
        r1 = client.get("/api/v1/performance/my", headers=emp_headers)
        assert r1.status_code == 200, r1.text
        recs1 = r1.json()["data"]
        assert len(recs1) == 1 and recs1[0]["score"] == 92 and recs1[0]["grade"] == "S"
        assert "rank_in_dept" not in recs1[0], "普通员工视角必须脱敏隐藏 rank_in_dept！"
        print(f"[OK] 王俊杰本人绩效: {recs1[0]['period']} {recs1[0]['score']}分 ({recs1[0]['grade']}级)，已隐藏部门排名")

        print("\n=== [2/5] 越权演练 A：普通员工偷看同事 / 团队绩效 ===")
        r2a = client.get("/api/v1/performance/my?user_id=7", headers=emp_headers)
        r2b = client.get("/api/v1/performance/team", headers=emp_headers)
        assert r2a.status_code == 403 and r2b.status_code == 403
        print(f"[OK] 查同事拦截: HTTP {r2a.status_code} | 查团队拦截: HTTP {r2b.status_code}")

        print("\n=== [3/5] 部门主管查直属团队 + 跨部门越权拦截 ===")
        r3_ok = client.get("/api/v1/performance/team", headers=mgr_headers)
        assert r3_ok.status_code == 200, r3_ok.text
        team = r3_ok.json()["data"]
        team_names = [m["user_name"] for m in team]
        assert len(team) >= 4 and "rank_in_dept" in team[0]
        assert "郑晓丽" not in team_names, "主管绝不能看到销售部成员！"
        print(f"[OK] 李昊天直属研发团队共 {len(team)} 人: {team_names}")

        r3_cross = client.get("/api/v1/performance/team?user_id=9", headers=mgr_headers)
        r3_all = client.get("/api/v1/performance/overview", headers=mgr_headers)
        assert r3_cross.status_code == 403 and r3_all.status_code == 403
        print(f"[OK] 跨部门查销售拦截: HTTP {r3_cross.status_code} | 查全公司拦截: HTTP {r3_all.status_code}")

        print("\n=== [4/5] HR 查全公司绩效分布大盘 ===")
        r4 = client.get("/api/v1/performance/overview", headers=hr_headers)
        assert r4.status_code == 200, r4.text
        ov = r4.json()["data"]
        assert ov["total_evaluated"] == 10
        print(
            f"[OK] 全公司共 {ov['total_evaluated']} 人参评 | 平均分 {ov['average_score']} "
            f"| 等级分布 {ov['grade_distribution']}"
        )

        print("\n=== [5/5] MySQL t_audit_log 安全审计留痕验证 ===")
        after_denied = client.portal.call(_count_denied_logs)
        assert after_denied == before_denied + 4, f"预期新增 4 条 DENIED 日志，实际 {after_denied - before_denied}"
        print(f"[OK] 4 次越权拦截已 100% 写入 MySQL t_audit_log (累计 DENIED 记录: {after_denied} 条)！")

    print("\n==========================================")
    print("🏆 第 5 关（三层行级权限防火墙 + 越权审计）全部验收通过！")
    print("==========================================")


if __name__ == "__main__":
    main()
