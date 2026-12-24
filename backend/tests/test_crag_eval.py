"""CRAG 纠错检索回退与离线黄金评测集单元测试。"""

from __future__ import annotations

import json
from pathlib import Path

from app.services import crag, rag_graph, web_search


def test_crag_three_tier_grades():
    # 1. 无命中且无领域事实 -> incorrect
    a_empty = crag.evaluate_evidence("火星基地建设预算", [], domain_context="")
    assert a_empty.grade == "incorrect"
    assert a_empty.confidence == 0.0

    # 2. 有结构化领域事实 -> correct
    a_domain = crag.evaluate_evidence(
        "寂灭骨龙速度多少",
        [],
        domain_context="### 精灵图鉴：寂灭骨龙\n- 速度：110",
    )
    assert a_domain.grade == "correct"
    assert a_domain.has_domain_context is True
    assert a_domain.confidence >= 0.8

    # 3. 文档切片词项覆盖高 -> correct
    a_good = crag.evaluate_evidence(
        "双属性克制倍率",
        [{"content": "双属性精灵的克制倍率是相乘的，火打草冰是4倍。", "score": 0.3}],
    )
    assert a_good.grade == "correct"
    assert a_good.lexical_coverage >= 0.55

    # 4. 文档切片与查询几乎无关 -> ambiguous
    a_weak = crag.evaluate_evidence(
        "双属性克制倍率怎么计算",
        [{"content": "赛季活动将于下周五开启，欢迎玩家参与签到领奖。", "score": 0.1}],
    )
    assert a_weak.grade == "ambiguous"


def test_crag_query_simplification_and_web_query():
    simplified = crag.simplify_query_for_retry("请问一下，无属性参与克制倍率计算吗？谢谢")
    assert "请问" not in simplified
    assert "谢谢" not in simplified
    assert "无属性" in simplified

    web_q = crag.build_web_fallback_query("请问一下，新赛季冰系怎么打？")
    assert web_q.startswith("洛克王国 世界")
    assert "冰系" in web_q


def test_fast_retrieve_crag_retry_and_web_fallback(monkeypatch):
    """验证 fast_retrieve 的 CRAG 闭环：初检为空 -> 去噪重写重检 -> 仍弱且开启联网时自动触发 Tavily 兜底。"""
    search_calls: list[str] = []
    web_calls: list[str] = []

    def fake_retrieve(unit, query):
        search_calls.append(query)
        return []

    def fake_web_search(query):
        web_calls.append(query)
        return [{"title": "最新赛季冰系反制攻略", "url": "https://example.com/ice", "snippet": "火系与机械系可有效反制冰系"}]

    monkeypatch.setattr(rag_graph, "_retrieve_for_unit", fake_retrieve)
    monkeypatch.setattr(rag_graph, "get_stream_writer", lambda: (lambda _ev: None))
    monkeypatch.setattr(web_search, "is_configured", lambda: True)
    monkeypatch.setattr(web_search, "search", fake_web_search)

    # 场景 A：use_web=True -> 先做去噪重写重检，再触发 CRAG 联网兜底
    state_web = rag_graph.initial_state(
        question="请问一下，新版本冰系怎么打？谢谢",
        session_id="s-crag-1",
        category="全部",
        username="admin",
        is_admin=True,
        use_web=True,
        fast_mode=True,
    )
    state_web["precheck_count"] = 5
    out_web = rag_graph.fast_retrieve(state_web)
    assert len(search_calls) == 2  # 初检 + 去噪重写重检
    assert len(web_calls) == 1
    assert "洛克王国 世界" in web_calls[0]
    assert len(out_web.get("web_results") or []) == 1

    # 场景 B：use_web=False -> 绝不偷偷联网
    search_calls.clear()
    web_calls.clear()
    state_no_web = rag_graph.initial_state(
        question="请问一下，新版本冰系怎么打？谢谢",
        session_id="s-crag-2",
        category="全部",
        username="admin",
        is_admin=True,
        use_web=False,
        fast_mode=True,
    )
    state_no_web["precheck_count"] = 5
    out_no_web = rag_graph.fast_retrieve(state_no_web)
    assert len(search_calls) == 2
    assert web_calls == []
    assert not out_no_web.get("web_results")


def test_golden_dataset_schema():
    path = Path(__file__).resolve().parent / "eval" / "golden_dataset.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    cases = data["cases"]
    assert len(cases) == 30
    categories = {c["category"] for c in cases}
    assert categories == {"mechanism_qa", "pet_lookup", "multihop_graph", "lineup_qa", "unanswerable"}
    ids = [c["id"] for c in cases]
    assert len(ids) == len(set(ids))


def test_pgvector_backend_helpers_and_sqlite_graceful_skip():
    import numpy as np
    from app.services import pgvector_backend

    vec_str = pgvector_backend.format_halfvec(np.array([0.5, -1.25, 0.0], dtype=np.float32))
    assert vec_str == "[0.5,-1.25,0]"
    # 测试环境为 SQLite，pgvector 必须优雅跳过且返回 False
    assert pgvector_backend.is_pgvector_ready() is False
    assert pgvector_backend.ensure_pgvector_schema() is False

