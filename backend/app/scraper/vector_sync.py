"""阵容去重与向量索引同步工具。

1. ``deduplicate_lineups()``：
   按 ``(归一化标题, 排序后的成员基础名元组, 血脉魔法)`` 对 ``lineups`` 表去重，
   自动保留信息最完整的一条（优先含阵容码、数值个体值、简介更长、投稿时间更新），
   删除其余重复行（``lineup_members`` 随外键级联清理）。

2. ``sync_lineups_to_vectors()``：
   将 ``lineups`` + ``lineup_members`` 渲染为带 Markdown 章节标题的结构化攻略文档，
   写入 ``documents`` / ``document_chunks``（``category='阵容攻略'``、``scope='public'``、
   ``source_label='lineup_sync'``），使对话模式的混合检索（BM25 + 向量 RRF）与
   五 Agent 流水线也能直接检索全部玩家投稿阵容。
   支持幂等重跑：同步前先清除旧的 ``source_label='lineup_sync'`` 文档再重建。
"""

from __future__ import annotations

import logging
from collections import defaultdict

from sqlalchemy import delete, select

from app.cache import bump_corpus_version
from app.config import SCOPE_PUBLIC
from app.db.domain_models import LineupMemberRecord, LineupRecord, PetRecord, SkillRecord
from app.db.models import DocumentRecord
from app.db.session import transaction
from app.services import documents as document_service

logger = logging.getLogger(__name__)

SOURCE_LABEL = "lineup_sync"
PETDEX_SOURCE_LABEL = "petdex_sync"


def _quality_score(lineup: LineupRecord, members: list[LineupMemberRecord]) -> tuple:
    """越大越优先保留：有阵容码 > 有数值个体值数 > 有技能数 > 简介长度 > 时间。"""
    iv_count = sum(1 for m in members if m.iv_config)
    skill_count = sum(len(m.skills or []) for m in members)
    return (
        1 if (lineup.import_code or "").strip() else 0,
        iv_count,
        skill_count,
        len((lineup.intro or "").strip()),
        (lineup.submitted_at or "").strip(),
        lineup.insert_seq,
    )


def deduplicate_lineups() -> dict[str, int]:
    """按内容签名去重 ``lineups`` 表，返回 ``{before, removed, after}``。"""
    with transaction() as session:
        lineups = session.execute(select(LineupRecord)).scalars().all()
        members_all = session.execute(select(LineupMemberRecord)).scalars().all()

    members_by_lineup: dict[str, list[LineupMemberRecord]] = defaultdict(list)
    for m in members_all:
        members_by_lineup[m.lineup_id].append(m)

    groups: dict[tuple, list[LineupRecord]] = defaultdict(list)
    for lu in lineups:
        sig = (
            (lu.title or "").strip().lower(),
            tuple(sorted(lu.member_names or [])),
            (lu.blood_magic or "").strip(),
        )
        groups[sig].append(lu)

    to_delete: list[str] = []
    for group in groups.values():
        if len(group) <= 1:
            continue
        ranked = sorted(
            group,
            key=lambda lu: _quality_score(lu, members_by_lineup.get(lu.id, [])),
            reverse=True,
        )
        for dup in ranked[1:]:
            to_delete.append(dup.id)

    if to_delete:
        with transaction() as session:
            session.execute(delete(LineupRecord).where(LineupRecord.id.in_(to_delete)))

    before = len(lineups)
    removed = len(to_delete)
    logger.info("阵容去重完成：去重前 %d 套，删除重复 %d 套，保留 %d 套", before, removed, before - removed)
    return {"before": before, "removed": removed, "after": before - removed}


def _render_lineup_md(lineup: LineupRecord, members: list[LineupMemberRecord]) -> str:
    lines = [
        f"## {lineup.title}（{(lineup.lineup_type or 'pvp').upper()}）",
        f"- 来源：{lineup.source or '玩家投稿'} | 投稿人：{lineup.author or '匿名'} | 日期：{lineup.submitted_at or '未知'}",
    ]
    if lineup.blood_magic:
        lines.append(f"- 血脉魔法：{lineup.blood_magic}")
    if lineup.intro:
        lines.append(f"- 搭配思路：{lineup.intro}")
    if lineup.import_code:
        lines.append(f"- 阵容码：`{lineup.import_code}`")
    lines.append("- 成员配置（玩家投稿，不代表对局使用率或强度排名）：")
    for m in sorted(members, key=lambda x: x.slot):
        parts = [f"  {m.slot}. **{m.pet_name}**"]
        if m.bloodline:
            parts.append(f"血脉：{m.bloodline}")
        if m.nature:
            parts.append(f"性格：{m.nature}")
        if m.talents:
            parts.append(f"个体方向：{'/'.join(m.talents)}")
        if m.skills:
            parts.append(f"技能：{'、'.join(m.skills)}")
        lines.append(" | ".join(parts))
    return "\n".join(lines)


def sync_lineups_to_vectors(
    *,
    owner: str = "admin",
    batch_size: int = 20,
) -> dict[str, int]:
    """将数据库全部阵容渲染为 Markdown 文档并同步进向量库（幂等）。"""
    with transaction() as session:
        lineups = (
            session.execute(
                select(LineupRecord).order_by(LineupRecord.submitted_at.desc(), LineupRecord.insert_seq.asc())
            )
            .scalars()
            .all()
        )
        members_all = session.execute(select(LineupMemberRecord)).scalars().all()

    members_by_lineup: dict[str, list[LineupMemberRecord]] = defaultdict(list)
    for m in members_all:
        members_by_lineup[m.lineup_id].append(m)

    # 先清理旧的自动同步文档（ON DELETE CASCADE 自动清切片）
    with transaction() as session:
        session.execute(delete(DocumentRecord).where(DocumentRecord.source_label == SOURCE_LABEL))
    bump_corpus_version()

    docs_ok = 0
    total_chunks = 0
    failed = 0
    last_error = ""

    for batch_idx, start in enumerate(range(0, len(lineups), batch_size), start=1):
        batch = lineups[start : start + batch_size]
        header = (
            f"# 洛克王国：世界 玩家投稿阵容合集（第 {batch_idx} 批）\n\n"
            "> 数据口径：以下阵容均来自玩家投稿，不代表对局使用率或强度排名。\n\n"
        )
        body = "\n\n".join(
            _render_lineup_md(lu, members_by_lineup.get(lu.id, [])) for lu in batch
        )
        content = header + body
        res = document_service.ingest_bytes(
            file_name=f"lineups_sync_batch_{batch_idx:02d}.md",
            file_bytes=content.encode("utf-8"),
            category="阵容攻略",
            title=f"玩家投稿阵容合集（第 {batch_idx} 批）",
            version="sync",
            source_label=SOURCE_LABEL,
            owner=owner,
            scope=SCOPE_PUBLIC,
        )
        if res["status"] == "success":
            docs_ok += 1
            total_chunks += int((res.get("document") or {}).get("chunk_count") or 0)
        else:
            failed += 1
            last_error = res.get("message") or ""
            # 嵌入服务不可用时立即中止，避免连续报错十几批
            if "嵌入失败" in last_error or "API Key" in last_error:
                break

    return {
        "lineups": len(lineups),
        "docs_ok": docs_ok,
        "chunks": total_chunks,
        "failed": failed,
        "error": last_error,
    }


def _render_pet_md(pet: PetRecord) -> str:
    st = pet.stats or {}
    attrs = " / ".join(pet.attributes or []) or "未知"
    ab = pet.ability or {}
    ab_str = f"{ab.get('name', '')}：{ab.get('description', '')}" if ab.get("name") else "无"
    form_str = f"（{pet.form}）" if pet.form else ""
    skills_preview = "、".join((pet.skill_names or [])[:12]) or "暂无"
    return (
        f"## {pet.name}{form_str}（#{pet.no}）\n"
        f"- 属性：{attrs}\n"
        f"- 种族值：总和 {pet.stats_total}（HP {st.get('hp', 0)} / 物攻 {st.get('atk', 0)} / "
        f"魔攻 {st.get('sp_atk', 0)} / 物防 {st.get('def', 0)} / 魔防 {st.get('sp_def', 0)} / 速度 {pet.stats_spd}）\n"
        f"- 特性：{ab_str}\n"
        f"- 代表可学技能：{skills_preview}"
    )


def _render_skill_md(skill: SkillRecord) -> str:
    return (
        f"## {skill.name}\n"
        f"- 属性：{skill.attribute or '无'} | 分类：{skill.category or '未知'} | "
        f"威力：{skill.power} | 能耗：{skill.cost}\n"
        f"- 效果：{skill.description or '无'}"
    )


def sync_petdex_to_vectors(
    *,
    owner: str = "admin",
    pet_batch_size: int = 40,
    skill_batch_size: int = 60,
) -> dict[str, int | str]:
    """将全部精灵图鉴与技能图鉴同步渲染进向量检索库（幂等）。

    使知识库检索（分类「精灵图鉴」「技能图鉴」）与对话模式混合检索也能直接命中
    最新同步的精灵与技能条目。
    """
    with transaction() as session:
        pets = (
            session.execute(select(PetRecord).order_by(PetRecord.no.asc(), PetRecord.name.asc(), PetRecord.form.asc()))
            .scalars()
            .all()
        )
        skills = (
            session.execute(select(SkillRecord).order_by(SkillRecord.name.asc()))
            .scalars()
            .all()
        )

    with transaction() as session:
        session.execute(delete(DocumentRecord).where(DocumentRecord.source_label == PETDEX_SOURCE_LABEL))
    bump_corpus_version()

    docs_ok = 0
    total_chunks = 0
    failed = 0
    last_error = ""

    # 1. 精灵图鉴分批入库
    for batch_idx, start in enumerate(range(0, len(pets), pet_batch_size), start=1):
        batch = pets[start : start + pet_batch_size]
        header = f"# 洛克王国：世界 精灵图鉴（第 {batch_idx} 批）\n\n"
        content = header + "\n\n".join(_render_pet_md(p) for p in batch)
        res = document_service.ingest_bytes(
            file_name=f"petdex_pets_batch_{batch_idx:02d}.md",
            file_bytes=content.encode("utf-8"),
            category="精灵图鉴",
            title=f"精灵图鉴合集（第 {batch_idx} 批）",
            version="sync",
            source_label=PETDEX_SOURCE_LABEL,
            owner=owner,
            scope=SCOPE_PUBLIC,
        )
        if res["status"] == "success":
            docs_ok += 1
            total_chunks += int((res.get("document") or {}).get("chunk_count") or 0)
        else:
            failed += 1
            last_error = res.get("message") or ""
            if "嵌入失败" in last_error or "API Key" in last_error:
                break

    # 2. 技能图鉴分批入库
    if not failed:
        for batch_idx, start in enumerate(range(0, len(skills), skill_batch_size), start=1):
            batch = skills[start : start + skill_batch_size]
            header = f"# 洛克王国：世界 技能图鉴（第 {batch_idx} 批）\n\n"
            content = header + "\n\n".join(_render_skill_md(s) for s in batch)
            res = document_service.ingest_bytes(
                file_name=f"petdex_skills_batch_{batch_idx:02d}.md",
                file_bytes=content.encode("utf-8"),
                category="技能图鉴",
                title=f"技能图鉴合集（第 {batch_idx} 批）",
                version="sync",
                source_label=PETDEX_SOURCE_LABEL,
                owner=owner,
                scope=SCOPE_PUBLIC,
            )
            if res["status"] == "success":
                docs_ok += 1
                total_chunks += int((res.get("document") or {}).get("chunk_count") or 0)
            else:
                failed += 1
                last_error = res.get("message") or ""
                if "嵌入失败" in last_error or "API Key" in last_error:
                    break

    return {
        "pets": len(pets),
        "skills": len(skills),
        "docs_ok": docs_ok,
        "chunks": total_chunks,
        "failed": failed,
        "error": last_error,
    }
