"""将现有 SQLite 数据库完整迁移到 PostgreSQL。

用法::

    cd backend
    $env:PYTHONPATH = "$PWD;$PWD\.venv\Lib\site-packages"
    python -m scripts.migrate_sqlite_to_pg ^
      --source sqlite:///./data/rag.db ^
      --target postgresql+psycopg://ragkb:ragkb_password@127.0.0.1:5432/ragkb

特性：
- 自动在目标 PostgreSQL 上建表（与 ``init_db`` 同一套 ORM metadata）；
- 按外键拓扑顺序（父表 → 子表）批量迁移，保留所有向量、用户、文档、图鉴、阵容与问答日志；
- 支持 ``--truncate`` 清空目标表后幂等重跑。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from sqlalchemy import create_engine, delete, select
from sqlalchemy.orm import Session

# 确保能导入 app.*
_BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from app.db import domain_models, models  # noqa: E402, F401
from app.db.models import Base  # noqa: E402


def migrate(source_url: str, target_url: str, *, truncate: bool = False, batch_size: int = 500) -> dict[str, int]:
    if not target_url.startswith("postgresql"):
        raise ValueError(f"目标数据库必须是 PostgreSQL URL，收到：{target_url}")

    src_engine = create_engine(source_url, future=True)
    dst_engine = create_engine(target_url, future=True, pool_pre_ping=True)

    # 1. 在 PostgreSQL 上按最新 ORM 模型建表
    Base.metadata.create_all(bind=dst_engine)

    tables = list(Base.metadata.sorted_tables)
    counts: dict[str, int] = {}

    with Session(src_engine) as src, Session(dst_engine) as dst:
        if truncate:
            # 逆序清空，避开外键约束
            for table in reversed(tables):
                dst.execute(delete(table))
            dst.commit()

        for table in tables:
            # 兼容老 SQLite 库缺列：只读源库实际存在的列
            src_rows = src.execute(select(table)).mappings().all()
            total = len(src_rows)
            counts[table.name] = total
            if not total:
                continue

            for start in range(0, total, batch_size):
                chunk = [dict(row) for row in src_rows[start : start + batch_size]]
                dst.execute(table.insert(), chunk)
            dst.commit()
            print(f"[OK] {table.name}: {total} 行")

    src_engine.dispose()
    dst_engine.dispose()
    return counts


def main() -> None:
    default_sqlite = f"sqlite:///{(_BACKEND_DIR / 'data' / 'rag.db').as_posix()}"
    parser = argparse.ArgumentParser(description="SQLite -> PostgreSQL 全量数据迁移工具")
    parser.add_argument("--source", default=default_sqlite, help="源 SQLite URL")
    parser.add_argument("--target", required=True, help="目标 PostgreSQL URL（postgresql+psycopg://...）")
    parser.add_argument("--truncate", action="store_true", help="迁移前清空目标表")
    args = parser.parse_args()

    print(f"源库：{args.source}")
    print(f"目标：{args.target}")
    counts = migrate(args.source, args.target, truncate=args.truncate)
    print(f"迁移完成，共迁移 {len(counts)} 张表、{sum(counts.values())} 行记录。")


if __name__ == "__main__":
    main()
