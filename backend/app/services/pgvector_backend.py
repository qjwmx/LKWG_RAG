"""PostgreSQL pgvector 原生向量索引后端（halfvec + HNSW + SQL 可见性下推）。

为什么用 ``halfvec(dim)`` 而不是 ``vector(dim)``
------------------------------------------------
- pgvector 的 HNSW 索引对 ``vector`` 类型的维度上限是 2000，而常见的中文强语义嵌入
  （如 ``Qwen3-Embedding-4B`` 2560 维、``text-embedding-3-large`` 3072 维）都超过 2000 维；
- pgvector 0.7+ 引入的 ``halfvec``（float16）支持最高 **4000 维** HNSW 索引，
  内存与磁盘占用减半，余弦召回率与 float32 几乎一致；
- pgvector 0.8+ 支持 ``SET LOCAL hnsw.iterative_scan = relaxed_order``，确保在 SQL ``WHERE``
  下推可见性（``scope='public' OR owner=:requester``）与分类过滤时不会因筛选过严导致召回不足。

优雅降级
--------
- SQLite 环境：直接返回 ``False``，零开销走既有进程内 numpy 矩阵；
- 未安装 pgvector 扩展的 PostgreSQL：捕获 DDL 异常并记 warning，自动退回进程内 numpy 矩阵；
- 保留 ``document_chunks.embedding``（``BYTEA``）作为跨库通用源列，``embedding_vec`` 为
  PostgreSQL 专享加速列，零数据迁移风险。
"""

from __future__ import annotations

import logging
import threading
from typing import Any

import numpy as np
from sqlalchemy import text

from app.config import SCOPE_PUBLIC, settings
from app.db.session import get_engine, transaction

logger = logging.getLogger(__name__)

HNSW_INDEX_NAME = "document_chunks_embedding_hnsw_idx"

_ready_lock = threading.Lock()
_ready_cache: dict[int, bool] = {}


def reset_pgvector_cache() -> None:
    with _ready_lock:
        _ready_cache.clear()


def format_halfvec(vec: np.ndarray) -> str:
    """将一维浮点向量格式化为 pgvector 文本字面量 ``[v1,v2,...]``。"""
    arr = np.asarray(vec, dtype=np.float32).ravel()
    # 6 位有效数字足够 float16（halfvec 有效精度约 3.3 位十进制）
    return "[" + ",".join(f"{float(x):.6g}" for x in arr) + "]"


def is_pgvector_ready(engine=None) -> bool:
    """检测当前数据库是否为已就绪 ``embedding_vec`` 列的 PostgreSQL + pgvector。"""
    if not settings.pgvector_enabled:
        return False
    eng = engine or get_engine()
    if eng.dialect.name != "postgresql":
        return False

    eid = id(eng)
    with _ready_lock:
        cached = _ready_cache.get(eid)
        if cached is not None:
            return cached

    ready = False
    try:
        with eng.connect() as conn:
            ext_ok = bool(
                conn.execute(
                    text("SELECT 1 FROM pg_extension WHERE extname = 'vector'")
                ).scalar()
            )
            col_ok = bool(
                conn.execute(
                    text(
                        "SELECT 1 FROM information_schema.columns "
                        "WHERE table_name = 'document_chunks' AND column_name = 'embedding_vec'"
                    )
                ).scalar()
            )
            ready = ext_ok and col_ok
    except Exception:  # noqa: BLE001
        ready = False

    with _ready_lock:
        _ready_cache[eid] = ready
    return ready


def ensure_pgvector_schema(engine=None, dim: int | None = None) -> bool:
    """在 PostgreSQL 上幂等开启 pgvector 扩展、建立 ``embedding_vec halfvec(dim)`` 列与 HNSW 索引。"""
    if not settings.pgvector_enabled:
        return False
    eng = engine or get_engine()
    if eng.dialect.name != "postgresql":
        return False

    target_dim = int(dim or settings.embedding_dim)
    if target_dim <= 0 or target_dim > 4000:
        logger.warning("EMBEDDING_DIM=%d 超出 pgvector halfvec HNSW 上限(4000)，跳过原生索引", target_dim)
        return False

    try:
        with eng.begin() as conn:
            conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
            col_type = conn.execute(
                text(
                    "SELECT format_type(a.atttypid, a.atttypmod) "
                    "FROM pg_attribute a "
                    "JOIN pg_class c ON a.attrelid = c.oid "
                    "WHERE c.relname = 'document_chunks' AND a.attname = 'embedding_vec' "
                    "AND NOT a.attisdropped"
                )
            ).scalar()

            expected = f"halfvec({target_dim})"
            if col_type is None:
                conn.execute(
                    text(f"ALTER TABLE document_chunks ADD COLUMN embedding_vec {expected}")
                )
                logger.info("已新增 PostgreSQL 原生向量列 document_chunks.embedding_vec (%s)", expected)
            elif col_type != expected:
                conn.execute(text(f"DROP INDEX IF EXISTS {HNSW_INDEX_NAME}"))
                conn.execute(text("ALTER TABLE document_chunks DROP COLUMN embedding_vec"))
                conn.execute(
                    text(f"ALTER TABLE document_chunks ADD COLUMN embedding_vec {expected}")
                )
                logger.info(
                    "EMBEDDING_DIM 变更（%s -> %s），已重建 embedding_vec 列",
                    col_type,
                    expected,
                )

            conn.execute(
                text(
                    f"CREATE INDEX IF NOT EXISTS {HNSW_INDEX_NAME} "
                    f"ON document_chunks USING hnsw (embedding_vec halfvec_cosine_ops) "
                    f"WITH (m = 16, ef_construction = 64)"
                )
            )
    except Exception as exc:  # noqa: BLE001 - 非 pgvector 镜像或无权限时优雅降级
        logger.warning("pgvector 原生索引初始化跳过（将自动回退进程内向量检索）：%s", exc)
        reset_pgvector_cache()
        return False

    reset_pgvector_cache()
    with _ready_lock:
        _ready_cache[id(eng)] = True
    return True


def update_chunk_vectors_in_session(
    session,
    document_id: str,
    vectors: np.ndarray,
) -> None:
    """在已有事务内将新写入切片的 ``embedding_vec`` 同步落库。"""
    if vectors.ndim != 2 or vectors.shape[0] == 0:
        return
    if vectors.shape[1] != int(settings.embedding_dim):
        return
    stmt = text(
        "UPDATE document_chunks "
        "SET embedding_vec = CAST(:vec AS halfvec) "
        "WHERE document_id = :doc_id AND chunk_index = :idx"
    )
    params = [
        {
            "vec": format_halfvec(vectors[idx]),
            "doc_id": document_id,
            "idx": idx,
        }
        for idx in range(vectors.shape[0])
    ]
    session.execute(stmt, params)


def backfill_pgvector(batch_size: int = 200) -> dict[str, int]:
    """将 PostgreSQL 中尚未填充 ``embedding_vec`` 的存量切片回填至原生 halfvec 列。"""
    eng = get_engine()
    if eng.dialect.name != "postgresql":
        return {"updated": 0, "skipped": 0, "total_ready": 0}
    if not ensure_pgvector_schema(eng, settings.embedding_dim):
        return {"updated": 0, "skipped": 0, "total_ready": 0}

    expected_dim = int(settings.embedding_dim)
    updated = 0
    skipped = 0

    with transaction() as session:
        rows = session.execute(
            text(
                "SELECT document_id, chunk_index, embedding FROM document_chunks "
                "WHERE embedding_vec IS NULL AND embedding IS NOT NULL"
            )
        ).all()

        stmt = text(
            "UPDATE document_chunks SET embedding_vec = CAST(:vec AS halfvec) "
            "WHERE document_id = :doc_id AND chunk_index = :idx"
        )
        batch_params: list[dict[str, Any]] = []
        for doc_id, chunk_idx, raw_blob in rows:
            buf = bytes(raw_blob) if isinstance(raw_blob, memoryview) else raw_blob
            arr = np.frombuffer(buf, dtype=np.float32)
            if arr.size != expected_dim:
                skipped += 1
                continue
            batch_params.append({"doc_id": doc_id, "idx": int(chunk_idx), "vec": format_halfvec(arr)})
            if len(batch_params) >= batch_size:
                session.execute(stmt, batch_params)
                updated += len(batch_params)
                batch_params.clear()
        if batch_params:
            session.execute(stmt, batch_params)
            updated += len(batch_params)

        total_ready = int(
            session.execute(
                text("SELECT count(*) FROM document_chunks WHERE embedding_vec IS NOT NULL")
            ).scalar()
            or 0
        )

    logger.info("pgvector 回填完成：更新 %d 条，维度不匹配跳过 %d 条，已就绪总计 %d 条", updated, skipped, total_ready)
    return {"updated": updated, "skipped": skipped, "total_ready": total_ready}


def dense_search_pgvector(
    query_vector: np.ndarray,
    *,
    category: str,
    requester: str,
    include_all: bool,
    version: str = "",
    pool_size: int = 20,
) -> list[dict[str, Any]]:
    """使用 pgvector HNSW ``<=>`` 执行余弦近邻检索，权限与分类条件严格下推至 SQL WHERE。"""
    if pool_size <= 0:
        return []

    where_parts = [
        "d.status = 'success'",
        "dc.embedding_vec IS NOT NULL",
    ]
    params: dict[str, Any] = {
        "qvec": format_halfvec(query_vector),
        "limit": int(pool_size),
    }

    if category and category != "全部":
        where_parts.append("d.category = :category")
        params["category"] = category

    ver_filter = (version or "").strip()
    if ver_filter and ver_filter != "全部":
        where_parts.append("d.version = :version")
        params["version"] = ver_filter

    if not include_all:
        if requester:
            where_parts.append("(d.scope = :pub_scope OR d.owner = :requester)")
            params["pub_scope"] = SCOPE_PUBLIC
            params["requester"] = requester
        else:
            where_parts.append("d.scope = :pub_scope")
            params["pub_scope"] = SCOPE_PUBLIC

    where_sql = " AND ".join(where_parts)
    sql = text(
        f"SELECT dc.document_id, dc.chunk_index, dc.content, "
        f"  (1.0 - (dc.embedding_vec <=> CAST(:qvec AS halfvec))) AS dense_score "
        f"FROM document_chunks dc "
        f"JOIN documents d ON d.id = dc.document_id "
        f"WHERE {where_sql} "
        f"ORDER BY dc.embedding_vec <=> CAST(:qvec AS halfvec) ASC "
        f"LIMIT :limit"
    )

    with transaction() as session:
        # pgvector 0.8+ 迭代扫描：确保带 WHERE 过滤的 HNSW 查询也能凑满 LIMIT 条数
        try:
            session.execute(text("SAVEPOINT sp_hnsw_iter"))
            session.execute(text("SET LOCAL hnsw.iterative_scan = relaxed_order"))
            session.execute(text("RELEASE SAVEPOINT sp_hnsw_iter"))
        except Exception:  # noqa: BLE001 - 兼容 pgvector 0.7
            session.execute(text("ROLLBACK TO SAVEPOINT sp_hnsw_iter"))

        rows = session.execute(sql, params).all()

    return [
        {
            "document_id": r[0],
            "chunk_index": int(r[1]),
            "content": r[2],
            "dense_score": float(r[3]) if r[3] is not None else 0.0,
        }
        for r in rows
    ]


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    from app.db.session import init_db

    init_db()
    print(backfill_pgvector())
