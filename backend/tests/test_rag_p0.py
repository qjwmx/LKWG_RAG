"""P0 检索质量修复的回归测试。

1. 邻域扩展不能截断命中切片本身；
2. 相关性门槛：无关切片不再被硬塞进 top_k；
3. 返回分数口径拆分，下游不按 score 重排；
4. 多研究单元结果去重 + 轮询合并；
5. 解析保留段落空行，代码块里的 # 不当标题。
"""

from __future__ import annotations

from app.services import documents, rag_graph, vector_store
from app.services.chunker import split_text
from app.services.parser import normalize_text


def _ingest(name: str, text: str) -> str:
    res = documents.ingest_bytes(
        file_name=name,
        file_bytes=text.encode("utf-8"),
        category="阵容攻略",
        owner="admin",
        scope="public",
    )
    assert res["status"] == "success", res
    return res["document"]["id"]


# --------------------------------------------------------------------------- 1. 邻域扩展


def test_stitch_window_keeps_full_hit_and_dedupes_prefix_and_overlap():
    prefix = "[文档：攻略 | 章节：配招]"
    prev_body = "甲" * 700 + "重叠的一句话在这里出现。"
    hit_body = "重叠的一句话在这里出现。" + "命中关键内容" * 100
    next_body = "乙" * 700
    out = vector_store._stitch_window(
        f"{prefix}\n{hit_body}",
        [f"{prefix}\n{prev_body}"],
        [f"{prefix}\n{next_body}"],
        max_chars=1200,
    )
    assert hit_body in out, "命中切片必须完整保留"
    assert out.count(prefix) == 1, "邻片的前缀不应重复出现"
    assert out.count("重叠的一句话在这里出现。") == 1, "overlap 应去重"
    assert out.startswith(prefix)
    # 预算按前后平分给邻片：两侧都应有内容，且总长（含前缀）严格不超过 max_chars
    assert "甲" in out and "乙" in out
    assert len(out) <= 1200


def test_stitch_window_cross_section_preserves_headers_and_sentence_boundary():
    p1 = "[文档：攻略 | 章节：第一章]"
    p2 = "[文档：攻略 | 章节：第二章]"
    p3 = "[文档：攻略 | 章节：第三章]"
    prev_text = f"{p1}\n前文第一句说明。前文第二句铺垫。前文第三句收尾。"
    hit_text = f"{p2}\n命中核心结论：星陨破防倍率为两倍。"
    next_text = f"{p3}\n后文第一句提醒。后文第二句补充。后文第三句很长很长。"

    out = vector_store._stitch_window(hit_text, [prev_text], [next_text], max_chars=140)
    assert len(out) <= 140
    # 跨章节时保留各自前缀，且第一章内容出现在第二章前缀之前（不会张冠李戴）
    assert p1 in out and p2 in out and p3 in out
    assert out.index(p1) < out.index(p2) < out.index(p3)
    assert "命中核心结论：星陨破防倍率为两倍。" in out
    # 后片截断尽量对齐到句号边界
    after_p3 = out.split(f"{p3}\n", 1)[1]
    assert after_p3.endswith("。")


def test_expand_skips_neighbor_already_in_selected_hits(client):
    long_doc = (
        "# 第一章\n\n" + ("段落甲内容。" * 45)
        + "\n\n# 第二章\n\n" + ("段落乙内容。" * 45)
        + "\n\n# 第三章\n\n" + ("段落丙内容。" * 45)
    )
    doc_id = _ingest("相邻测试.md", long_doc)
    chunks = vector_store.get_chunks(doc_id)
    assert len(chunks) >= 3
    hits = [
        {"document_id": doc_id, "chunk_index": 0, "content": chunks[0]["content"]},
        {"document_id": doc_id, "chunk_index": 1, "content": chunks[1]["content"]},
    ]
    expanded = vector_store.expand_hits_with_neighbors(hits, window=1, max_chars=2000)
    # #0 和 #1 都已入选，互不把对方重复拼入自己的邻域；#1 仍可扩展右侧未入选的 #2
    assert "段落乙内容" not in expanded[0]["expanded_content"]
    assert "段落甲内容" not in expanded[1]["expanded_content"]
    assert "段落丙内容" in expanded[1]["expanded_content"]


def test_neighbor_expansion_real_chunks_not_truncated(client):
    long_doc = (
        "# 第一章\n\n" + ("前文背景铺垫。" * 110)
        + "\n\n# 第二章\n\n" + ("关键机制：星陨破防倍率精确为两倍。" * 40)
        + "\n\n# 第三章\n\n" + ("后文收尾注意事项。" * 90)
    )
    doc_id = _ingest("长攻略2.md", long_doc)
    chunks = vector_store.get_chunks(doc_id)
    mid = next(c for c in chunks if "星陨破防" in c["content"] and c["chunk_index"] > 0)
    hit = {"document_id": doc_id, "chunk_index": mid["chunk_index"], "content": mid["content"]}
    expanded = vector_store.expand_hits_with_neighbors([hit], window=1, max_chars=1200)
    body = expanded[0]["expanded_content"]
    _, hit_body = vector_store._split_prefix(mid["content"])
    assert hit_body in body


# --------------------------------------------------------------------------- 2/3. 阈值与分数口径


def test_irrelevant_chunks_filtered_by_threshold(client, monkeypatch):
    _ingest("骨龙.md", "寂灭骨龙在 S4 赛季携带星陨与龙息技能时的先手压制思路。")
    _ingest("无关.md", "今天天气晴朗，适合出门散步和野餐。")
    # hash 伪嵌入默认跳过稠密阈值；这里强制开启一个很高的门槛来模拟真实语义嵌入
    monkeypatch.setattr(vector_store, "_effective_min_dense_score", lambda: 0.99)

    hits = vector_store.search("寂灭骨龙 星陨", include_all=True, top_k=4)
    assert [h["title"] for h in hits] == ["骨龙"], "只有词法覆盖足够的切片能越过门槛"

    assert vector_store.search("完全无关的量子物理问题", include_all=True, top_k=4) == []


def test_rerank_threshold_filters_even_single_candidate(client, monkeypatch):
    """单条候选在配置了 retrieval_min_rerank_score 时仍须走精排并接受阈值过滤。"""
    from app.config import settings

    _ingest("独苗.md", "寂灭骨龙在 S4 赛季携带星陨技能。")
    monkeypatch.setattr(settings, "rerank_api_url", "http://127.0.0.1:9999/v1/rerank")
    monkeypatch.setattr(settings, "rerank_model", "fake-rerank")
    monkeypatch.setattr(settings, "retrieval_min_rerank_score", 0.6)

    called = {"n": 0}

    class FakeResp:
        def raise_for_status(self):
            return None

        def json(self):
            return {"results": [{"index": 0, "relevance_score": 0.15}]}

    class FakeClient:
        def __init__(self, **_kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def post(self, *_args, **_kwargs):
            called["n"] += 1
            return FakeResp()

    monkeypatch.setattr(vector_store.httpx, "Client", FakeClient)
    hits = vector_store.search("寂灭骨龙", include_all=True, top_k=4)
    assert called["n"] == 1, "配了精排阈值时，单候选也必须调用精排"
    assert hits == [], "低于精排阈值的单候选应被过滤掉"


def test_graph_hits_no_evidence_when_threshold_filters_all(client, monkeypatch):
    """端到端验证：库里有文档但全被阈值过滤时，rag_graph 走 no_evidence 且不调 Writer LLM。"""
    from app.config import NO_EVIDENCE_MESSAGE

    _ingest("骨龙.md", "寂灭骨龙在 S4 赛季携带星陨与龙息技能时的先手压制思路。")
    monkeypatch.setattr(vector_store, "_effective_min_dense_score", lambda: 0.99)

    llm_calls = {"n": 0}

    def _boom(*_args, **_kwargs):
        llm_calls["n"] += 1
        raise AssertionError("无依据路径不应调用对话模型")

    monkeypatch.setattr(rag_graph, "get_chat_model", _boom)
    graph = rag_graph.build_graph()
    state = rag_graph.initial_state(
        question="巴黎埃菲尔铁塔的建造年份是多少",
        session_id="s-no-evidence",
        category="全部",
        username="admin",
        is_admin=True,
        fast_mode=True,
    )
    final = graph.invoke(state)
    assert final["domain_context"] == ""
    assert llm_calls["n"] == 0
    assert NO_EVIDENCE_MESSAGE in final["answer"]
    assert final["references"] == []


def test_search_hits_expose_score_breakdown(client):
    _ingest("骨龙.md", "寂灭骨龙在 S4 赛季携带星陨与龙息技能时的先手压制思路。")
    hits = vector_store.search("寂灭骨龙", include_all=True, top_k=2)
    assert hits
    first = hits[0]
    for key in ("rank", "score", "dense_score", "bm25_score", "lexical_coverage", "rrf_score", "rerank_score"):
        assert key in first
    assert first["rank"] == 1
    assert first["rerank_score"] is None


# --------------------------------------------------------------------------- 4. 多单元合并


def _hit(doc: str, idx: int, unit: str, score: float) -> dict:
    return {
        "document_id": doc,
        "chunk_index": idx,
        "unit_id": unit,
        "score": score,
        "content": f"{doc}-{idx}",
        "title": doc,
        "category": "c",
        "version": "v",
    }


def test_merge_hits_round_robin_and_dedupe():
    hits = [
        _hit("A", 0, "u0", 0.9),
        _hit("A", 1, "u0", 0.8),
        _hit("B", 0, "u0", 0.7),
        _hit("C", 0, "u1", 0.1),  # 分数低但属于另一个子问题
        _hit("A", 0, "u1", 0.95),  # 与 u0 重复
        _hit("D", 0, "u2", 0.2),
    ]
    merged = rag_graph._merge_hits(hits)
    keys = [(h["document_id"], h["chunk_index"]) for h in merged]
    assert keys == [("A", 0), ("C", 0), ("D", 0), ("A", 1), ("B", 0)]


def test_build_evidence_numbers_align_with_references(monkeypatch):
    monkeypatch.setattr(rag_graph.settings, "max_reference_documents", 2)
    monkeypatch.setattr(rag_graph.settings, "max_context_chunks", 6)
    monkeypatch.setattr(
        rag_graph.vector_store,
        "expand_hits_with_neighbors",
        lambda hits, **_: [dict(h, expanded_content=h["content"]) for h in hits],
    )
    hits = [_hit("A", 0, "u0", 0.1), _hit("B", 0, "u1", 0.9), _hit("A", 3, "u0", 0.1), _hit("C", 0, "u1", 0.99)]
    refs, context = rag_graph._build_evidence(hits)
    # 不按 score 重排：A 排名在前，C 因超出文档上限被排除
    assert [r["document_id"] for r in refs] == ["A", "B"]
    assert "C-0" not in context
    assert context.count("[1] 标题：A") == 2
    assert "[1] 标题：A（片段 #0）" in context
    assert "[1] 标题：A（片段 #3）" in context
    assert "[2] 标题：B（片段 #0）" in context
    assert "相似度得分" not in context


# --------------------------------------------------------------------------- 5. 解析与切分


def test_normalize_text_keeps_paragraph_breaks_and_indent():
    raw = "\ufeff第一段\r\n\r\n\r\n第二段  \r\n  - 子项\r\n"
    assert normalize_text(raw) == "第一段\n\n第二段\n  - 子项"


def test_chunker_ignores_hash_lines_inside_code_fence():
    text = (
        "# 配置\n\n"
        "说明文字。\n\n"
        "```python\n"
        "# 这是注释不是标题\n"
        "~~~  # 异种围栏不应提前闭合\n"
        "```not-a-close\n"
        "# 仍在代码块内\n"
        "```\n\n"
        "## 真正子标题\n\n"
        "子节正文。"
    )
    chunks = split_text(text, doc_title="T")
    assert len(chunks) == 2
    assert chunks[0].startswith("[文档：T | 章节：配置]")
    assert "# 这是注释不是标题" in chunks[0]
    assert "# 仍在代码块内" in chunks[0]
    assert chunks[1].startswith("[文档：T | 章节：配置 > 真正子标题]")
