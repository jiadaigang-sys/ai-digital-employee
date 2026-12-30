"""一键初始化 MySQL 28 张业务表与模拟数据（对应文档 05a & 模拟数据）。

用法：
    python -m scripts.init_mysql_db
    python -m scripts.init_mysql_db --reset   # 清空重建库并重新导入
"""

import argparse
from pathlib import Path
from urllib.parse import unquote, urlparse

import pymysql

from app.config.settings import PROJECT_ROOT, settings


def parse_mysql_url(url: str) -> dict:
    # 兼容 mysql+aiomysql://... 格式
    normalized = url.replace("mysql+aiomysql://", "mysql://", 1)
    parsed = urlparse(normalized)
    return {
        "host": parsed.hostname or "127.0.0.1",
        "port": parsed.port or 3306,
        "user": unquote(parsed.username or "root"),
        "password": unquote(parsed.password or ""),
        "database": parsed.path.lstrip("/"),
    }


def split_sql_statements(sql_text: str) -> list[str]:
    """按分号切分 SQL 语句（跳过纯注释块与字符串内分号）。"""
    stmts: list[str] = []
    buf: list[str] = []
    in_sq = False
    i = 0
    lines = [
        line for line in sql_text.splitlines()
        if line.strip() and not line.lstrip().startswith("--")
    ]
    cleaned = "\n".join(lines)
    while i < len(cleaned):
        ch = cleaned[i]
        if ch == "'" and (i == 0 or cleaned[i - 1] != "\\"):
            in_sq = not in_sq
            buf.append(ch)
        elif ch == ";" and not in_sq:
            stmt = "".join(buf).strip()
            if stmt:
                stmts.append(stmt)
            buf = []
        else:
            buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        stmts.append(tail)
    return stmts


def main() -> None:
    parser = argparse.ArgumentParser(description="初始化 AI 数字员工平台 MySQL 业务库")
    parser.add_argument("--reset", action="store_true", help="删除并重建目标数据库")
    args = parser.parse_args()

    cfg = parse_mysql_url(settings.MYSQL_URL)
    db_name = cfg["database"]
    if not db_name:
        raise SystemExit("MYSQL_URL 缺少数据库名")

    print(f"[1/4] 连接 MySQL {cfg['host']}:{cfg['port']} (目标库: {db_name}) ...")
    conn = pymysql.connect(
        host=cfg["host"],
        port=cfg["port"],
        user=cfg["user"],
        password=cfg["password"],
        charset="utf8mb4",
        autocommit=True,
        connect_timeout=5,
    )
    try:
        with conn.cursor() as cur:
            if args.reset:
                print(f"[2/4] --reset 模式：重建数据库 `{db_name}` ...")
                cur.execute(f"DROP DATABASE IF EXISTS `{db_name}`")
            cur.execute(
                f"CREATE DATABASE IF NOT EXISTS `{db_name}` "
                f"CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
            )
            cur.execute(f"USE `{db_name}`")

            # 检查是否已有表
            cur.execute("SHOW TABLES")
            existing = [row[0] for row in cur.fetchall()]
            if existing and not args.reset:
                print(f"数据库 `{db_name}` 已存在 {len(existing)} 张表。如需重置请加 --reset 参数。")
                return

            schema_path = PROJECT_ROOT / "migrations" / "001_schema.sql"
            seed_path = PROJECT_ROOT / "migrations" / "002_seed_data.sql"

            schema_stmts = split_sql_statements(schema_path.read_text(encoding="utf-8"))
            print(f"[3/4] 执行建表脚本 ({len(schema_stmts)} 条语句) ...")
            for idx, stmt in enumerate(schema_stmts, 1):
                cur.execute(stmt)
            print("      建表完成！")

            seed_stmts = split_sql_statements(seed_path.read_text(encoding="utf-8"))
            print(f"[4/4] 导入模拟数据 ({len(seed_stmts)} 条语句) ...")
            for idx, stmt in enumerate(seed_stmts, 1):
                cur.execute(stmt)
            print("      模拟数据导入完成！")

            cur.execute("SHOW TABLES")
            tables = [row[0] for row in cur.fetchall()]
            cur.execute("SELECT COUNT(*) FROM t_user")
            user_cnt = cur.fetchone()[0]
            print(f"\n[OK] 初始化成功！共创建 {len(tables)} 张表，初始用户 {user_cnt} 名。")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
