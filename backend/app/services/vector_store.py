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

import hashlib
import logging
import math
import re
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

    def _bm25_and_coverage(self, query: str) -> tuple[np.ndarray, np.ndarray]:
        """一次分词 + 一次倒排遍历，同时计算 BM25 分数与查询词项覆盖率。"""
        scores = np.zeros(self.size, dtype=np.float32)
        coverage = np.zeros(self.size, dtype=np.float32)
        if self.size == 0 or self.avgdl <= 0:
            return scores, coverage
        q_tokens = set(_bm25_tokens(query))
        if not q_tokens:
            return scores, coverage
        n_docs = self.size
        for token in q_tokens:
            posting = self.postings.get(token)
            if not posting:
                continue
            df = len(posting)
            idf = math.log((n_docs - df + 0.5) / (df + 0.5) + 1.0)
            for doc_idx, tf in posting:
                dl = float(self.doc_lens[doc_idx])
                denom = tf + _BM25_K1 * (1.0 - _BM25_B + _BM25_B * dl / self.avgdl)
                scores[doc_idx] += idf * (tf * (_BM25_K1 + 1.0)) / denom
                coverage[doc_idx] += 1.0
        coverage /= float(len(q_tokens))
        return scores, coverage

    def bm25_scores(self, query: str) -> np.ndarray:
        return self._bm25_and_coverage(query)[0]

    def query_coverage(self, query: str) -> np.ndarray:
        """每个切片覆盖了多少比例的（去重后）查询词项，取值 [0, 1]。

        用作词法侧的相关性门槛：BM25 分数没有绝对尺度，且中文 2-gram 下
        "精灵""技能"这类高频词几乎人人都中，不能拿 bm25>0 当相关。
        """
        return self._bm25_and_coverage(query)[1]


_index_lock = threading.RLock()
_index_cache: OrderedDict[tuple[int, int, str, str, str, str], _CorpusIndex] = OrderedDict()


def clear_index_cache() -> None:
    """清空内存语料索引缓存（测试或手动刷新用）。"""
    with _index_lock:
        _index_cache.clear()


def _load_corpus_index(
    category: str, requester: str, include_all: bool, version: str = ""
) -> _CorpusIndex:
    """按 (engine_id, local_epoch, corpus_version, category, version, visibility) 取或建内存索引。"""
    vis_key = "ALL" if include_all else f"U:{requester or ''}"
    cat_key = category or "全部"
    ver_filter = (version or "").strip()
    if ver_filter == "全部":
        ver_filter = ""
    ver = corpus_version()
    epoch = local_epoch()
    cache_key = (id(get_engine()), epoch, ver, cat_key, ver_filter, vis_key)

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
    if ver_filter:
        stmt = stmt.where(DocumentRecord.version == ver_filter)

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
        counts = Counter(tokens)
        # 补充汉字单字倒排：不改变 doc_lens 和多字 2-gram，使"火""水""冰"等单字查询也能命中 BM25
        for ch, tf in Counter(c for c in content.lower() if "\u4e00" <= c <= "\u9fff").items():
            if ch not in counts:
                counts[ch] = tf
        for tok, tf in counts.items():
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
    if not url or not model or not candidate_indices:
        return candidate_indices[:top_k], {}
    # 仅 1 条候选时无需排序；但如果配置了精排相关性门槛，仍需调用精排获取打分，
    # 否则单条低质量候选会绕过 retrieval_min_rerank_score 直接放行。
    if len(candidate_indices) == 1 and float(settings.retrieval_min_rerank_score or 0.0) <= 0:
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

    必须包含 provider、模型名与查询前缀：``hash`` 伪嵌入与真实嵌入、
    以及不同查询前缀对同一文本会给出**完全不同**的向量。
    """
    kind = (settings.embedding_provider or "openai").strip().lower()
    base = f"{kind}:{settings.embedding_model}:{settings.embedding_dim}"
    prefix = settings.embedding_query_prefix or ""
    if prefix:
        tag = hashlib.sha256(prefix.encode("utf-8")).hexdigest()[:8]
        return f"{base}:qp={tag}"
    return base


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


def _effective_min_dense_score() -> float:
    """稠密余弦门槛。hash 伪嵌入没有语义，余弦值不可比，此时不启用。"""
    kind = (settings.embedding_provider or "openai").strip().lower()
    if kind == "hash":
        return float("-inf")
    return float(settings.retrieval_min_dense_score)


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


def _effective_dedup_similarity() -> float:
    """近重复向量相似度门槛。hash 伪嵌入无语义，自动关闭（仅做精确正文去重）。"""
    kind = (settings.embedding_provider or "openai").strip().lower()
    if kind == "hash":
        return 0.0
    return float(settings.retrieval_dedup_similarity or 0.0)


def _dedup_near_duplicates(
    candidates: list[int],
    index: _CorpusIndex,
    limit: int,
) -> list[int]:
    """多样性控制：跳过正文完全重复或稠密余弦 >= 门槛的近重复切片。"""
    if len(candidates) <= 1 or limit <= 0:
        return candidates[:limit]
    sim_threshold = _effective_dedup_similarity()
    kept: list[int] = []
    seen_bodies: set[str] = set()
    for doc_idx in candidates:
        body = _split_prefix(index.contents[doc_idx])[1]
        if body and body in seen_bodies:
            continue
        if sim_threshold > 0 and kept:
            vec = index.norm_matrix[doc_idx]
            prev_vecs = index.norm_matrix[kept]
            if float(np.max(prev_vecs @ vec)) >= sim_threshold:
                continue
        if body:
            seen_bodies.add(body)
        kept.append(doc_idx)
        if len(kept) >= limit:
            break
    return kept


def search(
    query: str,
    category: str = "全部",
    requester: str = "",
    include_all: bool = False,
    top_k: int = 4,
    version: str = "",
) -> list[SearchHit]:
    """检索相关切片。

    返回 ``[{document_id, chunk_index, content, score, title, category, version,
    file_name, owner, scope}, ...]``，按相关性降序。
    """
    try:
        return _search_cached(query, category, requester, include_all, top_k, version=version)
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
    *,
    version: str = "",
) -> list[SearchHit]:
    """带缓存的检索。

    ★ **缓存键必须包含可见性**（``requester`` / ``include_all``）——
    见 ``cache.store._search_key`` 的说明。只按查询文本做键会让 root 的
    全量检索结果被普通用户命中，等于泄露他人私有文档。

    **只缓存成功的结果**：``_search`` 抛异常时不写缓存，否则一次偶发的
    嵌入服务抖动会把"空结果"固化下来，表现为"这个问题永远搜不到"。
    """
    cached = get_cached_search(
        query, category, requester, include_all, top_k, doc_version=version
    )
    if cached is not None:
        return [SearchHit(**hit) for hit in cached]

    hits = _search(query, category, requester, include_all, top_k, version=version)
    cache_search(
        query,
        category,
        requester,
        include_all,
        top_k,
        [dict(hit) for hit in hits],
        doc_version=version,
    )
    return hits


def _search(
    query: str,
    category: str,
    requester: str,
    include_all: bool,
    top_k: int,
    *,
    version: str = "",
) -> list[SearchHit]:
    if top_k <= 0:
        return []

    query_vector = _embed_query_cached(query)
    query_norm = float(np.linalg.norm(query_vector))
    if query_norm == 0:
        return []
    q_unit = query_vector / query_norm

    from app.services import pgvector_backend

    if settings.pgvector_enabled and pgvector_backend.is_pgvector_ready(get_engine()):
        pg_hits = _search_pgvector(
            query=query,
            q_unit=q_unit,
            category=category,
            requester=requester,
            include_all=include_all,
            top_k=top_k,
            version=version,
        )
        if pg_hits is not None:
            return pg_hits

    index = _load_corpus_index(category, requester, include_all, version=version)
    if index.size == 0:
        return []

    # 1. 稠密向量打分（矩阵已预归一化，单次矩阵向量乘）
    dense_scores = index.norm_matrix @ q_unit
    pool_size = min(index.size, max(top_k * 4, 20))
    dense_top = _top_indices(dense_scores, pool_size)

    # 2. 混合检索：BM25 词法打分 + RRF 融合
    #    hash 伪嵌入无真实语义，降级模式下压低伪向量权重、提高 BM25 权重，避免随机哈希撞车淹没词法命中。
    bm25 = np.zeros(index.size, dtype=np.float32)
    coverage = np.zeros(index.size, dtype=np.float32)
    rrf: dict[int, float] = {}
    from app.services.embeddings import is_degraded

    degraded = is_degraded()
    dense_w = 0.25 if (degraded and settings.hybrid_search_enabled) else 1.0
    bm25_w = 2.0 if degraded else 1.0
    for rank, doc_idx in enumerate(dense_top, start=1):
        rrf[doc_idx] = dense_w / (_RRF_K + rank)
    if settings.hybrid_search_enabled:
        bm25, coverage = index._bm25_and_coverage(query)
        bm25_top = [i for i in _top_indices(bm25, pool_size) if bm25[i] > 0.0]
        for rank, doc_idx in enumerate(bm25_top, start=1):
            rrf[doc_idx] = rrf.get(doc_idx, 0.0) + bm25_w / (_RRF_K + rank)
    candidates = sorted(rrf.keys(), key=lambda i: (-rrf[i], -float(dense_scores[i])))

    # 3. 相关性门槛：稠密与词法都很弱的候选直接丢弃，宁可返回空让下游走"资料不足"，
    #    也不能把毫不相关的切片当成参考资料（见 config.retrieval_min_dense_score）。
    min_dense = _effective_min_dense_score()
    min_cov = float(settings.retrieval_min_lexical_coverage)
    candidates = [
        i
        for i in candidates
        if float(dense_scores[i]) >= min_dense or (min_cov > 0 and float(coverage[i]) >= min_cov)
    ]
    if not candidates:
        return []

    # 4. 多样性过滤（去精确重复与近重复）+ 可选精排
    rerank_pool = _dedup_near_duplicates(candidates, index, max(top_k * 3, 12))
    final_indices, rerank_scores = _rerank_candidates(query, rerank_pool, index, top_k)
    if rerank_scores and settings.retrieval_min_rerank_score > 0:
        final_indices = [
            i
            for i in final_indices
            if rerank_scores.get(i, 0.0) >= settings.retrieval_min_rerank_score
        ]
    if not final_indices:
        return []

    # 5. 两阶段回表：只查询胜出的 <= top_k 份文档元数据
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
        rerank_score = rerank_scores.get(doc_idx)
        dense_score = float(dense_scores[doc_idx])
        hits.append(
            SearchHit(
                document_id=doc_id,
                chunk_index=chunk_idx,
                content=index.contents[doc_idx],
                # 列表顺序（rank）才是最终相关性排序；下游**不要**再按 score 重排。
                # score 仅作展示：有精排时为 rerank 分，否则为稠密余弦。
                rank=len(hits) + 1,
                score=round(float(rerank_score if rerank_score is not None else dense_score), 4),
                dense_score=round(dense_score, 4),
                bm25_score=round(float(bm25[doc_idx]), 4),
                lexical_coverage=round(float(coverage[doc_idx]), 4),
                rrf_score=round(float(rrf.get(doc_idx, 0.0)), 6),
                rerank_score=None if rerank_score is None else round(float(rerank_score), 4),
                title=meta.title or meta.file_name or "未命名文档",
                category=meta.category or "未分类",
                version=meta.version or "未填写",
                file_name=meta.file_name or "",
                owner=meta.owner or "",
                scope=meta.scope or "",
            )
        )
    return hits


_text_index_lock = threading.Lock()
_text_index_cache: OrderedDict[tuple, _CorpusIndex] = OrderedDict()


def _load_text_only_index(
    category: str,
    requester: str,
    include_all: bool,
    *,
    version: str = "",
) -> _CorpusIndex:
    """加载轻量纯文本 BM25 索引（不读取 BYTEA 向量列，节省 ~90% 内存），专供 pgvector 混合检索使用。"""
    ver_filter = (version or "").strip()
    if ver_filter == "全部":
        ver_filter = ""
    vis_key = "*" if include_all else f"u:{requester}"
    cache_key = (
        id(get_engine()),
        local_epoch(),
        corpus_version(),
        category or "全部",
        ver_filter,
        vis_key,
    )
    with _text_index_lock:
        cached = _text_index_cache.get(cache_key)
        if cached is not None:
            _text_index_cache.move_to_end(cache_key)
            return cached

    stmt = (
        select(DocumentChunk.document_id, DocumentChunk.chunk_index, DocumentChunk.content)
        .join(DocumentRecord, DocumentRecord.id == DocumentChunk.document_id)
        .where(DocumentRecord.status == "success")
    )
    if category and category != "全部":
        stmt = stmt.where(DocumentRecord.category == category)
    if ver_filter:
        stmt = stmt.where(DocumentRecord.version == ver_filter)
    visibility = _visibility_clause(requester, include_all)
    if visibility is not None:
        stmt = stmt.where(visibility)

    with transaction() as session:
        rows = session.execute(stmt).all()

    keys: list[tuple[str, int]] = []
    contents: list[str] = []
    postings_map: dict[str, list[tuple[int, int]]] = defaultdict(list)
    doc_lens_list: list[int] = []
    for r in rows:
        doc_idx = len(keys)
        keys.append((r[0], int(r[1])))
        content = r[2] or ""
        contents.append(content)
        tokens = _bm25_tokens(content)
        doc_lens_list.append(len(tokens))
        counts = Counter(tokens)
        for ch, tf in Counter(c for c in content.lower() if "\u4e00" <= c <= "\u9fff").items():
            if ch not in counts:
                counts[ch] = tf
        for tok, tf in counts.items():
            postings_map[tok].append((doc_idx, tf))

    doc_lens = np.asarray(doc_lens_list, dtype=np.float32)
    avgdl = float(doc_lens.mean()) if doc_lens.size > 0 else 0.0
    empty_matrix = np.zeros((len(keys), 0), dtype=np.float32)
    idx = _CorpusIndex(
        keys=keys,
        contents=contents,
        norm_matrix=empty_matrix,
        postings=dict(postings_map),
        doc_lens=doc_lens,
        avgdl=avgdl,
    )

    with _text_index_lock:
        _text_index_cache[cache_key] = idx
        _text_index_cache.move_to_end(cache_key)
        while len(_text_index_cache) > 16:
            _text_index_cache.popitem(last=False)
    return idx


def _search_pgvector(
    *,
    query: str,
    q_unit: np.ndarray,
    category: str,
    requester: str,
    include_all: bool,
    top_k: int,
    version: str = "",
) -> list[SearchHit] | None:
    """PostgreSQL pgvector HNSW 原生稠密检索 + 轻量纯文本 BM25 RRF 融合。

    返回 ``None`` 表示 pgvector 列尚未回填，由调用方平滑退回进程内 numpy 矩阵。
    """
    from app.services import pgvector_backend
    from app.services.embeddings import is_degraded

    pool_size = max(top_k * 4, 20)
    dense_rows = pgvector_backend.dense_search_pgvector(
        q_unit,
        category=category,
        requester=requester,
        include_all=include_all,
        version=version,
        pool_size=pool_size,
    )
    if not dense_rows:
        # 区分"真没数据"与"尚未回填 embedding_vec"：若有可检索切片但 HNSW 为空，退回内存矩阵
        if _count_searchable(category, requester, include_all, version=version) > 0:
            return None
        return []

    degraded = is_degraded()
    dense_w = 0.25 if (degraded and settings.hybrid_search_enabled) else 1.0
    bm25_w = 2.0 if degraded else 1.0

    # 按 (document_id, chunk_index) 统一融合 HNSW 稠密结果与纯文本 BM25 结果
    rrf: dict[tuple[str, int], float] = {}
    dense_map: dict[tuple[str, int], float] = {}
    cov_map: dict[tuple[str, int], float] = {}
    content_map: dict[tuple[str, int], str] = {}

    for rank, row in enumerate(dense_rows, start=1):
        key = (row["document_id"], row["chunk_index"])
        rrf[key] = dense_w / (_RRF_K + rank)
        dense_map[key] = row["dense_score"]
        content_map[key] = row["content"]

    if settings.hybrid_search_enabled:
        text_idx = _load_text_only_index(category, requester, include_all, version=version)
        if text_idx.size > 0:
            bm25, coverage = text_idx._bm25_and_coverage(query)
            # 先把 dense 命中的词法覆盖率补齐
            key_to_pos = {k: i for i, k in enumerate(text_idx.keys)}
            for k in list(dense_map.keys()):
                pos = key_to_pos.get(k)
                if pos is not None:
                    cov_map[k] = float(coverage[pos])

            bm25_top = [i for i in _top_indices(bm25, min(text_idx.size, pool_size)) if bm25[i] > 0.0]
            for rank, pos in enumerate(bm25_top, start=1):
                k = text_idx.keys[pos]
                rrf[k] = rrf.get(k, 0.0) + bm25_w / (_RRF_K + rank)
                cov_map[k] = float(coverage[pos])
                if k not in content_map:
                    content_map[k] = text_idx.contents[pos]

    candidates = sorted(rrf.keys(), key=lambda k: (-rrf[k], -dense_map.get(k, 0.0)))

    min_dense = _effective_min_dense_score()
    min_cov = float(settings.retrieval_min_lexical_coverage)
    candidates = [
        k
        for k in candidates
        if dense_map.get(k, -1.0) >= min_dense or (min_cov > 0 and cov_map.get(k, 0.0) >= min_cov)
    ]
    if not candidates:
        return []

    # 精确正文去重
    deduped: list[tuple[str, int]] = []
    seen_text: set[str] = set()
    for k in candidates:
        norm_txt = content_map.get(k, "").strip()
        if norm_txt in seen_text:
            continue
        seen_text.add(norm_txt)
        deduped.append(k)
        if len(deduped) >= top_k:
            break

    if not deduped:
        return []

    # 两阶段回表：只取胜出的 <= top_k 份文档元数据
    doc_ids = list({k[0] for k in deduped})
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
    for key in deduped:
        doc_id, chunk_idx = key
        meta = doc_meta.get(doc_id)
        if meta is None:
            continue
        hits.append(
            SearchHit(
                document_id=doc_id,
                chunk_index=chunk_idx,
                content=content_map.get(key, ""),
                score=round(float(dense_map.get(key, rrf.get(key, 0.0))), 4),
                title=meta.title,
                category=meta.category,
                version=meta.version,
                file_name=meta.file_name,
                owner=meta.owner,
                scope=meta.scope,
            )
        )
    return hits


def count_searchable(
    category: str = "全部",
    requester: str = "",
    include_all: bool = False,
    version: str = "",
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
        return _count_searchable(category, requester, include_all, version=version)
    except Exception:  # noqa: BLE001 - 预检失败不该让问答挂掉
        if not VECTOR_FAIL_OPEN:
            raise
        logger.exception("预检计数失败，按'有资料'处理（交给正常检索路径判断）")
        # 保守返回 1：让流程继续走到真正的检索，由它给出准确结果。
        # 返回 0 会让预检失败直接变成"资料不足"，把可答的问题答成不可答。
        return 1


def _count_searchable(
    category: str, requester: str, include_all: bool, *, version: str = ""
) -> int:
    from sqlalchemy import func

    stmt = (
        select(func.count())
        .select_from(DocumentChunk)
        .join(DocumentRecord, DocumentRecord.id == DocumentChunk.document_id)
        .where(DocumentRecord.status == "success")
    )
    if category and category != "全部":
        stmt = stmt.where(DocumentRecord.category == category)
    ver_filter = (version or "").strip()
    if ver_filter and ver_filter != "全部":
        stmt = stmt.where(DocumentRecord.version == ver_filter)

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
        from app.services import pgvector_backend

        if pgvector_backend.is_pgvector_ready(get_engine()):
            session.flush()
            pgvector_backend.update_chunk_vectors_in_session(session, document_id, vectors)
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

    # 记录同文档已经入选的切片下标：相邻切片同时命中时，不再把对方重复拼进自己的邻域，
    # 避免 chunk #0 与 chunk #1 互相扩展把同一段原文塞给 LLM 两遍。
    selected_by_doc: dict[str, set[int]] = defaultdict(set)
    for hit in hits:
        doc_id = hit.get("document_id")
        if doc_id:
            selected_by_doc[doc_id].add(int(hit.get("chunk_index", 0)))

    expanded: list[dict] = []
    for hit in hits:
        item = dict(hit)
        doc_id = hit.get("document_id")
        idx = int(hit.get("chunk_index", 0))
        if not doc_id:
            item["expanded_content"] = hit.get("content", "")
            expanded.append(item)
            continue

        selected_indices = selected_by_doc[doc_id]
        hit_text = chunk_map.get((doc_id, idx)) or hit.get("content") or ""
        prevs: list[str] = []
        for o in range(1, window + 1):
            if (idx - o) in selected_indices:
                break
            prevs.append(chunk_map.get((doc_id, idx - o)) or "")
        nexts: list[str] = []
        for o in range(1, window + 1):
            if (idx + o) in selected_indices:
                break
            nexts.append(chunk_map.get((doc_id, idx + o)) or "")
        item["expanded_content"] = _stitch_window(hit_text, prevs, nexts, max_chars)
        expanded.append(item)
    return expanded


# 切片入库时带的上下文前缀，形如 ``[文档：xx | 章节：A > B]``（见 chunker._format_prefix）
_PREFIX_RE = re.compile(r"^\[(?:文档|章节)：[^\n]*\]\n")
# 判定 overlap 的最短公共长度：太短会把偶然相同的标点/虚词当成重叠误删
_MIN_OVERLAP = 8
_MAX_OVERLAP_SCAN = 600
_SENTENCE_BOUNDARIES = ("\n", "。", "！", "？", "；", ".", "!", "?", ";")


def _split_prefix(text: str) -> tuple[str, str]:
    text = (text or "").strip()
    match = _PREFIX_RE.match(text)
    if not match:
        return "", text
    return match.group(0).strip(), text[match.end():].strip()


def _overlap_len(left: str, right: str) -> int:
    """``left`` 的后缀与 ``right`` 的前缀的最长重叠长度（切分器 chunk_overlap 产生的重复）。"""
    limit = min(len(left), len(right), _MAX_OVERLAP_SCAN)
    for k in range(limit, _MIN_OVERLAP - 1, -1):
        if left.endswith(right[:k]):
            return k
    return 0


def _trim_head(text: str, limit: int) -> str:
    """从头截取不超过 ``limit`` 字符，尽量对齐到最近的换行或句末标点。"""
    if len(text) <= limit:
        return text
    head = text[:limit]
    min_keep = limit // 2
    for pos in range(limit - 1, min_keep - 1, -1):
        if head[pos] in _SENTENCE_BOUNDARIES:
            return head[: pos + 1].rstrip()
    return head


def _trim_tail(text: str, limit: int) -> str:
    """从尾截取不超过 ``limit`` 字符，尽量对齐到最近的换行或句末标点之后。"""
    if len(text) <= limit:
        return text
    tail = text[len(text) - limit :]
    max_drop = limit - (limit // 2)
    for pos in range(max_drop):
        if tail[pos] in _SENTENCE_BOUNDARIES:
            trimmed = tail[pos + 1 :].lstrip()
            if trimmed:
                return trimmed
    return tail


def _stitch_window(hit_text: str, prevs: list[str], nexts: list[str], max_chars: int) -> str:
    """以命中切片为中心拼接邻域上下文。

    旧实现把 ``前片 + 命中片 + 后片`` 拼好后从头截断 ``[:max_chars]``，
    chunk_size=800 时前片就吃掉大半预算，**命中片本身被截掉近一半、后片整片丢失**。

    现在的规则：
    1. 总输出长度（含前缀）严格不超过 ``max_chars``；
    2. 命中片**完整保留**（只有它自己超过可用预算时才截断它）；
    3. 同章节邻片剥掉重复的 ``[文档|章节]`` 前缀并去 overlap；
       跨章节邻片显式保留其章节头，避免把上一章尾部张冠李戴到命中章节下；
    4. 剩余预算由近及远、前后平分，并在截断邻片时尽量对齐到句末/换行边界。
    """
    prefix, hit_body = _split_prefix(hit_text)
    if max_chars <= 0:
        return hit_text
    prefix_cost = (len(prefix) + 1) if prefix else 0
    if prefix_cost >= max_chars:
        return hit_text[:max_chars]
    body_budget = max_chars - prefix_cost
    if len(hit_body) >= body_budget:
        return (f"{prefix}\n" if prefix else "") + hit_body[:body_budget]

    # 由近及远解析邻片并去 overlap：保留跨章节前缀，同章节前缀置空避免重复
    prev_items: list[tuple[str, str]] = []
    right = hit_body
    for raw in prevs:
        n_prefix, body = _split_prefix(raw)
        if not body:
            break
        cut = _overlap_len(body, right)
        body = body[: len(body) - cut].strip() if cut else body
        cross_prefix = n_prefix if (n_prefix and n_prefix != prefix) else ""
        prev_items.append((cross_prefix, body))
        right = body

    next_items: list[tuple[str, str]] = []
    left = hit_body
    for raw in nexts:
        n_prefix, body = _split_prefix(raw)
        if not body:
            break
        cut = _overlap_len(left, body)
        body = body[cut:].strip() if cut else body
        cross_prefix = n_prefix if (n_prefix and n_prefix != prefix) else ""
        next_items.append((cross_prefix, body))
        left = body

    budget = body_budget - len(hit_body)
    before: list[tuple[bool, str]] = []  # (is_cross_section, rendered_text)
    after: list[str] = []
    for i in range(max(len(prev_items), len(next_items))):
        # 同一距离上前后两片平分预算，一侧用不完的份额再让给另一侧
        sides: list[tuple[str, str, str, int]] = []
        for side, items in (("prev", prev_items), ("next", next_items)):
            if i >= len(items):
                continue
            n_prefix, body = items[i]
            if not body:
                continue
            hdr_len = (len(n_prefix) + 1) if n_prefix else 0
            sides.append((side, n_prefix, body, hdr_len + len(body)))
        usable = budget - len(sides)  # 每片预留 1 个换行符
        if not sides or usable <= 0:
            break
        share = usable // len(sides)
        takes = [min(total_len, share) for _, _, _, total_len in sides]
        spare = usable - sum(takes)
        for j, (_, _, _, total_len) in enumerate(sides):
            extra = min(total_len - takes[j], spare)
            takes[j] += extra
            spare -= extra
        for (side, n_prefix, body, _), take in zip(sides, takes):
            hdr_len = (len(n_prefix) + 1) if n_prefix else 0
            content_limit = take - hdr_len
            if content_limit <= 0:
                continue
            piece = _trim_tail(body, content_limit) if side == "prev" else _trim_head(body, content_limit)
            if not piece:
                continue
            rendered = f"{n_prefix}\n{piece}" if n_prefix else piece
            if side == "prev":
                before.insert(0, (bool(n_prefix), rendered))
            else:
                after.append(rendered)
            budget -= len(rendered) + 1

    # 若前片全部与命中片同章节（或无前片），把命中前缀放在最前；
    # 若存在跨章节前片，把命中前缀紧贴在命中片前，避免前片内容挂在命中章节抬头下。
    before_has_cross = any(is_cross for is_cross, _ in before)
    before_texts = [text for _, text in before]
    if before_has_cross:
        hit_block = f"{prefix}\n{hit_body}" if prefix else hit_body
        return "\n".join([*before_texts, hit_block, *after])
    merged = "\n".join([*before_texts, hit_body, *after])
    return f"{prefix}\n{merged}" if prefix else merged
