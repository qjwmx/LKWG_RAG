"""领域轻量知识图谱检索 v2（HippoRAG 思路：技能/特性感知异构图 + 个性化 PageRank）。

为什么需要 v2（技能 + 特性 + 实战配招感知）
---------------------------------------------
在《洛克王国：世界》PvP 实战中，只看基础速度种族值（``stats_spd``）和本体属性远远不够：
1. **有效出手权（Effective Speed）**：先手技（``先手+1``）、提速技（如 ``速度+80``）、
   控速技（减速印记）以及提速/先手特性，能让中速精灵抢到先手或越过速度线；
2. **补盲技能克制（Off-Type Coverage）**：非本系精灵凭借高威力补盲攻击技（物攻/魔攻，
   威力 ≥ 70）同样能对目标属性打出 2x 克制；
3. **联防与战术功能标签（``tag:*``）**：减伤应对、回复续航、脱离中转、驱散净化、
   能量操控、免疫/天气等功能技能与特性决定一只精灵能否胜任联防或辅助位；
4. **实战常带 vs 图鉴可学双层权重**：从 ``lineup_members.skills`` 统计玩家投稿中的
   实战高频携带技能，其图谱边权重显著高于“图鉴里能学但实战没人带”的冷门技能。

本模块零 LLM 抽图成本，直接基于五张领域表在内存中构建异构图并缓存（热查询 ~10ms），
同时兼容 SQLite 与 PostgreSQL。

数据口径说明
------------
阵容共现与实战配招统计均来自玩家投稿，**不代表对局使用率或强度排名**；所有返回结果
与渲染文本均保留该声明。
"""

from __future__ import annotations

import logging
import math
import re
import threading
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Any

import numpy as np
from sqlalchemy import func, select

from app.cache.store import local_epoch
from app.db import (
    LineupMemberRecord,
    LineupRecord,
    PetRecord,
    SkillRecord,
    TypeMatchupRecord,
)
from app.db.session import get_engine, transaction
from app.domain.roco import ALL_TYPES, normalize_pet_name

logger = logging.getLogger(__name__)

DISCLAIMER_NOTICE = "图谱中的阵容共现与配招统计来自玩家投稿，不代表对局使用率或强度排名。"

# --------------------------------------------------------------------------- 意图与战术标签词表

_COUNTER_CUES = ("克制", "反制", "针对", "怎么打", "打得过", "联防", "挡", "抗", "怕", "弱点")
_SYNERGY_CUES = ("搭配", "配队", "队友", "组队", "阵容", "替补", "体系", "联动", "协同", "配合")
_TYPE_SUFFIXES = ("系", "属性")

# 8 类 PvP 战术功能标签：(标签名, 描述提取正则, 查询意图关键词)
_TACTICAL_TAG_SPECS: tuple[tuple[str, re.Pattern[str], tuple[str, ...]], ...] = (
    ("先手", re.compile(r"先手|先制|优先出手"), ("先手", "先制", "抢先手", "抢速", "收割")),
    ("提速控速", re.compile(r"速度\+|速度提升|提速|加速|减速"), ("提速", "加速", "控速", "减速", "高速")),
    ("减伤应对", re.compile(r"减伤|应对攻击|护盾"), ("减伤", "联防", "抗伤", "肉盾", "防御", "应对")),
    ("回复续航", re.compile(r"回复[^，。；]*生命|治疗|续航"), ("回复", "回血", "续航", "奶", "站场")),
    ("脱离中转", re.compile(r"自己脱离|替换入场|更换精灵|换入"), ("脱离", "中转", "换宠", "轮转")),
    ("驱散净化", re.compile(r"驱散|净化|清除敌方"), ("驱散", "净化", "清强化", "消强")),
    ("能量操控", re.compile(r"回复\d+能量|失去\d+能量|能耗-|能量\+"), ("能量", "回能", "控能", "扣能")),
    ("免疫天气", re.compile(r"免疫|天气"), ("免疫", "天气", "雨天", "防秒杀")),
)

# 数值条件与技能数值提取正则
_SPEED_RE_1 = re.compile(r"(?:速度线|速度|spd)\s*(?:>=|≥|>|超过|大于|高于|不低于|至少|达到)?\s*(\d{2,3})", re.I)
_SPEED_RE_2 = re.compile(r"(\d{2,3})\s*(?:以上|及以上|\+)?\s*(?:速度|速)")
_TOTAL_RE_1 = re.compile(r"(?:总种族值|种族值总和|种族值|总和)\s*(?:>=|≥|>|超过|大于|高于|不低于|至少|达到)?\s*(\d{3})")
_TOTAL_RE_2 = re.compile(r"(\d{3})\s*(?:以上|及以上|\+)?\s*(?:种族值|总和)")
_SKILL_SPD_BOOST_RE = re.compile(r"速度\+(\d{1,3})(%)?")

# 补盲攻击技门槛
_COVERAGE_MIN_POWER = 70
_OFFENSIVE_CATEGORIES = frozenset({"物攻", "魔攻"})
# 具备「先手+1」等价于在速度线上获得额外出手权折算（用于有效速度越线判断）
_PRIORITY_EQUIV_SPD_BONUS = 35


def _extract_tags_from_text(text: str) -> set[str]:
    if not text:
        return set()
    return {tag for tag, pat, _ in _TACTICAL_TAG_SPECS if pat.search(text)}


def _extract_speed_boost(text: str, base_spd: int = 100) -> int:
    """从技能或特性文案中估算提速数值（如「速度+80」-> 80，「速度+50%」-> int(base*0.5)）。"""
    if not text:
        return 0
    best = 0
    for m in _SKILL_SPD_BOOST_RE.finditer(text):
        val = int(m.group(1))
        if m.group(2) == "%":
            est = int(round(base_spd * val / 100.0))
        else:
            est = val
        if est > best:
            best = est
    return best


@dataclass(slots=True)
class _DomainGraph:
    """不可变内存领域知识图谱快照（构建后只读，线程安全）。"""

    node_to_idx: dict[str, int]
    idx_to_node: list[str]
    # 稀疏有向边（src_idx -> dst_idx，已按出度归一化权重用于 PPR）
    edge_src: np.ndarray
    edge_dst: np.ndarray
    edge_prob: np.ndarray

    # 实体元数据
    pets: dict[str, dict[str, Any]]
    skills: dict[str, dict[str, Any]]
    lineups: dict[str, dict[str, Any]]
    # 属性克制与抵抗索引
    strong_against: dict[str, set[str]]
    weak_to: dict[str, set[str]]
    resists: dict[str, set[str]]
    # 精灵共现统计：co_occur[pet_a][pet_b] = 共现阵容数
    co_occur: dict[str, Counter[str]]
    # 精灵参与的阵容 id 列表
    pet_lineups: dict[str, list[str]]
    # 精灵在玩家投稿中的实战技能携带频次：pet_skill_usage[pet][skill] = 出现套数
    pet_skill_usage: dict[str, Counter[str]]
    # 技能 -> 可学精灵集合
    skill_pets: dict[str, set[str]]
    # 技能 -> 战术标签集合
    skill_tags: dict[str, set[str]]
    # 精灵 -> 战术标签 -> 来源说明列表（优先实战常带技能与特性）
    pet_tag_sources: dict[str, dict[str, list[str]]]
    # 按长度降序预排好的实体名，加速查询匹配
    pet_names_desc: list[str]
    skill_names_desc: list[str]


_cache_lock = threading.Lock()
_graph_cache: dict[tuple[int, int, int, int, int, int], _DomainGraph] = {}
_MAX_CACHE_ENTRIES = 4


def invalidate_graph_cache() -> None:
    """清空图谱缓存（在爬虫导入、去重或种子重建后调用）。"""
    with _cache_lock:
        _graph_cache.clear()


def _table_signature() -> tuple[int, int, int, int]:
    """轻量表计数签名：用于判断领域表是否发生变化，避免读到陈旧图谱。"""
    with transaction() as session:
        pets_n = int(session.execute(select(func.count()).select_from(PetRecord)).scalar() or 0)
        skills_n = int(session.execute(select(func.count()).select_from(SkillRecord)).scalar() or 0)
        lineups_n = int(session.execute(select(func.count()).select_from(LineupRecord)).scalar() or 0)
        matchups_n = int(
            session.execute(select(func.count()).select_from(TypeMatchupRecord)).scalar() or 0
        )
    return (pets_n, skills_n, lineups_n, matchups_n)


def _get_graph() -> _DomainGraph:
    """获取当前数据库对应的领域知识图谱（命中缓存时 O(1) 返回）。"""
    sig = _table_signature()
    key = (id(get_engine()), local_epoch(), *sig)
    with _cache_lock:
        cached = _graph_cache.get(key)
        if cached is not None:
            return cached

    graph = _build_graph()
    with _cache_lock:
        if len(_graph_cache) >= _MAX_CACHE_ENTRIES:
            _graph_cache.clear()
        _graph_cache[key] = graph
    return graph


def _build_graph() -> _DomainGraph:
    """从五张领域表构建技能/特性感知异构图与 PPR 转移矩阵。"""
    with transaction() as session:
        pet_rows = session.execute(select(PetRecord).order_by(PetRecord.no.asc())).scalars().all()
        skill_rows = session.execute(select(SkillRecord)).scalars().all()
        matchup_rows = session.execute(select(TypeMatchupRecord)).scalars().all()
        lineup_rows = session.execute(select(LineupRecord)).scalars().all()
        member_rows = session.execute(select(LineupMemberRecord)).scalars().all()

    node_to_idx: dict[str, int] = {}
    idx_to_node: list[str] = []
    weighted_adj: dict[int, dict[int, float]] = defaultdict(lambda: defaultdict(float))

    def ensure_node(node_id: str) -> int:
        idx = node_to_idx.get(node_id)
        if idx is None:
            idx = len(idx_to_node)
            node_to_idx[node_id] = idx
            idx_to_node.append(node_id)
        return idx

    def add_edge(src_id: str, dst_id: str, weight: float) -> None:
        if weight <= 0:
            return
        u = ensure_node(src_id)
        v = ensure_node(dst_id)
        weighted_adj[u][v] += weight

    # 1. 先解析技能节点与战术标签（后续精灵建边要用到技能属性/威力/标签）
    skills: dict[str, dict[str, Any]] = {}
    skill_tags: dict[str, set[str]] = {}
    for row in skill_rows:
        if not row.name:
            continue
        desc = row.description or ""
        tags = _extract_tags_from_text(desc)
        power = int(row.power or 0)
        cat = row.category or ""
        attr = row.attribute or ""
        skills[row.name] = {
            "name": row.name,
            "attribute": attr,
            "category": cat,
            "power": power,
            "cost": int(row.cost or 0),
            "description": desc,
            "tags": tags,
            "is_coverage": cat in _OFFENSIVE_CATEGORIES and power >= _COVERAGE_MIN_POWER and bool(attr and attr != "无"),
        }
        skill_tags[row.name] = tags
        s_node = f"skill:{row.name}"
        ensure_node(s_node)
        if attr and attr != "无":
            t_node = f"type:{attr}"
            # 高威力攻击技与属性双向强连接，使 PPR 能沿 type -> skill -> pet 发现补盲打击手
            if skills[row.name]["is_coverage"]:
                add_edge(s_node, t_node, 0.95)
                add_edge(t_node, s_node, 0.90)
            else:
                add_edge(s_node, t_node, 0.40)
                add_edge(t_node, s_node, 0.20)
        for tag in tags:
            tag_node = f"tag:{tag}"
            add_edge(s_node, tag_node, 0.85)
            add_edge(tag_node, s_node, 0.85)

    # 2. 先统计阵容成员与实战技能携带频次（用于给 pet <-> skill 边分层加权）
    lineups: dict[str, dict[str, Any]] = {}
    lineup_members_map: dict[str, list[str]] = defaultdict(list)
    pet_skill_usage: dict[str, Counter[str]] = defaultdict(Counter)

    for m in member_rows:
        base = normalize_pet_name(m.pet_base_name or m.pet_name)
        if not base:
            continue
        lineup_members_map[m.lineup_id].append(base)
        for sname in m.skills or []:
            if sname:
                pet_skill_usage[base][sname] += 1

    # 3. 精灵节点 + 属性/技能（双层权重）/特性标签/有效速度画像
    pets: dict[str, dict[str, Any]] = {}
    skill_pets: dict[str, set[str]] = defaultdict(set)
    pet_tag_sources: dict[str, dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))

    for row in pet_rows:
        base = normalize_pet_name(row.name)
        if not base or base in pets:
            continue
        attrs = [a for a in (row.attributes or []) if a and a != "无"]
        stats = row.stats or {}
        base_spd = int(row.stats_spd or stats.get("spd") or 0)
        stats_total = int(row.stats_total or stats.get("total") or 0)
        ability = row.ability or {}
        ability_name = str(ability.get("name") or "").strip()
        ability_desc = str(ability.get("description") or "").strip()

        # 合并图鉴可学技能与实战携带技能
        used_counter = pet_skill_usage.get(base, Counter())
        all_skill_names = list(dict.fromkeys([*(row.skill_names or []), *used_counter.keys()]))

        p_node = f"pet:{base}"
        ensure_node(p_node)
        for attr in attrs:
            t_node = f"type:{attr}"
            add_edge(p_node, t_node, 1.0)
            add_edge(t_node, p_node, 0.5)

        # 特性战术标签与速度加成
        ab_tags = _extract_tags_from_text(ability_desc)
        max_spd_boost = _extract_speed_boost(ability_desc, base_spd)
        has_priority = "先手" in ab_tags
        priority_sources: list[str] = []
        speed_boost_sources: list[tuple[str, int]] = []

        if has_priority and ability_name:
            priority_sources.append(f"特性「{ability_name}」")
        if max_spd_boost > 0 and ability_name:
            speed_boost_sources.append((f"特性「{ability_name}」", max_spd_boost))

        for tag in ab_tags:
            add_edge(p_node, f"tag:{tag}", 1.1)
            add_edge(f"tag:{tag}", p_node, 1.1)
            if ability_name:
                pet_tag_sources[base][tag].append(f"特性「{ability_name}」")

        # 技能边（实战常带强权重 vs 图鉴可学基础权重）
        for sname in all_skill_names:
            if not sname:
                continue
            skill_pets[sname].add(base)
            s_node = f"skill:{sname}"
            used_cnt = used_counter.get(sname, 0)
            if used_cnt > 0:
                w_ps = 1.15 + math.log1p(used_cnt)
                w_sp = 1.25 + math.log1p(used_cnt)
            else:
                w_ps = 0.35
                w_sp = 0.50
            add_edge(p_node, s_node, w_ps)
            add_edge(s_node, p_node, w_sp)

            sk = skills.get(sname)
            if not sk:
                continue
            sk_tags = sk["tags"]
            tag_label = f"实战常带「{sname}」({used_cnt}套)" if used_cnt > 0 else f"技能「{sname}」"
            for tag in sk_tags:
                # 实战常带的功能技直接给精灵挂直连边，增强功能型检索命中率
                if used_cnt > 0:
                    add_edge(p_node, f"tag:{tag}", 0.9)
                    add_edge(f"tag:{tag}", p_node, 0.9)
                pet_tag_sources[base][tag].append(tag_label)

            if "先手" in sk_tags:
                has_priority = True
                priority_sources.append(tag_label)
            boost = _extract_speed_boost(sk["description"], base_spd)
            if boost > 0:
                speed_boost_sources.append((tag_label, boost))
                if boost > max_spd_boost:
                    max_spd_boost = boost

        # 排序：实战常带与高加成优先
        speed_boost_sources.sort(key=lambda item: ("实战常带" in item[0], item[1]), reverse=True)
        priority_sources.sort(key=lambda label: ("实战常带" in label or "特性" in label), reverse=True)
        effective_spd = base_spd + max_spd_boost + (_PRIORITY_EQUIV_SPD_BONUS if has_priority else 0)

        pets[base] = {
            "no": row.no,
            "name": base,
            "attributes": attrs,
            "stats": stats,
            "stats_total": stats_total,
            "stats_spd": base_spd,
            "effective_spd": effective_spd,
            "has_priority": has_priority,
            "priority_sources": priority_sources[:3],
            "speed_boost_sources": speed_boost_sources[:3],
            "ability": ability,
            "skill_names": all_skill_names,
            "image_url": row.image_url or "",
        }

    # 4. 属性克制矩阵边
    strong_against: dict[str, set[str]] = defaultdict(set)
    weak_to: dict[str, set[str]] = defaultdict(set)
    resists: dict[str, set[str]] = defaultdict(set)
    for row in matchup_rows:
        atk, dfn, mul = row.attack_type, row.defend_type, float(row.multiplier)
        if not atk or not dfn or atk == "无" or dfn == "无":
            continue
        if mul >= 2.0:
            strong_against[atk].add(dfn)
            weak_to[dfn].add(atk)
            add_edge(f"type:{atk}", f"type:{dfn}", 1.2)
            add_edge(f"type:{dfn}", f"type:{atk}", 0.8)
        elif mul <= 0.5:
            resists[dfn].add(atk)
            add_edge(f"type:{dfn}", f"type:{atk}", 0.6)

    # 5. 阵容节点与精灵共现边
    co_occur: dict[str, Counter[str]] = defaultdict(Counter)
    pet_lineups: dict[str, list[str]] = defaultdict(list)

    for row in lineup_rows:
        members = list(
            dict.fromkeys(
                lineup_members_map.get(row.id)
                or [normalize_pet_name(n) for n in (row.member_names or []) if n]
            )
        )
        lineups[row.id] = {
            "id": row.id,
            "title": row.title,
            "lineup_type": row.lineup_type,
            "author": row.author,
            "blood_magic": row.blood_magic,
            "submitted_at": row.submitted_at,
            "member_names": members,
        }
        l_node = f"lineup:{row.id}"
        ensure_node(l_node)
        for m in members:
            p_node = f"pet:{m}"
            pet_lineups[m].append(row.id)
            add_edge(p_node, l_node, 1.1)
            add_edge(l_node, p_node, 1.1)
        for i, m1 in enumerate(members):
            for m2 in members[i + 1 :]:
                co_occur[m1][m2] += 1
                co_occur[m2][m1] += 1

    for p1, counter in co_occur.items():
        for p2, cnt in counter.items():
            w = 1.0 + math.log1p(cnt)
            add_edge(f"pet:{p1}", f"pet:{p2}", w)

    # 6. 转为紧凑 numpy 边数组（按源节点出度归一化）
    src_list: list[int] = []
    dst_list: list[int] = []
    prob_list: list[float] = []
    for u, nbrs in weighted_adj.items():
        total_w = sum(nbrs.values())
        if total_w <= 0:
            continue
        inv = 1.0 / total_w
        for v, w in nbrs.items():
            src_list.append(u)
            dst_list.append(v)
            prob_list.append(w * inv)

    edge_src = np.asarray(src_list, dtype=np.int32)
    edge_dst = np.asarray(dst_list, dtype=np.int32)
    edge_prob = np.asarray(prob_list, dtype=np.float32)

    pet_names_desc = sorted((n for n in pets if len(n) >= 2), key=len, reverse=True)
    skill_names_desc = sorted((n for n in skills if len(n) >= 2), key=len, reverse=True)

    return _DomainGraph(
        node_to_idx=node_to_idx,
        idx_to_node=idx_to_node,
        edge_src=edge_src,
        edge_dst=edge_dst,
        edge_prob=edge_prob,
        pets=pets,
        skills=skills,
        lineups=lineups,
        strong_against=dict(strong_against),
        weak_to=dict(weak_to),
        resists=dict(resists),
        co_occur=dict(co_occur),
        pet_lineups=dict(pet_lineups),
        pet_skill_usage=dict(pet_skill_usage),
        skill_pets=dict(skill_pets),
        skill_tags=skill_tags,
        pet_tag_sources={k: dict(v) for k, v in pet_tag_sources.items()},
        pet_names_desc=pet_names_desc,
        skill_names_desc=skill_names_desc,
    )


# --------------------------------------------------------------------------- 查询解析与意图提取


@dataclass(slots=True)
class QueryIntent:
    pets: list[str] = field(default_factory=list)
    skills: list[str] = field(default_factory=list)
    types: list[str] = field(default_factory=list)
    tactical_tags: list[str] = field(default_factory=list)
    counter_types: list[str] = field(default_factory=list)
    counter_pets: list[str] = field(default_factory=list)
    synergy_pets: list[str] = field(default_factory=list)
    has_counter_intent: bool = False
    has_synergy_intent: bool = False
    min_speed: int = 0
    min_total: int = 0

    @property
    def has_any_signal(self) -> bool:
        return bool(
            self.pets
            or self.skills
            or self.types
            or self.tactical_tags
            or self.min_speed
            or self.min_total
        )


def _local_has_cue(text: str, needle: str, cues: tuple[str, ...], window: int = 10) -> bool:
    pos = text.find(needle)
    if pos < 0:
        return False
    left = max(0, pos - window)
    right = min(len(text), pos + len(needle) + window)
    snippet = text[left:right]
    return any(cue in snippet for cue in cues)


def parse_query_intent(
    query: str,
    graph: _DomainGraph,
    *,
    target_pet: str = "",
) -> QueryIntent:
    """从自然语言问题中提取图谱种子实体、战术功能标签、克制/协同角色与数值门槛。"""
    text = (query or "").strip()
    intent = QueryIntent()
    if not text and not target_pet:
        return intent

    intent.has_counter_intent = any(cue in text for cue in _COUNTER_CUES)
    intent.has_synergy_intent = any(cue in text for cue in _SYNERGY_CUES)

    # 1. 提取精灵（最长优先）
    if target_pet:
        norm = normalize_pet_name(target_pet)
        if norm in graph.pets:
            intent.pets.append(norm)
            intent.synergy_pets.append(norm)

    for name in graph.pet_names_desc:
        if name in text and name not in intent.pets:
            intent.pets.append(name)
            if len(intent.pets) >= 4:
                break

    # 2. 提取技能（排除已命中的精灵名）
    for sname in graph.skill_names_desc:
        if sname in text and sname not in intent.pets and sname not in intent.skills:
            intent.skills.append(sname)
            if len(intent.skills) >= 3:
                break

    # 3. 提取属性（必须带「系」或「属性」后缀）
    for t in ALL_TYPES:
        if t == "无":
            continue
        if any(f"{t}{suf}" in text for suf in _TYPE_SUFFIXES):
            intent.types.append(t)

    # 4. 提取战术功能标签（先手 / 提速控速 / 减伤应对 / 回复续航 / 脱离中转 / 驱散净化 / 能量操控 / 免疫天气）
    for tag, _, query_cues in _TACTICAL_TAG_SPECS:
        if any(cue in text for cue in query_cues):
            intent.tactical_tags.append(tag)

    # 5. 区分局部语义角色：针对对象 vs 协同锚点
    for t in intent.types:
        token = f"{t}系" if f"{t}系" in text else f"{t}属性"
        if _local_has_cue(text, token, _COUNTER_CUES) or (
            intent.has_counter_intent and not _local_has_cue(text, token, _SYNERGY_CUES)
        ):
            intent.counter_types.append(t)

    for p in intent.pets:
        if p in intent.synergy_pets:
            continue
        if _local_has_cue(text, p, _COUNTER_CUES) and not _local_has_cue(text, p, _SYNERGY_CUES):
            intent.counter_pets.append(p)
        elif _local_has_cue(text, p, _SYNERGY_CUES) or intent.has_synergy_intent:
            intent.synergy_pets.append(p)
        elif intent.has_counter_intent:
            intent.counter_pets.append(p)
        else:
            intent.synergy_pets.append(p)

    # 6. 提取数值过滤条件（速度线 / 种族值总和）
    m_spd = _SPEED_RE_1.search(text) or _SPEED_RE_2.search(text)
    if m_spd:
        intent.min_speed = int(m_spd.group(1))
    elif "高速" in text and (intent.pets or intent.types or intent.skills or intent.tactical_tags):
        intent.min_speed = 115

    m_tot = _TOTAL_RE_1.search(text) or _TOTAL_RE_2.search(text)
    if m_tot:
        intent.min_total = int(m_tot.group(1))

    return intent


# --------------------------------------------------------------------------- PPR 多跳检索核心


def _run_ppr(
    graph: _DomainGraph,
    seed_weights: dict[str, float],
    *,
    alpha: float = 0.25,
    iterations: int = 15,
) -> np.ndarray:
    """运行个性化 PageRank（Personalized PageRank）。"""
    n = len(graph.idx_to_node)
    if n == 0 or not seed_weights:
        return np.zeros(n, dtype=np.float32)

    p = np.zeros(n, dtype=np.float32)
    for node_id, w in seed_weights.items():
        idx = graph.node_to_idx.get(node_id)
        if idx is not None and w > 0:
            p[idx] += float(w)

    total = float(p.sum())
    if total <= 0:
        return np.zeros(n, dtype=np.float32)
    p /= total

    r = p.copy()
    if graph.edge_src.size == 0:
        return r

    one_minus_alpha = float(1.0 - alpha)
    for _ in range(iterations):
        nxt = alpha * p
        contrib = (r[graph.edge_src] * graph.edge_prob) * one_minus_alpha
        np.add.at(nxt, graph.edge_dst, contrib)
        r = nxt
    return r


def _collect_counter_targets(intent: QueryIntent, graph: _DomainGraph) -> set[str]:
    targets = set(intent.counter_types)
    for p in intent.counter_pets:
        pet_info = graph.pets.get(p)
        if pet_info:
            targets.update(pet_info.get("attributes") or [])
    return targets


def _find_coverage_skills(
    pet_name: str,
    graph: _DomainGraph,
    counter_target_types: set[str],
) -> list[dict[str, Any]]:
    """找出该精灵能对目标属性打出 2x 克制的补盲高威力攻击技（优先实战常带）。"""
    if not counter_target_types:
        return []
    pet = graph.pets[pet_name]
    pet_attrs = set(pet.get("attributes") or [])
    used_counter = graph.pet_skill_usage.get(pet_name, Counter())
    hits: list[dict[str, Any]] = []

    for sname in pet.get("skill_names") or []:
        sk = graph.skills.get(sname)
        if not sk or not sk.get("is_coverage"):
            continue
        s_attr = sk["attribute"]
        matched_targets = sorted(
            t for t in counter_target_types if t in graph.strong_against.get(s_attr, set())
        )
        if not matched_targets:
            continue
        hits.append(
            {
                "name": sname,
                "attribute": s_attr,
                "power": sk["power"],
                "cost": sk["cost"],
                "used_count": used_counter.get(sname, 0),
                "is_stab": s_attr in pet_attrs,
                "targets": matched_targets,
            }
        )

    # 实战常带 > 高威力 > 低能耗
    hits.sort(key=lambda x: (x["used_count"] > 0, x["used_count"], x["power"], -x["cost"]), reverse=True)
    return hits


def _explain_pet(
    pet_name: str,
    graph: _DomainGraph,
    intent: QueryIntent,
    counter_target_types: set[str],
    coverage_hits: list[dict[str, Any]],
) -> list[str]:
    """为命中的候选精灵生成可读的多跳推理路径说明（含本系/补盲技能/有效出手权/战术标签）。"""
    reasons: list[str] = []
    pet = graph.pets[pet_name]
    pet_attrs = set(pet.get("attributes") or [])
    used_counter = graph.pet_skill_usage.get(pet_name, Counter())

    # 1) 本系属性克制 / 联防抵抗路径
    for target_type in sorted(counter_target_types):
        hit_2x = sorted(a for a in pet_attrs if target_type in graph.strong_against.get(a, set()))
        hit_res = sorted(a for a in pet_attrs if target_type in graph.resists.get(a, set()))
        if hit_2x:
            reasons.append(f"本系{'/'.join(hit_2x)}属性 2x 克制{target_type}系")
        if hit_res:
            reasons.append(f"{'/'.join(hit_res)}属性 0.5x 抵抗{target_type}系")

    # 2) 补盲技能克制路径（区分非本系补盲 vs 本系实战主力技）
    off_type_cov = [h for h in coverage_hits if not h["is_stab"]]
    stab_cov = [h for h in coverage_hits if h["is_stab"] and h["used_count"] > 0]
    for cov in (off_type_cov[:2] if off_type_cov else stab_cov[:1]):
        usage_note = f"，实战常见 {cov['used_count']} 套" if cov["used_count"] > 0 else "，图鉴可学"
        prefix = "补盲技能" if not cov["is_stab"] else "实战主力技"
        reasons.append(
            f"{prefix}「{cov['name']}」({cov['attribute']}/威力{cov['power']}/{cov['cost']}费{usage_note}) "
            f"2x 克制{'/'.join(cov['targets'])}系"
        )

    # 3) 与协同锚点精灵的投稿同队共现路径
    for anchor in intent.synergy_pets:
        if anchor == pet_name:
            continue
        cnt = graph.co_occur.get(anchor, Counter()).get(pet_name, 0)
        if cnt > 0:
            reasons.append(f"与「{anchor}」同队出现 {cnt} 套投稿阵容")

    # 4) 显式技能关联路径
    pet_skills = set(pet.get("skill_names") or [])
    for sname in intent.skills:
        if sname in pet_skills:
            uc = used_counter.get(sname, 0)
            note = f"（实战常见 {uc} 套）" if uc > 0 else "（图鉴可学）"
            reasons.append(f"可学习技能「{sname}」{note}")

    # 5) 战术功能标签路径（优先展示实战常带技能与特性）
    tag_map = graph.pet_tag_sources.get(pet_name) or {}
    for tag in intent.tactical_tags:
        srcs = tag_map.get(tag) or []
        if srcs:
            sorted_srcs = sorted(srcs, key=lambda s: ("实战常带" in s or "特性" in s), reverse=True)
            reasons.append(f"具备「{tag}」能力：{'、'.join(sorted_srcs[:2])}")

    # 6) 有效出手权说明（基础速度 vs 借先手/提速越线）
    if intent.min_speed:
        if pet["stats_spd"] >= intent.min_speed:
            extra = ""
            if pet["priority_sources"]:
                extra = f"（另带{pet['priority_sources'][0]}）"
            elif pet["speed_boost_sources"]:
                src, boost = pet["speed_boost_sources"][0]
                extra = f"（另带{src} 速度+{boost}）"
            reasons.append(f"基础速度 {pet['stats_spd']}（满足 ≥{intent.min_speed}）{extra}")
        else:
            # 借先手或提速技能/特性越过速度线
            via_parts: list[str] = []
            if pet["priority_sources"]:
                via_parts.append(f"先手机制 {pet['priority_sources'][0]}")
            if pet["speed_boost_sources"]:
                src, boost = pet["speed_boost_sources"][0]
                via_parts.append(f"{src}（速度+{boost}）")
            reasons.append(
                f"基础速度 {pet['stats_spd']}，但可借 {' + '.join(via_parts)} 越过 {intent.min_speed} 速度线"
                f"（有效出手权≈{pet['effective_spd']}）"
            )

    if intent.min_total and pet["stats_total"] >= intent.min_total:
        reasons.append(f"种族值总和 {pet['stats_total']}（满足 ≥{intent.min_total}）")

    # 7) 纯 2-hop 共同队友桥接说明
    if not reasons and intent.synergy_pets:
        anchor = intent.synergy_pets[0]
        anchor_mates = set(graph.co_occur.get(anchor, Counter()).keys())
        my_mates = set(graph.co_occur.get(pet_name, Counter()).keys())
        bridges = sorted(
            anchor_mates & my_mates,
            key=lambda b: graph.co_occur[anchor][b] + graph.co_occur[pet_name][b],
            reverse=True,
        )[:2]
        if bridges:
            reasons.append(f"经由共同队友「{'、'.join(bridges)}」与「{anchor}」形成 2-hop 体系关联")

    return reasons


def query_graph(
    query: str,
    *,
    target_pet: str = "",
    lineup_type: str = "pvp",
    top_pets: int = 8,
    top_lineups: int = 4,
) -> dict[str, Any]:
    """执行技能/特性感知的领域图谱多跳检索，返回结构化激活结果与推理路径。"""
    graph = _get_graph()
    if not graph.pets:
        return {
            "triggered": False,
            "seeds": {},
            "constraints": {},
            "pets": [],
            "lineups": [],
            "notice": DISCLAIMER_NOTICE,
        }

    intent = parse_query_intent(query, graph, target_pet=target_pet)
    if not intent.has_any_signal:
        return {
            "triggered": False,
            "seeds": {},
            "constraints": {},
            "pets": [],
            "lineups": [],
            "notice": DISCLAIMER_NOTICE,
        }

    seed_weights: dict[str, float] = defaultdict(float)
    counter_target_types = _collect_counter_targets(intent, graph)

    for p in intent.synergy_pets:
        seed_weights[f"pet:{p}"] += 2.2

    for s in intent.skills:
        seed_weights[f"skill:{s}"] += 1.8

    for tag in intent.tactical_tags:
        seed_weights[f"tag:{tag}"] += 1.7

    for target_type in counter_target_types:
        for atk_type in graph.weak_to.get(target_type, set()):
            seed_weights[f"type:{atk_type}"] += 1.6
        for res_type in graph.resists.get(target_type, set()):
            seed_weights[f"type:{res_type}"] += 1.3

    for t in intent.types:
        if t not in counter_target_types:
            seed_weights[f"type:{t}"] += 1.8

    if not seed_weights and (intent.min_speed or intent.min_total):
        for pname, pinfo in graph.pets.items():
            if pinfo["effective_spd"] >= intent.min_speed and pinfo["stats_total"] >= intent.min_total:
                seed_weights[f"pet:{pname}"] += 1.0

    scores = _run_ppr(graph, seed_weights)

    exclude_pets = set(intent.counter_pets)
    if intent.has_synergy_intent or counter_target_types:
        exclude_pets |= set(intent.synergy_pets)

    pet_candidates: list[dict[str, Any]] = []
    for pname, pinfo in graph.pets.items():
        if pname in exclude_pets:
            continue
        # 有效出手权过滤：基础速度达标，或靠先手/提速技能特性越过速度线
        if intent.min_speed and pinfo["effective_spd"] < intent.min_speed:
            continue
        if intent.min_total and pinfo["stats_total"] < intent.min_total:
            continue

        idx = graph.node_to_idx.get(f"pet:{pname}")
        if idx is None:
            continue
        base_score = float(scores[idx])
        if base_score <= 0 and not (intent.min_speed or intent.min_total):
            continue

        bonus = 1.0
        pet_attrs = set(pinfo.get("attributes") or [])
        coverage_hits = _find_coverage_skills(pname, graph, counter_target_types)

        if counter_target_types:
            can_stab_2x = any(
                t in graph.strong_against.get(a, set())
                for t in counter_target_types
                for a in pet_attrs
            )
            can_res = any(
                t in graph.resists.get(a, set())
                for t in counter_target_types
                for a in pet_attrs
            )
            has_practical_cov = any(h["used_count"] > 0 for h in coverage_hits)
            has_any_cov = bool(coverage_hits)

            if can_stab_2x and can_res:
                bonus *= 2.4
            elif has_practical_cov and can_res:
                bonus *= 2.15
            elif can_stab_2x:
                bonus *= 1.9
            elif has_practical_cov:
                bonus *= 1.65
            elif can_res:
                bonus *= 1.55
            elif has_any_cov:
                bonus *= 1.35
            else:
                bonus *= 0.35

        if intent.synergy_pets:
            co_hits = sum(
                graph.co_occur.get(anchor, Counter()).get(pname, 0)
                for anchor in intent.synergy_pets
            )
            if co_hits > 0:
                bonus *= 1.0 + min(1.8, 0.45 * math.log1p(co_hits))

        if intent.skills:
            used_counter = graph.pet_skill_usage.get(pname, Counter())
            pet_skills = set(pinfo.get("skill_names") or [])
            for s in intent.skills:
                if s in pet_skills:
                    bonus *= 2.1 if used_counter.get(s, 0) > 0 else 1.6

        if intent.tactical_tags:
            tag_map = graph.pet_tag_sources.get(pname) or {}
            matched_tags = [t for t in intent.tactical_tags if tag_map.get(t)]
            if matched_tags:
                # 实战常带或特性自带的功能标签提权更高
                practical_tag_hits = sum(
                    1
                    for t in matched_tags
                    if any("实战常带" in src or "特性" in src for src in tag_map[t])
                )
                bonus *= 1.0 + 0.45 * len(matched_tags) + 0.35 * practical_tag_hits
            else:
                bonus *= 0.55

        # 速度门槛：基础速度原生达标略优于仅靠技能越线（但靠技能越线的强力反制手依然会被召回）
        speed_via_skill = bool(intent.min_speed and pinfo["stats_spd"] < intent.min_speed)
        if speed_via_skill:
            bonus *= 0.92

        final_score = base_score * bonus
        if base_score == 0 and (intent.min_speed or intent.min_total):
            final_score = pinfo["effective_spd"] * 0.001 + pinfo["stats_total"] * 0.0001

        reasons = _explain_pet(pname, graph, intent, counter_target_types, coverage_hits)
        top_used_skills = [
            {"name": s, "count": c}
            for s, c in graph.pet_skill_usage.get(pname, Counter()).most_common(4)
        ]
        pet_candidates.append(
            {
                "name": pname,
                "attributes": pinfo["attributes"],
                "stats": pinfo["stats"],
                "stats_total": pinfo["stats_total"],
                "stats_spd": pinfo["stats_spd"],
                "effective_spd": pinfo["effective_spd"],
                "speed_via_skill": speed_via_skill,
                "top_used_skills": top_used_skills,
                "score": round(final_score, 6),
                "reasons": reasons,
            }
        )

    pet_candidates.sort(
        key=lambda x: (x["score"], x["effective_spd"], x["stats_total"]),
        reverse=True,
    )
    pet_candidates = pet_candidates[:top_pets]

    # 汇总激活阵容并按（标题 + 成员集合）去重
    top_pet_set = {p["name"] for p in pet_candidates}
    anchor_set = set(intent.synergy_pets)
    lineup_candidates: list[dict[str, Any]] = []
    for lid, linfo in graph.lineups.items():
        if lineup_type and lineup_type != "全部" and linfo["lineup_type"] != lineup_type:
            continue
        idx = graph.node_to_idx.get(f"lineup:{lid}")
        if idx is None:
            continue
        l_score = float(scores[idx])
        members = set(linfo["member_names"])
        matched_anchors = sorted(members & anchor_set)
        matched_cands = sorted(members & top_pet_set)
        if l_score <= 0 and not matched_anchors and not matched_cands:
            continue
        bridge_bonus = 1.0 + 0.6 * len(matched_anchors) + 0.35 * len(matched_cands)
        lineup_candidates.append(
            {
                "id": lid,
                "title": linfo["title"],
                "lineup_type": linfo["lineup_type"],
                "author": linfo["author"],
                "blood_magic": linfo["blood_magic"],
                "member_names": linfo["member_names"],
                "matched_anchors": matched_anchors,
                "matched_candidates": matched_cands,
                "score": round(l_score * bridge_bonus, 6),
            }
        )

    lineup_candidates.sort(key=lambda x: x["score"], reverse=True)
    deduped_lineups: list[dict[str, Any]] = []
    seen_sig: set[tuple[str, tuple[str, ...]]] = set()
    for lu in lineup_candidates:
        sig = (lu["title"], tuple(sorted(lu["member_names"])))
        if sig in seen_sig:
            continue
        seen_sig.add(sig)
        deduped_lineups.append(lu)
        if len(deduped_lineups) >= top_lineups:
            break
    lineup_candidates = deduped_lineups

    return {
        "triggered": bool(pet_candidates or lineup_candidates),
        "seeds": {
            "pets": intent.pets,
            "skills": intent.skills,
            "types": intent.types,
            "tactical_tags": intent.tactical_tags,
            "counter_types": sorted(counter_target_types),
            "synergy_pets": intent.synergy_pets,
        },
        "constraints": {
            "min_speed": intent.min_speed,
            "min_total": intent.min_total,
            "counter_intent": intent.has_counter_intent,
            "synergy_intent": intent.has_synergy_intent,
        },
        "pets": pet_candidates,
        "lineups": lineup_candidates,
        "notice": DISCLAIMER_NOTICE,
    }


def retrieve_graph_context(
    query: str,
    *,
    target_pet: str = "",
    lineup_type: str = "pvp",
    top_pets: int = 6,
    top_lineups: int = 3,
) -> str:
    """将技能/特性感知图谱多跳结果渲染为简洁 Markdown 块，供 RAG / 攻略 Agent 消费。"""
    try:
        res = query_graph(
            query,
            target_pet=target_pet,
            lineup_type=lineup_type,
            top_pets=top_pets,
            top_lineups=top_lineups,
        )
    except Exception:  # noqa: BLE001
        logger.debug("领域图谱多跳检索跳过", exc_info=True)
        return ""

    if not res.get("triggered"):
        return ""

    seeds = res["seeds"]
    constraints = res["constraints"]
    is_relational = (
        constraints.get("counter_intent")
        or constraints.get("synergy_intent")
        or constraints.get("min_speed")
        or constraints.get("min_total")
        or bool(seeds.get("tactical_tags"))
        or len(seeds.get("pets") or []) >= 2
        or bool(seeds.get("skills"))
        or bool(target_pet)
    )
    if not is_relational:
        return ""

    lines = ["### 领域知识图谱多跳检索（属性克制 × 补盲技能 × 特性功能 × 实战配招）"]
    if seeds.get("counter_types"):
        lines.append(f"- 反制/联防目标属性：{'、'.join(seeds['counter_types'])}系")
    if seeds.get("synergy_pets"):
        lines.append(f"- 协同锚点精灵：{'、'.join(seeds['synergy_pets'])}")
    if seeds.get("tactical_tags"):
        lines.append(f"- 战术功能需求：{'、'.join(seeds['tactical_tags'])}")
    if constraints.get("min_speed"):
        lines.append(f"- 速度线条件：≥ {constraints['min_speed']}（含先手/提速技能越线候选）")
    if constraints.get("min_total"):
        lines.append(f"- 种族值条件：≥ {constraints['min_total']}")

    pets = res.get("pets") or []
    if pets:
        lines.append("- **图谱推荐候选精灵（按 PPR 多跳相关性排序）**：")
        for p in pets:
            attrs = "/".join(p.get("attributes") or []) or "未知"
            reason_str = "；".join(p.get("reasons") or []) or "图谱子图关联命中"
            spd_str = (
                f"速度 {p['stats_spd']}(有效≈{p['effective_spd']})"
                if p.get("speed_via_skill")
                else f"速度 {p['stats_spd']}"
            )
            lines.append(
                f"  - **{p['name']}**（{attrs}｜{spd_str}｜种族值 {p['stats_total']}）：{reason_str}"
            )

    lineups = res.get("lineups") or []
    if lineups:
        lines.append("- **图谱关联投稿阵容**：")
        for lu in lineups:
            members = "、".join(lu.get("member_names") or [])
            lines.append(f"  - 《{lu['title']}》（id={lu['id']}）：{members}")

    lines.append(f"- 说明：{res['notice']}")
    return "\n".join(lines)
