"""CRAG（Corrective Retrieval-Augmented Generation）证据置信度评估与自动纠错回退。

工作机制（经典三档判定）
------------------------
对本地检索得到的 ``hits`` 与结构化领域上下文 ``domain_context`` 做零额外 LLM 延迟的置信度评估：

1. **``correct``（证据充分）**：
   - 命中了结构化领域事实（图鉴/技能/克制/领域图谱），或
   - 顶部切片分数达到 ``CRAG_CORRECT_SCORE``（真实语义嵌入/精排）或词项覆盖率达到 ``CRAG_CORRECT_COVERAGE``。
   → 直接放行进入回答，零额外开销。

2. **``ambiguous``（证据偏弱/模糊）**：
   - 有少量本地命中，但分数与词项覆盖率均偏低。
   → 触发 **1 次去噪查询重写 + 本地重检**；若仍偏弱且用户显式打开了联网（``use_web=True``），
     自动触发带领域前缀的纠错联网补充。

3. **``incorrect``（无可用本地证据）**：
   - 本地切片与结构化事实均为空。
   → 先尝试去噪重写重检（挽回口语化问法导致的漏检）；若仍为空：
     - 用户开启了联网 → 自动触发纠错联网兜底；
     - 未开启联网 → 明确交给下游走「资料不足」安全拒答分支，绝不硬编。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from app.config import settings
from app.services.embeddings import is_degraded

# 口语化冗余前缀与后缀（去噪重写时剥离，提高 BM25 与向量召回）
_FILLER_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^(?:你好|您好|请问一下|请问|麻烦问一下|麻烦帮我|帮我查一下|帮我查查|帮我看看|帮我找一下|能告诉我|能不能告诉我|我想问一下|我想知道|想问下|求问|大佬请问)[，,、\s]*"),
    re.compile(r"[，,、\s]*(?:谢谢|感谢|拜托了|求助|在线等|急|可以吗|行吗|好吗|呢|呀|啊|吗)[？?！!。.\s]*$"),
    re.compile(r"(?:是什么|是怎么回事|怎么样的|有哪些|有什么区别|介绍一下|说明一下|讲一下|说说)"),
)
_CJK_RE = re.compile(r"[\u4e00-\u9fff]+")
_ASCII_RE = re.compile(r"[a-z0-9_]+")
_STOP_BIGRAMS = frozenset(
    {
        "什么", "怎么", "哪些", "如何", "可以", "请问", "一下", "一下",
        "这个", "那个", "有没有", "是否", "关于", "介绍", "说明", "帮助",
    }
)


@dataclass(slots=True)
class CragAssessment:
    grade: str  # "correct" | "ambiguous" | "incorrect"
    confidence: float
    reason: str
    top_score: float = 0.0
    lexical_coverage: float = 0.0
    has_domain_context: bool = False
    has_web: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "grade": self.grade,
            "confidence": round(self.confidence, 3),
            "reason": self.reason,
            "top_score": round(self.top_score, 4),
            "lexical_coverage": round(self.lexical_coverage, 3),
            "has_domain_context": self.has_domain_context,
            "has_web": self.has_web,
        }


def _query_terms(text: str) -> set[str]:
    """提取用于评估词项覆盖率的检索特征（中文 2-gram + 英文/数字词）。"""
    lowered = (text or "").lower()
    terms: set[str] = set()
    for seg in _CJK_RE.findall(lowered):
        if len(seg) == 1:
            terms.add(seg)
        else:
            for i in range(len(seg) - 1):
                bg = seg[i : i + 2]
                if bg not in _STOP_BIGRAMS:
                    terms.add(bg)
    for tok in _ASCII_RE.findall(lowered):
        if len(tok) >= 2:
            terms.add(tok)
    return terms


def compute_lexical_coverage(query: str, texts: list[str]) -> float:
    """计算查询核心词项在候选切片中的最高覆盖率（0.0 ~ 1.0）。"""
    q_terms = _query_terms(query)
    if not q_terms or not texts:
        return 0.0
    best = 0.0
    for content in texts:
        low = (content or "").lower()
        if not low:
            continue
        matched = sum(1 for t in q_terms if t in low)
        cov = matched / len(q_terms)
        if cov > best:
            best = cov
    return best


def simplify_query_for_retry(query: str) -> str:
    """去除口语化寒暄与问句填充词，生成更紧凑的纠错重检查询。"""
    cleaned = (query or "").strip()
    if not cleaned:
        return ""
    for pat in _FILLER_PATTERNS:
        cleaned = pat.sub(" ", cleaned).strip()
    cleaned = re.sub(r"[？?！!。，,、；;：:\s]+", " ", cleaned).strip()
    return cleaned if len(cleaned) >= 2 else (query or "").strip()


def build_web_fallback_query(query: str) -> str:
    """为联网兜底补齐游戏领域限定词，防止搜偏到无关内容。"""
    q = simplify_query_for_retry(query) or (query or "").strip()
    if not q:
        return ""
    if "洛克王国" not in q:
        return f"洛克王国 世界 {q}"
    return q


def filter_irrelevant_hits(
    query: str,
    hits: list[dict[str, Any]],
    *,
    min_lexical_in_degraded: float = 0.15,
) -> list[dict[str, Any]]:
    """CRAG 知识精炼（Knowledge Refinement）：剔除无相关性噪音切片。

    在 hash 伪嵌入降级模式下，向量余弦无语义意义，域外问题容易靠随机哈希撞出无关切片；
    此处剔除词项覆盖率低于阈值的纯噪音命中，防止下游产生幻觉。
    """
    if not hits:
        return []
    if not is_degraded():
        return hits
    q_terms = _query_terms(query)
    if not q_terms:
        return hits
    kept: list[dict[str, Any]] = []
    for hit in hits:
        content = str(hit.get("content") or "").lower()
        title = str(hit.get("title") or "").lower()
        haystack = f"{title}\n{content}"
        matched = sum(1 for t in q_terms if t in haystack)
        if (matched / len(q_terms)) >= min_lexical_in_degraded:
            kept.append(hit)
    return kept


def evaluate_evidence(
    query: str,
    hits: list[dict[str, Any]],
    *,
    domain_context: str = "",
    web_results: list[dict[str, Any]] | None = None,
) -> CragAssessment:
    """对当前本地检索结果与结构化领域事实做出 CRAG 三档置信度判定。"""
    has_domain = bool((domain_context or "").strip())
    has_web = bool(web_results)

    if not hits and not has_domain:
        return CragAssessment(
            grade="incorrect",
            confidence=0.0,
            reason="未命中任何本地切片与结构化领域数据",
            has_domain_context=False,
            has_web=has_web,
        )

    top_score = max((float(h.get("score") or 0.0) for h in hits), default=0.0)
    coverage = compute_lexical_coverage(
        query, [str(h.get("content") or "") for h in hits[:4]]
    )
    semantic_available = not is_degraded()

    # 结构化图鉴/技能/克制/图谱命中本身是 100% 精确事实
    if has_domain:
        conf = max(0.82, min(0.98, 0.75 + 0.25 * max(coverage, top_score if semantic_available else 0.0)))
        return CragAssessment(
            grade="correct",
            confidence=conf,
            reason="命中精确结构化图鉴/图谱事实",
            top_score=top_score,
            lexical_coverage=coverage,
            has_domain_context=True,
            has_web=has_web,
        )

    # 纯文档切片路径：综合语义分数（非 hash 降级时）与词项覆盖率
    score_ok = semantic_available and top_score >= float(settings.crag_correct_score)
    cov_ok = coverage >= float(settings.crag_correct_coverage)
    if score_ok or cov_ok:
        conf = max(
            top_score if semantic_available else 0.0,
            coverage,
        )
        return CragAssessment(
            grade="correct",
            confidence=min(0.99, max(0.65, conf)),
            reason="本地文档切片置信度达标",
            top_score=top_score,
            lexical_coverage=coverage,
            has_domain_context=False,
            has_web=has_web,
        )

    # 有命中但分数与覆盖率都偏低 -> ambiguous
    conf = max(top_score if semantic_available else 0.0, coverage)
    return CragAssessment(
        grade="ambiguous",
        confidence=min(0.6, max(0.1, conf)),
        reason="本地命中切片置信度偏低，建议触发重写重检或联网补充",
        top_score=top_score,
        lexical_coverage=coverage,
        has_domain_context=False,
        has_web=has_web,
    )
