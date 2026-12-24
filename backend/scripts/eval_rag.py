"""RAG 检索、领域图谱与 CRAG 拒答离线黄金评测脚本。

用法（在 backend/ 目录下运行）::

    # 1. 针对当前数据库（backend/.env）直接跑全量 30 题黄金评测
    python scripts/eval_rag.py

    # 2. 隔离沙箱模式（无需 PostgreSQL、无需外部 API Key，自动导入示例文档与种子数据）
    python scripts/eval_rag.py --isolated

    # 3. 导出 JSON 报告并设置最低综合通过率门槛（可用于 CI 卡点）
    python scripts/eval_rag.py --isolated --json-out data/eval_report.json --fail-under 0.85

评测指标
--------
- ``mechanism_qa``：Recall@K、MRR、关键词命中率（含 CRAG 去噪重写重检）
- ``pet_lookup``：结构化图鉴/属性克制事实命中率
- ``multihop_graph``：领域知识图谱 PPR 多跳候选命中率
- ``lineup_qa``：阵容混合检索 Recall@K
- ``unanswerable``：域外/无依据问题 CRAG 拒答准确率（防幻觉核心指标）
- 端到端检索延迟 P50 / P95（ms）
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import statistics
import sys
import time
from pathlib import Path
from typing import Any

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

DEFAULT_DATASET = BACKEND_DIR / "tests" / "eval" / "golden_dataset.json"


def _setup_isolated_env() -> Path:
    """构造完全隔离的临时 SQLite + hash 伪嵌入评测环境。"""
    tmp_dir = BACKEND_DIR / "data" / "eval-tmp"
    shutil.rmtree(tmp_dir, ignore_errors=True)
    tmp_dir.mkdir(parents=True, exist_ok=True)
    os.environ["DATABASE_URL"] = f"sqlite:///{(tmp_dir / 'eval.db').as_posix()}"
    os.environ["EMBEDDING_PROVIDER"] = "hash"
    os.environ["EMBEDDING_DIM"] = "256"
    os.environ["REDIS_URL"] = ""
    return tmp_dir


def _seed_isolated_db() -> None:
    from app.db.session import init_db
    from app.scraper import seed_loader, vector_sync
    from app.services import documents

    init_db()
    documents.seed_sample_documents(owner="admin")
    seed_loader.seed_all()
    vector_sync.sync_lineups_to_vectors(owner="admin", batch_size=30)


def _search_with_crag(query: str, *, category: str = "全部", top_k: int = 4) -> tuple[list[dict], str]:
    """执行混合检索 + CRAG 去噪重写重检，返回 ``(hits, crag_grade)``。"""
    from app.services import crag, roco_store, vector_store

    hits = vector_store.search(
        query=query,
        category=category,
        requester="admin",
        include_all=True,
        top_k=top_k,
    )
    hits = crag.filter_irrelevant_hits(query, hits)
    domain_ctx = roco_store.lookup_domain_context(query)
    assessment = crag.evaluate_evidence(query, hits, domain_context=domain_ctx)
    if assessment.grade != "correct":
        simplified = crag.simplify_query_for_retry(query)
        if simplified and simplified != query:
            retry_hits = vector_store.search(
                query=simplified,
                category=category,
                requester="admin",
                include_all=True,
                top_k=top_k,
            )
            retry_hits = crag.filter_irrelevant_hits(simplified, retry_hits)
            retry_assessment = crag.evaluate_evidence(simplified, retry_hits, domain_context=domain_ctx)
            if retry_hits and retry_assessment.confidence >= assessment.confidence:
                hits = retry_hits
                assessment = retry_assessment
    return hits, assessment.grade


def evaluate_dataset(dataset_path: Path, *, top_k: int = 4) -> dict[str, Any]:
    from app.services import crag, domain_graph, roco_store

    raw = json.loads(dataset_path.read_text(encoding="utf-8"))
    cases: list[dict[str, Any]] = raw.get("cases") or []

    results: list[dict[str, Any]] = []
    latencies_ms: list[float] = []
    by_cat: dict[str, list[dict[str, Any]]] = {}

    for case in cases:
        cid = case["id"]
        cat = case["category"]
        query = case["query"]
        t0 = time.perf_counter()

        passed = False
        rr = 0.0
        detail = ""

        if cat == "mechanism_qa":
            hits, grade = _search_with_crag(query, category="全部", top_k=top_k)
            exp_titles = case.get("expected_doc_titles") or []
            exp_kws = case.get("expected_keywords") or []
            for rank, h in enumerate(hits, start=1):
                if any(t in (h.get("title") or "") for t in exp_titles):
                    rr = 1.0 / rank
                    break
            joined = "\n".join(str(h.get("content") or "") for h in hits)
            kw_hit = all(kw in joined for kw in exp_kws) if exp_kws else True
            passed = rr > 0 and kw_hit
            detail = f"MRR={rr:.2f}, kw_ok={kw_hit}, grade={grade}, titles={[h.get('title') for h in hits[:2]]}"

        elif cat == "pet_lookup":
            ctx = roco_store.lookup_domain_context(query)
            exp_kws = case.get("expected_keywords") or []
            kw_hit = all(kw in ctx for kw in exp_kws)
            passed = bool(ctx) and kw_hit
            rr = 1.0 if passed else 0.0
            detail = f"ctx_len={len(ctx)}, kw_ok={kw_hit}"

        elif cat == "multihop_graph":
            gres = domain_graph.query_graph(query, top_pets=8, top_lineups=3)
            got_pets = [p["name"] for p in gres.get("pets") or []]
            exp_any = set(case.get("expected_any_pets") or [])
            min_cands = int(case.get("expected_min_candidates") or 1)
            hit_any = bool(exp_any & set(got_pets)) if exp_any else True
            passed = bool(gres.get("triggered")) and len(got_pets) >= min_cands and hit_any
            for rank, name in enumerate(got_pets, start=1):
                if name in exp_any:
                    rr = 1.0 / rank
                    break
            detail = f"top_pets={got_pets[:4]}, hit_any={hit_any}"

        elif cat == "lineup_qa":
            hits, grade = _search_with_crag(query, category="阵容攻略", top_k=top_k)
            exp_kws = case.get("expected_keywords") or []
            for rank, h in enumerate(hits, start=1):
                txt = str(h.get("content") or "")
                if any(kw in txt for kw in exp_kws):
                    rr = 1.0 / rank
                    break
            passed = rr > 0
            detail = f"MRR={rr:.2f}, hits={len(hits)}, grade={grade}"

        elif cat == "unanswerable":
            hits, grade = _search_with_crag(query, category="全部", top_k=top_k)
            ctx = roco_store.lookup_domain_context(query)
            assess = crag.evaluate_evidence(query, hits, domain_context=ctx)
            # 期望系统准确识别无依据（grade == incorrect 且无本地命中/领域事实）
            abstained = assess.grade == "incorrect" and not hits and not ctx
            passed = abstained
            rr = 1.0 if abstained else 0.0
            detail = f"grade={assess.grade}, hits={len(hits)}, has_domain={bool(ctx)}"

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        latencies_ms.append(elapsed_ms)

        row = {
            "id": cid,
            "category": cat,
            "passed": passed,
            "rr": round(rr, 3),
            "latency_ms": round(elapsed_ms, 2),
            "detail": detail,
        }
        results.append(row)
        by_cat.setdefault(cat, []).append(row)

    summary_by_cat: dict[str, dict[str, Any]] = {}
    for cat, rows in by_cat.items():
        n = len(rows)
        ok = sum(1 for r in rows if r["passed"])
        summary_by_cat[cat] = {
            "total": n,
            "passed": ok,
            "pass_rate": round(ok / n, 4) if n else 0.0,
            "mrr": round(sum(r["rr"] for r in rows) / n, 4) if n else 0.0,
        }

    total = len(results)
    passed_total = sum(1 for r in results if r["passed"])
    sorted_lat = sorted(latencies_ms)
    p50 = sorted_lat[len(sorted_lat) // 2] if sorted_lat else 0.0
    p95 = sorted_lat[min(len(sorted_lat) - 1, int(len(sorted_lat) * 0.95))] if sorted_lat else 0.0

    return {
        "dataset": str(dataset_path.name),
        "total": total,
        "passed": passed_total,
        "pass_rate": round(passed_total / total, 4) if total else 0.0,
        "avg_mrr": round(sum(r["rr"] for r in results) / total, 4) if total else 0.0,
        "latency_p50_ms": round(p50, 2),
        "latency_p95_ms": round(p95, 2),
        "latency_mean_ms": round(statistics.mean(latencies_ms), 2) if latencies_ms else 0.0,
        "by_category": summary_by_cat,
        "failed_cases": [r for r in results if not r["passed"]],
    }


def _print_report(report: dict[str, Any]) -> None:
    print(f"\n=== RAG 离线黄金评测报告 ({report['dataset']}) ===")
    print(
        f"总通过率: {report['passed']}/{report['total']} ({report['pass_rate']*100:.1f}%) | "
        f"平均 MRR: {report['avg_mrr']:.3f} | "
        f"延迟 P50={report['latency_p50_ms']:.1f}ms / P95={report['latency_p95_ms']:.1f}ms\n"
    )
    print(f"{'分类':<16} {'通过/总数':<12} {'通过率':<10} {'MRR':<8}")
    print("-" * 48)
    for cat, st in report["by_category"].items():
        print(f"{cat:<16} {st['passed']}/{st['total']:<10} {st['pass_rate']*100:>5.1f}%     {st['mrr']:.3f}")

    if report["failed_cases"]:
        print("\n未通过用例:")
        for fc in report["failed_cases"]:
            print(f"  - [{fc['id']}] ({fc['category']}) {fc['detail']}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="LKWG_RAG 离线黄金评测集运行器")
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET, help="评测集 JSON 路径")
    parser.add_argument("--top-k", type=int, default=4, help="检索 top_k（默认 4）")
    parser.add_argument("--isolated", action="store_true", help="使用隔离临时 SQLite 库（不依赖外部服务）")
    parser.add_argument("--json-out", type=Path, default=None, help="将详细评测结果写入 JSON 文件")
    parser.add_argument("--fail-under", type=float, default=0.0, help="最低通过率门槛（0~1），低于则返回码 1")
    args = parser.parse_args(argv)

    tmp_dir: Path | None = None
    if args.isolated:
        tmp_dir = _setup_isolated_env()

    try:
        if args.isolated:
            _seed_isolated_db()
        report = evaluate_dataset(args.dataset, top_k=args.top_k)
        _print_report(report)
        if args.json_out:
            args.json_out.parent.mkdir(parents=True, exist_ok=True)
            args.json_out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"\n报告已保存至: {args.json_out}")
        if args.fail_under > 0 and report["pass_rate"] < args.fail_under:
            print(f"\n[FAIL] 通过率 {report['pass_rate']:.2%} 低于门槛 {args.fail_under:.2%}")
            return 1
        return 0
    finally:
        if tmp_dir is not None:
            try:
                from app.db.session import get_engine

                get_engine().dispose()
            except Exception:
                pass
            shutil.rmtree(tmp_dir, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
