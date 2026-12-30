"""一键初始化 PostgreSQL 检查点库（对应文档 07a01）。

功能：
1. 若目标数据库（如 ai_digital_employee_ckpt）尚不存在，自动连接到默认库 postgres 并创建；
2. 验证连接可用性，方便后续 FastAPI Lifespan 执行 AsyncPostgresSaver.setup() 自动建 3 张检查点表。

用法：
    python -m scripts.init_postgres_db
    python -m scripts.init_postgres_db --port 55432
"""

import argparse
from urllib.parse import unquote, urlparse

import psycopg
from psycopg import sql

from app.config.settings import settings


def main() -> None:
    parser = argparse.ArgumentParser(description="初始化 PostgreSQL Checkpointer 数据库")
    parser.add_argument("--port", type=int, default=None, help="临时覆盖端口进行连接测试")
    args = parser.parse_args()

    u = urlparse(settings.POSTGRES_CHECKPOINT_URL)
    host = u.hostname or "127.0.0.1"
    port = args.port or u.port or 5432
    user = unquote(u.username or "postgres")
    password = unquote(u.password or "")
    target_db = u.path.lstrip("/") or "ai_digital_employee_ckpt"

    print(f"[1/2] 连接 PostgreSQL {host}:{port} (user={user}, 目标库={target_db}) ...")
    with psycopg.connect(
        host=host,
        port=port,
        user=user,
        password=password,
        dbname="postgres",
        autocommit=True,
        connect_timeout=5,
    ) as conn:
        cur = conn.execute(
            "SELECT datname FROM pg_database WHERE datistemplate = false ORDER BY datname"
        )
        dbs = [row[0] for row in cur.fetchall()]
        if target_db in dbs:
            print(f"[2/2] 目标库 `{target_db}` 已存在。")
        else:
            conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(target_db)))
            print(f"[2/2] 已自动创建目标库 `{target_db}`！")

    print(f"[OK] PostgreSQL ({host}:{port}/{target_db}) 连接与初始化就绪！")


if __name__ == "__main__":
    main()
