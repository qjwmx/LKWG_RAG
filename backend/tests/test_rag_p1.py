"""P1 RAG 质量修复的回归测试（#6–#15）。"""

from __future__ import annotations

from app.config import settings
from app.services import documents, embeddings, rag_graph, vector_store
from app.services.chunker import split_text
from app.services.parser import parse


def _ingest(name: str, text: str, *, version: str = "S4") -> str:
    res = documents.ingest_bytes(
        file_name=name,
        file_bytes=text.encode("utf-8"),
        category="阵容攻略",
        version=version,
        owner="admin",
        scope="public",
    )
    assert res["status"] == "success", res
    return res["document"]["id"]


# --------------------------------------------------------------------------- #6 & #7


def test_reviewer_checks_raw_context_not_summary(monkeypatch):
    captured: list = []

    class FakeReviewer:
        def invoke(self, messages):
            captured.extend(messages)
            return rag_graph.ReviewVerdict(
                verdict="pass", notes="", evidence_gaps=[], factual_issue=False
            )

    monkeypatch.setattr(rag_graph, "_structured", lambda _schema: FakeReviewer())
    monkeypatch.setattr(rag_graph, "get_stream_writer", lambda: (lambda _evt: None))

    state = rag_graph.initial_state("星陨倍率多少", "s1", "全部", "admin", True)
    state["answer"] = "星陨破防倍率为 2 倍。"
    state["analysis"] = "摘要里写成了 3 倍（错误摘要）"
    state["context"] = "[1] 标题：攻略（片段 #0）\n内容：原文明确写着星陨破防倍率为 2 倍。"

    res = rag_graph.reviewer(state)
    assert res["verdict"] == "pass"
    human_msg = captured[-1][1]
    assert "原文明确写着星陨破防倍率为 2 倍" in human_msg
    assert "摘要里写成了 3 倍" not in human_msg


def test_render_hits_keeps_full_chunk_beyond_600_chars():
    tail_marker = "尾部关键数值速度145"
    body = "前文铺垫" * 180 + tail_marker  # > 720 字
    rendered = rag_graph._render_hits(
        [{"title": "T", "category": "c", "version": "S4", "content": body}]
    )
    assert tail_marker in rendered


# --------------------------------------------------------------------------- #8


def test_researcher_backfill_handles_all_gaps_and_clears_state(monkeypatch):
    seen_topics: list[str] = []

    def fake_retrieve(_payload, topic):
        seen_topics.append(topic)
        return [
            {
                "document_id": f"doc-{len(seen_topics)}",
                "chunk_index": 0,
                "content": f"关于 {topic} 的攻略内容",
                "score": 0.9,
                "title": f"攻略{len(seen_topics)}",
                "category": "阵容攻略",
                "version": "S4",
                "file_name": "a.md",
            }
        ]

    class FakeFindingModel:
        def invoke(self, _messages):
            return rag_graph.Finding(
                unit_id="re0",
                topic="t",
                summary="已查到对应机制",
                evidence=["攻略1"],
            )

    monkeypatch.setattr(rag_graph, "_retrieve_for_unit", fake_retrieve)
    monkeypatch.setattr(rag_graph, "_structured", lambda _schema: FakeFindingModel())
    monkeypatch.setattr(rag_graph, "get_stream_writer", lambda: (lambda _evt: None))

    out = rag_graph.researcher(
        {
            "question": "原问题",
            "evidence_gaps": ["缺口一", "缺口二"],
            "category": "全部",
            "username": "admin",
            "is_admin": True,
        }
    )
    assert seen_topics == ["缺口一", "缺口二"]
    assert out["evidence_gaps"] == []
    assert len(out["findings"]) == 2
    assert {f["unit_id"] for f in out["findings"]} == {"re0", "re1"}

    # analyst 对已补证过的 topic 不应再报缺口
    state = rag_graph.initial_state("原问题", "s1", "全部", "admin", True)
    state["findings"] = [
        {"unit_id": "u0", "topic": "缺口一", "summary": "资料不足", "evidence": []},
        {"unit_id": "re0", "topic": "缺口一", "summary": "资料不足", "evidence": []},
    ]
    state["hits"] = out["hits"]
    analyzed = rag_graph.analyst(state)
    assert analyzed["evidence_gaps"] == []


def test_generate_emits_reset_before_rewrite(monkeypatch):
    events: list = []

    class FakeModel:
        def invoke(self, _messages):
            events.append("invoke")

            class Resp:
                content = "第二版正文"

            return Resp()

    monkeypatch.setattr(rag_graph, "get_chat_model", lambda **_kw: FakeModel())
    monkeypatch.setattr(rag_graph, "get_stream_writer", lambda: (lambda evt: events.append(evt)))

    state = rag_graph.initial_state("问", "s1", "全部", "admin", True)
    state["revision_count"] = 1
    state["review_notes"] = "请修正数值"
    res = rag_graph.generate(state)
    assert res["answer"] == "第二版正文"
    # reset 必须在 model.invoke 之前发出
    reset_idx = next(i for i, e in enumerate(events) if isinstance(e, dict) and e.get("type") == "reset")
    invoke_idx = events.index("invoke")
    assert reset_idx < invoke_idx


# --------------------------------------------------------------------------- #9


def test_csv_chunks_retain_column_headers():
    rows = ["精灵,属性,速度"] + [f"精灵{i},火,{100 + i}" for i in range(60)]
    csv_bytes = "\n".join(rows).encode("utf-8")
    normalized, suffix = parse("数值表.csv", csv_bytes)
    assert suffix == "csv"
    chunks = split_text(normalized, chunk_size=200, chunk_overlap=20, doc_title="数值表")
    assert len(chunks) >= 3
    # 即使切到最后一个切片，依然带有表头列名
    assert "精灵:" in chunks[-1] and "速度:" in chunks[-1]


# --------------------------------------------------------------------------- #10 & #11 & #12


def test_dedup_near_duplicates_skips_identical_body(client):
    body = "寂灭骨龙在 S4 赛季携带星陨与龙息技能时的先手压制思路非常强势。"
    _ingest("骨龙_副本1.md", body)
    # 末尾加一个空格让 sha256 不同但归一化正文完全一致，模拟不同版本/重复上传的同内容攻略
    _ingest("骨龙_副本2.md", body + "\n")
    _ingest("骨龙_补充.md", "寂灭骨龙配合冰系控场宠物可以形成 S4 双核阵容。")

    hits = vector_store.search("寂灭骨龙 S4", include_all=True, top_k=2)
    assert len(hits) == 2
    titles = [h["title"] for h in hits]
    assert "骨龙_补充" in titles, "精确重复的正文应被去重，腾出名额给补充文档"


def test_version_filter_in_vector_search(client):
    _ingest("旧攻略.md", "寂灭骨龙 S3 版本配招推荐星陨。", version="S3")
    _ingest("新攻略.md", "寂灭骨龙 S4 版本配招推荐星陨。", version="S4")

    s4_hits = vector_store.search("寂灭骨龙 星陨", include_all=True, top_k=4, version="S4")
    assert [h["title"] for h in s4_hits] == ["新攻略"]
    assert vector_store.count_searchable(include_all=True, version="S4") == 1
    assert vector_store.count_searchable(include_all=True, version="S5") == 0


def test_bm25_single_cjk_char_query_matches(client):
    _ingest("火系.md", "火系宠物擅长爆发输出与灼烧伤害。")
    _ingest("冰系.md", "冰系宠物擅长控场与冻结。")

    hits = vector_store.search("火", include_all=True, top_k=2)
    assert hits
    assert hits[0]["title"] == "火系"
    assert hits[0]["bm25_score"] > 0


# --------------------------------------------------------------------------- #13 & #14


def test_anaphora_detection_and_dispatch_uses_effective_question():
    assert not rag_graph._needs_contextualize("其他精灵怎么打火系？")
    assert not rag_graph._needs_contextualize("水系克制火系吗？")
    assert rag_graph._needs_contextualize("那水系呢？")
    assert rag_graph._needs_contextualize("冰系呢")
    assert rag_graph._needs_contextualize("它怕什么？")

    state = rag_graph.initial_state("它怕什么？", "s1", "全部", "admin", True)
    state["effective_question"] = "寂灭骨龙怕什么属性？"
    state["units"] = [{"unit_id": "u0", "topic": "寂灭骨龙弱点", "reason": "r"}]
    sends = rag_graph.dispatch_after_planner(state)
    assert sends[0].arg["question"] == "寂灭骨龙怕什么属性？"


def test_strip_history_answer_removes_references_and_truncates():
    raw = (
        "### 最终回答\n" + "正文内容" * 400
        + "\n\n### 引用文档\n1. 攻略A\n\n### 网络来源（未经验证）\n1. http://x"
    )
    cleaned = rag_graph._strip_history_answer(raw, max_chars=200)
    assert "### 引用文档" not in cleaned
    assert "### 网络来源" not in cleaned
    assert len(cleaned) <= 201  # 含截断省略号


# --------------------------------------------------------------------------- #15


def test_embedding_query_prefix_applied_and_busts_cache_label(monkeypatch):
    monkeypatch.setattr(settings, "embedding_query_prefix", "")
    label_plain = vector_store._embedding_model_label()

    monkeypatch.setattr(settings, "embedding_query_prefix", "query: ")
    label_prefixed = vector_store._embedding_model_label()
    assert label_prefixed != label_plain

    seen: list[str] = []
    provider = embeddings.OpenAICompatibleEmbedding(
        base_url="http://127.0.0.1:9999/v1",
        api_key="k",
        model="bge",
        label="test",
    )
    monkeypatch.setattr(provider, "embed_documents", lambda texts: (seen.extend(texts) or [[0.1] * 4]))
    provider.embed_query("火系克制什么")
    assert seen == ["query: 火系克制什么"]
