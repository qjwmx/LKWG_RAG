"""五 Agent 流水线公共基础设施。

``rag_graph``（对话模式，向量取证）与 ``strategy_graph``（攻略模式，结构化表取证）
共享同一套 Planner / Researcher / Analyst / Writer / Reviewer 骨架与模型构造逻辑。
把公共的 Schema、ChatOpenAI 工厂、结构化输出封装与流式文本提取集中在这里，
避免两张千行级图各自维护一份近似实现。
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

from app.config import settings


class ResearchUnit(BaseModel):
    """一个研究单元：Planner 拆解出来的可独立检索/研究的子问题。"""

    topic: str = Field(description="要研究的具体问题，一句话，必须可独立回答")
    reason: str = Field(description="为什么这个子问题对最终结论必要")


class ResearchPlan(BaseModel):
    """Planner 的结构化输出。"""

    brief: str = Field(description="把用户问题重述成具体、可执行的简报")
    units: list[ResearchUnit] = Field(description="拆解出的研究单元，2-4 个")


class ReviewVerdict(BaseModel):
    """Reviewer 裁决的公共模型。"""

    verdict: Literal["pass", "revise"] = Field(description="pass 表示可以定稿")
    notes: str = Field(default="", description="给 Writer 的修改意见")
    evidence_gaps: list[str] = Field(
        default_factory=list,
        description="证据缺口。非空且无法靠改写弥补时，会退回 Researcher 补证",
    )


def build_chat_model(
    *,
    tags: list[str] | None = None,
    temperature: float | None = None,
):
    """构造带可观测性回调与 nostream 标签支持的 ChatOpenAI 实例。

    - ``tags`` 必须挂在构造器上（``with_structured_output`` 会忽略 tags）；
    - ``LLM_HANDLER`` 是模块级单例，只在构造处绑定一次，避免 token 重复计数。
    """
    if not settings.llm_api_key:
        raise RuntimeError(
            "未配置 LLM_API_KEY，无法调用对话模型。请在 backend/.env 里填写。"
        )
    from langchain_openai import ChatOpenAI

    from app.observability import LLM_HANDLER

    return ChatOpenAI(
        model=settings.llm_model,
        base_url=settings.llm_base_url,
        api_key=settings.llm_api_key,
        temperature=settings.llm_temperature if temperature is None else temperature,
        tags=tags or [],
        callbacks=[LLM_HANDLER],
    )


def extract_chunk_text(chunk: Any) -> str:
    """从 LangChain AIMessageChunk 中提取纯文本内容（兼容字符串与多模态分段列表）。"""
    content = getattr(chunk, "content", "")
    if isinstance(content, list):
        return "".join(
            part.get("text", "") if isinstance(part, dict) else str(part)
            for part in content
        )
    return str(content) if content else ""


def format_llm_error(exc: Exception) -> str:
    """把上游模型 API 异常翻译成可读中文提示（保留核心错误码，不把原始字典甩给用户）。"""
    raw = str(exc)
    low = raw.lower()
    if "402" in raw or "insufficient balance" in low or "insufficient_balance" in low:
        return "对话模型 API 余额不足（HTTP 402），请给当前模型账户充值或在 backend/.env 中更换 LLM_API_KEY 后重试。"
    if "401" in raw or "authentication" in low or "invalid api key" in low or "incorrect api key" in low:
        return "对话模型 API Key 无效或已过期（HTTP 401），请检查 backend/.env 中的 LLM_API_KEY。"
    if "429" in raw or "rate limit" in low:
        return "对话模型请求过于频繁或触发限流（HTTP 429），请稍等几秒后重试。"
    if "timeout" in low or "timed out" in low or "connect" in low:
        return f"连接对话模型服务超时或失败，请检查网络/代理与 LLM_BASE_URL 配置（{type(exc).__name__}）。"
    return f"{type(exc).__name__}: {exc}"
