"""向量 + 词法混合检索（BM25 + RRF + 可选 Reranker）。

**过滤下推到 SQL，不是"检索完再筛"。** 这是本模块最关键的一处设计：

如果先把全库 top-k 取回来、再在应用层按可见范围过滤，top-k 会被筛空——
表现成"知识库明明有资料，却回答未找到明确依据"，而且**不报错**。
所以可见范围（``scope='public' OR owner=:me``）与分类过滤都写在 WHERE 里，
让候选集在取回前就已经是对的。

性能与召回优化
--------------
1. **内存索引缓存（按 ``corpus_version`` 自动失效）**：
   同一次语料版本内，将可见范围内的切片向量预先归一化为连续 ``float32`` 矩阵，
   同时构建轻量 BM25 倒排索引。后续未命中结果缓存的新查询无需反复从 SQLite
   反序列化全部 BLOB 与重算矩阵范数，直接一次 ``norm_matrix @ q_norm`` 完成粗排。
2. **混合检索（Dense + BM25 → RRF 融合）**：
   纯向量检索对游戏专有名词（精灵名、技能名、血脉、S4 等）容易召回偏移；
   叠加中文 2-gram + 英文词项的 BM25 词法打分并用 RRF（k=60）融合，兼顾语义与精确词匹配。
3. **两阶段回表**：
   粗排与融合阶段只读 ``document_chunks`` 的主键与文本/向量，最终仅对胜出的
   ``top_k`` 条记录按 ``document_id IN (...)`` 回表取 ``documents`` 元数据。
4. **可选精排（Reranker）**：
   配置 ``RERANK_API_URL`` + ``RERANK_MODEL`` 后，对前 ``max(top_k*3, 12)`` 候选
   调用兼容 ``/rerank`` 端点做精排；网络抖动或异常时自动降级回 RRF 顺序（fail-open）。
"""

from __future__ import annotations

import logging
import math
import threading
from collections import Counter, OrderedDict, defaultdict
from dataclasses import dataclass

import httpx
import numpy as np
from sqlalchemy import or_, select

from app.cache import (
    bump_corpus_version,
    cache_embedding,
    cache_search,
    corpus_version,
    get_cached_embedding,
    get_cached_search,
)
from app.cache.store import local_epoch
from app.config import SCOPE_PRIVATE, SCOPE_PUBLIC, settings
from app.db.models import DocumentChunk, DocumentRecord
from app.db.session import get_engine, transaction
from app.services.embeddings import EmbeddingError, get_provider

logger = logging.getLogger(__name__)

# 向量检索 fail-open：异常时返回空结果并记日志，页面表现为"未找到明确依据"，
# 而不是把堆栈糊在用户脸上。改成 False 可以把异常抛出去（排查时用）。
VECTOR_FAIL_OPEN = True

# 内存语料索引的 LRU 上限（按 engine + corpus_version + category + 可见性 分片）
_MAX_INDEX_CACHE = 16
_RRF_K = 60
_BM25_K1 = 1.5
_BM25_B = 0.75


class SearchHit(dict):
    """一条命中结果。字典形状，便于直接拼进 SSE 帧。"""


def _bm25_tokens(text: str) -> list[str]:
    """轻量中英文分词：英文/数字按词，中文按 2-gram（单字保留），覆盖专有名词精确匹配。"""
    tokens: list[str] = []
    ascii_buf: list[str] = []
    cjk_buf: list[str] = []

    def _flush_ascii() -> None:
        if ascii_buf:
            tokens.append("".join(ascii_buf))
            ascii_buf.clear()

    def _flush_cjk() -> None:
        if not cjk_buf:
            return
        n = len(cjk_buf)
        if n == 1:
            tokens.append(cjk_buf[0])
        else:
            for i in range(n - 1):
                tokens.append(cjk_buf[i] + cjk_buf[i + 1])
        cjk_buf.clear()

    for ch in (text or "").lower():
        if "\u4e00" <= ch <= "\u9fff":
            _flush_ascii()
            cjk_buf.append(ch)
        elif ch.isalnum():
            _flush_cjk()
            ascii_buf.append(ch)
        else:
            _flush_ascii()
            _flush_cjk()

    _flush_ascii()
    _flush_cjk()
    return tokens


@dataclass
class _CorpusIndex:
    """某个可见切片子集的内存归一化矩阵 + BM25 倒排索引。"""

    keys: list[tuple[str, int]]
    contents: list[str]
    norm_matrix: np.ndarray
    postings: dict[str, list[tuple[int, int]]]
    doc_lens: np.ndarray
    avgdl: float

    @property
    def size(self) -> int:
        return len(self.keys)

    def bm25_scores(self, query: str) -> np.ndarray:
        scores = np.zeros(self.size, dtype=np.float32)
        if self.size == 0 or self.avgdl <= 0:
            return scores
        q_tokens = _bm25_tokens(query)
        if not q_tokens:
            return scores
        n_docs = self.size
        # 查询词去重，避免超长重复词扭曲打分
        for token in set(q_tokens):
            posting = self.postings.get(token)
            if not posting:
                continue
            df = len(posting)
            idf = math.log((n_docs - df + 0.5) / (df + 0.5) + 1.0)
            for doc_idx, tf in posting:
                dl = float(self.doc_lens[doc_idx])
                denom = tf + _BM25_K1 * (1.0 - _BM25_B + _BM25_B * dl / self.avgdl)
                scores[doc_idx] += idf * (tf * (_BM25_K1 + 1.0)) / denom
        return scores


_index_lock = threading.RLock()
_index_cache: OrderedDict[tuple[int, int, str, str, str], _CorpusIndex] = OrderedDict()


def clear_index_cache() -> None:
    """清空内存语料索引缓存（测试或手动刷新用）。"""
    with _index_lock:
        _index_cache.clear()


def _load_corpus_index(
    category: str, requester: str, include_all: bool
) -> _CorpusIndex:
    """按 (engine_id, local_epoch, corpus_version, category, visibility) 取或建内存索引。"""
    vis_key = "ALL" if include_all else f"U:{requester or ''}"
    cat_key = category or "全部"
    ver = corpus_version()
    epoch = local_epoch()
    cache_key = (id(get_engine()), epoch, ver, cat_key, vis_key)

    with _index_lock:
        cached = _index_cache.get(cache_key)
        if cached is not None:
            _index_cache.move_to_end(cache_key)
            return cached

    # 仅拉取检索必需的三列（不拉 documents 元数据，等 top_k 确定后再两阶段回表）
    stmt = (
        select(
            DocumentChunk.document_id,
            DocumentChunk.chunk_index,
            DocumentChunk.content,
            DocumentChunk.embedding,
        )
        .join(DocumentRecord, DocumentRecord.id == DocumentChunk.document_id)
        .where(DocumentRecord.status == "success")
    )
    if cat_key != "全部":
        stmt = stmt.where(DocumentRecord.category == cat_key)

    visibility = _visibility_clause(requester, include_all)
    if visibility is not None:
        stmt = stmt.where(visibility)

    with transaction() as session:
        rows = session.execute(stmt).all()

    keys: list[tuple[str, int]] = []
    contents: list[str] = []
    vectors: list[np.ndarray] = []
    postings_map: dict[str, list[tuple[int, int]]] = defaultdict(list)
    doc_lens_list: list[int] = []

    for row in rows:
        embedding = row.embedding
        if embedding is None or len(embedding) == 0:
            continue
        doc_idx = len(keys)
        keys.append((row.document_id, int(row.chunk_index)))
        content = row.content or ""
        contents.append(content)
        vectors.append(np.asarray(embedding, dtype=np.float32))

        tokens = _bm25_tokens(content)
        doc_lens_list.append(len(tokens))
        for tok, tf in Counter(tokens).items():
            postings_map[tok].append((doc_idx, tf))

    if vectors:
        matrix = np.vstack(vectors)
        norms = np.linalg.norm(matrix, axis=1, keepdims=True)
        norms[norms == 0] = 1.0
        norm_matrix = matrix / norms
    else:
        norm_matrix = np.empty((0, 0), dtype=np.float32)

    doc_lens = np.asarray(doc_lens_list, dtype=np.float32)
    avgdl = float(doc_lens.mean()) if doc_lens.size > 0 else 0.0
    index = _CorpusIndex(
        keys=keys,
        contents=contents,
        norm_matrix=norm_matrix,
        postings=dict(postings_map),
        doc_lens=doc_lens,
        avgdl=avgdl,
    )

    with _index_lock:
        # 顺手清理旧语料版本或旧重置代数的条目，避免长期运行后残留过期矩阵占用内存
        stale_keys = [
            k for k in _index_cache if k[0] == cache_key[0] and (k[1] != epoch or k[2] != ver)
        ]
        for k in stale_keys:
            _index_cache.pop(k, None)
        _index_cache[cache_key] = index
        _index_cache.move_to_end(cache_key)
        while len(_index_cache) > _MAX_INDEX_CACHE:
            _index_cache.popitem(last=False)

    return index


def _top_indices(scores: np.ndarray, k: int) -> list[int]:
    """用 O(N) argpartition 取代全量 argsort，返回按分数降序的前 k 个下标。"""
    n = scores.size
    if n == 0 or k <= 0:
        return []
    k = min(k, n)
    if k == n:
        return [int(i) for i in np.argsort(-scores)]
    part = np.argpartition(-scores, k - 1)[:k]
    ordered = part[np.argsort(-scores[part])]
    return [int(i) for i in ordered]


def _rerank_candidates(
    query: str,
    candidate_indices: list[int],
    index: _CorpusIndex,
    top_k: int,
) -> tuple[list[int], dict[int, float]]:
    """可选 API Reranker（兼容硅基流动 / 百炼 / Jina / TEI 的 /rerank 协议）。

    失败时降级为原始 RRF 顺序（fail-open），不中断问答。
    """
    url = (settings.rerank_api_url or "").strip()
    model = (settings.rerank_model or "").strip()
    if not url or not model or len(candidate_indices) <= 1:
        return candidate_indices[:top_k], {}

    api_key = (settings.rerank_api_key or settings.embedding_api_key or settings.llm_api_key or "").strip()
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    payload = {
        "model": model,
        "query": query,
        "documents": [index.contents[i] for i in candidate_indices],
        "top_n": min(top_k, len(candidate_indices)),
    }
    try:
        with httpx.Client(trust_env=False, timeout=settings.rerank_timeout) as client:
            resp = client.post(url, json=payload, headers=headers)
            resp.raise_for_status()
            body = resp.json()
        results = body.get("results") or body.get("data") or []
        reranked: list[int] = []
        score_map: dict[int, float] = {}
        for item in results:
            pos = item.get("index")
            if pos is None or not (0 <= int(pos) < len(candidate_indices)):
                continue
            doc_idx = candidate_indices[int(pos)]
            reranked.append(doc_idx)
            rel = item.get("relevance_score")
            if rel is not None:
                score_map[doc_idx] = float(rel)
        if reranked:
            return reranked[:top_k], score_map
    except Exception:  # noqa: BLE001 - 精排失败降级到 RRF 顺序
        logger.warning("Reranker 调用失败，已降级为混合检索顺序", exc_info=True)

    return candidate_indices[:top_k], {}


def _embedding_model_label() -> str:
    """缓存键里的模型标识。

    必须包含 provider 与模型名：``hash`` 伪嵌入与真实嵌入
    对同一文本会给出**完全不同**的向量。只用文本做键的话，切换 provider
    后会命中另一个 provider 的向量，检索结果变得莫名其妙且不报错。
    """
    kind = (settings.embedding_provider or "openai").strip().lower()
    return f"{kind}:{settings.embedding_model}:{settings.embedding_dim}"


def _embed_query_cached(query: str) -> np.ndarray:
    """算查询向量，优先走缓存。

    **这是五 Agent 流水线里最值得缓存的一步**：每个研究单元都要对
    自己的 topic 做一次 ``embed_query``，一次问答可能有 2–4 个单元。
    同一话题反复问（或同一 session 里追问）时命中率很高。

    命中缓存省掉的是一次网络往返（远端嵌入服务通常几十到几百毫秒；
    自建端点冷启动时更久）。

    **缓存的是纯函数结果**：同样的文本 + 同样的模型必然得到同样的向量，
    所以这里没有正确性风险，TTL 也可以给得很长（见 EMBED_CACHE_TTL）。
    """
    label = _embedding_model_label()
    cached = get_cached_embedding(label, query)
    if cached is not None:
        return np.asarray(cached, dtype=np.float32)

    vector = get_provider().embed_query(query)
    cache_embedding(label, query, vector)
    return np.asarray(vector, dtype=np.float32)


def _visibility_clause(requester: str, include_all: bool):
    """可见范围条件。

    root（``include_all=True``）**不加任何条件**——这正是 root 的语义：
    它的检索覆盖所有人上传的文档，包括他人的私有材料。
    这是刻意的行为，不是漏洞。
    """
    if include_all:
        return None
    return or_(
        DocumentRecord.scope == SCOPE_PUBLIC,
        (DocumentRecord.scope == SCOPE_PRIVATE) & (DocumentRecord.owner == (requester or "")),
    )


def search(
    query: str,
    category: str = "全部",
    requester: str = "",
    include_all: bool = False,
    top_k: int = 4,
) -> list[SearchHit]:
    """检索相关切片。

    返回 ``[{document_id, chunk_index, content, score, title, category, version,
    file_name, owner, scope}, ...]``，按相关性降序。
    """
    try:
        return _search_cached(query, category, requester, include_all, top_k)
    except EmbeddingError:
        raise
    except Exception:  # noqa: BLE001
        if not VECTOR_FAIL_OPEN:
            raise
        logger.exception("向量检索失败，降级为空结果")
        return []


def _search_cached(
    query: str,
    category: str,
    requester: str,
    include_all: bool,
    top_k: int,
) -> list[SearchHit]:
    """带缓存的检索。

    ★ **缓存键必须包含可见性**（``requester`` / ``include_all``）——
    见 ``cache.store._search_key`` 的说明。只按查询文本做键会让 root 的
    全量检索结果被普通用户命中，等于泄露他人私有文档。

    **只缓存成功的结果**：``_search`` 抛异常时不写缓存，否则一次偶发的
    嵌入服务抖动会把"空结果"固化下来，表现为"这个问题永远搜不到"。
    """
    cached = get_cached_search(query, category, requester, include_all, top_k)
    if cached is not None:
        return [SearchHit(**hit) for hit in cached]

    hits = _search(query, category, requester, include_all, top_k)
    cache_search(
        query, category, requester, include_all, top_k, [dict(hit) for hit in hits]
    )
    return hits


def _search(
    query: str,
    category: str,
    requester: str,
    include_all: bool,
    top_k: int,
) -> list[SearchHit]:
    if top_k <= 0:
        return []

    query_vector = _embed_query_cached(query)
    query_norm = float(np.linalg.norm(query_vector))
    if query_norm == 0:
        return []
    q_unit = query_vector / query_norm

    index = _load_corpus_index(category, requester, include_all)
    if index.size == 0:
        return []

    # 1. 稠密向量打分（矩阵已预归一化，单次矩阵向量乘）
    dense_scores = index.norm_matrix @ q_unit
    pool_size = min(index.size, max(top_k * 4, 20))
    dense_top = _top_indices(dense_scores, pool_size)

    # 2. 混合检索：BM25 词法打分 + RRF 融合
    if settings.hybrid_search_enabled:
        bm25 = index.bm25_scores(query)
        bm25_top = [i for i in _top_indices(bm25, pool_size) if bm25[i] > 0.0]
        if bm25_top:
            rrf: dict[int, float] = {}
            for rank, doc_idx in enumerate(dense_top, start=1):
                rrf[doc_idx] = rrf.get(doc_idx, 0.0) + 1.0 / (_RRF_K + rank)
            for rank, doc_idx in enumerate(bm25_top, start=1):
                rrf[doc_idx] = rrf.get(doc_idx, 0.0) + 1.0 / (_RRF_K + rank)
            candidates = sorted(
                rrf.keys(),
                key=lambda i: (-rrf[i], -float(dense_scores[i])),
            )
        else:
            candidates = dense_top
    else:
        candidates = dense_top

    # 3. 可选精排（未配置时直接截断前 top_k）
    rerank_pool = candidates[: max(top_k * 3, 12)]
    final_indices, rerank_scores = _rerank_candidates(query, rerank_pool, index, top_k)
    if not final_indices:
        return []

    # 4. 两阶段回表：只查询胜出的 <= top_k 份文档元数据
    doc_ids = list({index.keys[i][0] for i in final_indices})
    with transaction() as session:
        doc_rows = (
            session.execute(
                select(
                    DocumentRecord.id,
                    DocumentRecord.title,
                    DocumentRecord.category,
                    DocumentRecord.version,
                    DocumentRecord.file_name,
                    DocumentRecord.owner,
                    DocumentRecord.scope,
                ).where(DocumentRecord.id.in_(doc_ids))
            )
            .all()
        )
    doc_meta = {r.id: r for r in doc_rows}

    hits: list[SearchHit] = []
    for doc_idx in final_indices:
        doc_id, chunk_idx = index.keys[doc_idx]
        meta = doc_meta.get(doc_id)
        if meta is None:
            continue
        score = rerank_scores.get(doc_idx, float(dense_scores[doc_idx]))
        hits.append(
            SearchHit(
                document_id=doc_id,
                chunk_index=chunk_idx,
                content=index.contents[doc_idx],
                score=round(float(score), 4),
                title=meta.title or meta.file_name or "未命名文档",
                category=meta.category or "未分类",
                version=meta.version or "未填写",
                file_name=meta.file_name or "",
                owner=meta.owner or "",
                scope=meta.scope or "",
            )
        )
    return hits


def count_searchable(
    category: str = "全部",
    requester: str = "",
    include_all: bool = False,
) -> int:
    """数一下当前可见范围内有多少**可检索**的切片。

    这是给五 Agent 流水线做**廉价预检**用的：库里一条都没有时，
    没必要花 1 次 Planner + N 次 Researcher 的模型调用才得出"没资料"。
    纯 COUNT 查询，不加载向量、不做矩阵运算。

    过滤条件与 ``search`` **完全一致**（同一个 ``_visibility_clause``）：
    两处各写一份的话，预检说"有资料"而检索返回空，用户会看到
    "资料不足"却不知道为什么。
    """
    try:
        return _count_searchable(category, requester, include_all)
    except Exception:  # noqa: BLE001 - 预检失败不该让问答挂掉
        if not VECTOR_FAIL_OPEN:
            raise
        logger.exception("预检计数失败，按'有资料'处理（交给正常检索路径判断）")
        # 保守返回 1：让流程继续走到真正的检索，由它给出准确结果。
        # 返回 0 会让预检失败直接变成"资料不足"，把可答的问题答成不可答。
        return 1


def _count_searchable(category: str, requester: str, include_all: bool) -> int:
    from sqlalchemy import func

    stmt = (
        select(func.count())
        .select_from(DocumentChunk)
        .join(DocumentRecord, DocumentRecord.id == DocumentChunk.document_id)
        .where(DocumentRecord.status == "success")
    )
    if category and category != "全部":
        stmt = stmt.where(DocumentRecord.category == category)

    visibility = _visibility_clause(requester, include_all)
    if visibility is not None:
        stmt = stmt.where(visibility)

    with transaction() as session:
        return int(session.execute(stmt).scalar() or 0)


def add_chunks(document_id: str, chunks: list[str], embeddings: list[list[float]]) -> None:
    """写入切片。**调用方负责先删旧切片**（见 documents.ingest_bytes）。

    用「先删后插」而不是 upsert：文档重新入库时切片数可能变少，
    upsert 会留下长尾旧切片，检索时命中已经不存在的内容。

    ``embeddings`` 是 LangChain ``Embeddings.embed_documents`` 的返回（list[list[float]]）。

    这里传 **ndarray 而不是 bytes**：序列化统一由 ``VectorBlob`` 类型负责，
    两处各转一次的话，第二处会把已经是 bytes 的值再当数组解析而报错。
    """
    vectors = np.asarray(embeddings, dtype=np.float32)
    with transaction() as session:
        for index, content in enumerate(chunks):
            session.add(
                DocumentChunk(
                    document_id=document_id,
                    chunk_index=index,
                    content=content,
                    embedding=vectors[index],
                )
            )
    # ★ 语料变了：让所有检索结果缓存立即失效。
    # 放在这里而不是调用方，是因为**任何**写切片的路径都必须失效缓存；
    # 靠调用方记得调，早晚会漏一处，而漏掉的表现是"上传成功但搜不到新内容"。
    bump_corpus_version()


def delete_chunks(document_id: str) -> int:
    """删除某文档的全部切片。返回删除行数。

    正常删除路径**不需要**调它——``document_chunks.document_id`` 是
    ON DELETE CASCADE，删 documents 行时向量在同一事务里自动清除。
    它用于**写入失败时的补偿清理**：切片已落库但文档状态回写失败，
    此时删文档行会连累已成功的记录，只能单独清切片。
    """
    from sqlalchemy import delete

    with transaction() as session:
        result = session.execute(
            delete(DocumentChunk).where(DocumentChunk.document_id == document_id)
        )
        removed = result.rowcount or 0
    # 删了切片也是语料变更（补偿清理、重新入库都会走到这里）
    if removed:
        bump_corpus_version()
    return removed


def get_chunks(document_id: str) -> list[dict]:
    """取某文档的全部切片（按 chunk_index 升序）。

    供前端"点开引用 → 高亮原文片段"使用。**不含向量**——前端不需要，
    传过去只是白占带宽。
    """
    stmt = (
        select(DocumentChunk.chunk_index, DocumentChunk.content)
        .where(DocumentChunk.document_id == document_id)
        .order_by(DocumentChunk.chunk_index.asc())
    )
    with transaction() as session:
        rows = session.execute(stmt).all()
    return [{"chunk_index": int(r.chunk_index), "content": r.content} for r in rows]


def expand_hits_with_neighbors(
    hits: list[dict],
    *,
    window: int = 1,
    max_chars: int = 1200,
) -> list[dict]:
    """邻域窗口扩展（Small-to-Big）：为命中切片回表补齐同文档前后 ``window`` 个相邻切片。

    - 不修改原 ``hit["content"]``（前端引用卡片预览与 chunk_index 高亮不受影响）；
    - 新增 ``hit["expanded_content"]`` 供 Writer 生成更完整的上下文；
    - 全批命中合并为单次 SQL 查询，避免 N+1。
    """
    if not hits or window <= 0:
        return [dict(h, expanded_content=h.get("content", "")) for h in hits]

    needed_by_doc: dict[str, set[int]] = defaultdict(set)
    for hit in hits:
        doc_id = hit.get("document_id")
        if not doc_id:
            continue
        idx = int(hit.get("chunk_index", 0))
        for offset in range(-window, window + 1):
            if idx + offset >= 0:
                needed_by_doc[doc_id].add(idx + offset)

    if not needed_by_doc:
        return [dict(h, expanded_content=h.get("content", "")) for h in hits]

    # 单次 SQL 取回所有需要的相邻切片
    clauses = [
        (DocumentChunk.document_id == doc_id) & (DocumentChunk.chunk_index.in_(indices))
        for doc_id, indices in needed_by_doc.items()
    ]
    stmt = select(
        DocumentChunk.document_id,
        DocumentChunk.chunk_index,
        DocumentChunk.content,
    ).where(or_(*clauses))

    try:
        with transaction() as session:
            rows = session.execute(stmt).all()
    except Exception:  # noqa: BLE001 - 扩展失败时降级回原切片，不阻断问答
        logger.warning("邻域切片扩展查询失败，降级使用原切片", exc_info=True)
        return [dict(h, expanded_content=h.get("content", "")) for h in hits]

    chunk_map: dict[tuple[str, int], str] = {
        (r.document_id, int(r.chunk_index)): (r.content or "") for r in rows
    }

    expanded: list[dict] = []
    for hit in hits:
        item = dict(hit)
        doc_id = hit.get("document_id")
        idx = int(hit.get("chunk_index", 0))
        if not doc_id:
            item["expanded_content"] = hit.get("content", "")
            expanded.append(item)
            continue

        pieces: list[str] = []
        for offset in range(-window, window + 1):
            neighbor = chunk_map.get((doc_id, idx + offset))
            if neighbor:
                pieces.append(neighbor.strip())
        merged = "\n".join(pieces) if pieces else (hit.get("content") or "")
        item["expanded_content"] = merged[:max_chars]
        expanded.append(item)
    return expanded
