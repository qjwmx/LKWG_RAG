"""领域轻量知识图谱多跳检索 v2（domain_graph）单元测试。

覆盖：
1. 复合多跳（属性克制 + 有效出手权 + 同队共现）
2. 有效出手权：中速精灵凭借先手/提速技能越过速度线，而无提速低速精灵仍被过滤
3. 补盲技能克制：非本系精灵凭高威力补盲攻击技 2x 克制目标属性
4. 战术功能标签（脱离中转 / 能量操控 / 减伤应对）与实战常带配招加权
5. 对话双库融合与 /api/v1/graph/query 接口
"""

from __future__ import annotations

import pytest
from sqlalchemy import delete, select

from app.db import (
    LineupMemberRecord,
    LineupRecord,
    PetRecord,
    SkillRecord,
    TypeMatchupRecord,
)
from app.db.session import transaction
from app.services import domain_graph, roco_store

_PET_IDS = ("dg_p1", "dg_p2", "dg_p3", "dg_p4", "dg_p5", "dg_p6", "dg_p7")
_SKILL_IDS = ("dg_s1", "dg_s2", "dg_s3", "dg_s4", "dg_s5", "dg_s6")
_LINEUP_IDS = ("dg_lu1", "dg_lu2", "dg_lu3")
_REQUIRED_MATCHUPS = (
    ("火", "冰", 2.0),
    ("冰", "火", 0.5),
    ("火", "草", 2.0),
    ("岩石", "冰", 2.0),
    ("冰", "水", 0.5),
)


@pytest.fixture()
def mini_graph():
    """注入隔离的迷你图谱数据，并在用例结束后精准清理，不干扰其它用例。"""
    inserted_matchups: list[tuple[str, str]] = []
    domain_graph.invalidate_graph_cache()

    with transaction() as session:
        pets = [
            PetRecord(
                id="dg_p1",
                insert_seq=900001,
                no=90001,
                name="图谱骨龙",
                form="",
                attributes=["幽灵", "龙"],
                attributes_text="幽灵 龙",
                stats={"hp": 110, "atk": 120, "sp_atk": 130, "def": 95, "sp_def": 95, "spd": 110, "total": 660},
                stats_total=660,
                stats_spd=110,
                ability={"name": "龙威", "description": "入场威慑"},
                skill_names=["图谱星陨", "图谱暗影球"],
            ),
            PetRecord(
                id="dg_p2",
                insert_seq=900002,
                no=90002,
                name="图谱烈焰马",
                form="",
                attributes=["火"],
                attributes_text="火",
                stats={"hp": 96, "atk": 122, "sp_atk": 118, "def": 88, "sp_def": 88, "spd": 128, "total": 640},
                stats_total=640,
                stats_spd=128,
                ability={"name": "烈焰", "description": "火系威力提升"},
                skill_names=["图谱烈火冲锋", "图谱星陨"],
            ),
            PetRecord(
                id="dg_p3",
                insert_seq=900003,
                no=90003,
                name="图谱寒冰象",
                form="",
                attributes=["冰"],
                attributes_text="冰",
                stats={"hp": 120, "atk": 100, "sp_atk": 115, "def": 110, "sp_def": 105, "spd": 85, "total": 635},
                stats_total=635,
                stats_spd=85,
                ability={"name": "冰甲", "description": "减伤30%"},
                skill_names=["图谱冰冻吐息"],
            ),
            PetRecord(
                id="dg_p4",
                insert_seq=900004,
                no=90004,
                name="图谱熔岩龟",
                form="",
                attributes=["火", "岩石"],
                attributes_text="火 岩石",
                stats={"hp": 130, "atk": 110, "sp_atk": 90, "def": 130, "sp_def": 100, "spd": 72, "total": 632},
                stats_total=632,
                stats_spd=72,
                ability={"name": "硬壳", "description": "物防提升"},
                skill_names=["图谱烈火冲锋"],
            ),
            # 中速但带提速技「图谱齿轮传动」(速度+80) + 补盲火系技「图谱烈火冲锋」的纯水系精灵
            PetRecord(
                id="dg_p5",
                insert_seq=900005,
                no=90005,
                name="图谱蒸汽蟹",
                form="",
                attributes=["水"],
                attributes_text="水",
                stats={"hp": 102, "atk": 115, "sp_atk": 100, "def": 100, "sp_def": 95, "spd": 95, "total": 607},
                stats_total=607,
                stats_spd=95,
                ability={"name": "蒸汽炉", "description": "抵抗高温"},
                skill_names=["图谱烈火冲锋", "图谱齿轮传动"],
            ),
            # 脱离中转 + 回能量辅助精灵
            PetRecord(
                id="dg_p6",
                insert_seq=900006,
                no=90006,
                name="图谱充能蜂",
                form="",
                attributes=["电"],
                attributes_text="电",
                stats={"hp": 90, "atk": 90, "sp_atk": 105, "def": 85, "sp_def": 85, "spd": 118, "total": 573},
                stats_total=573,
                stats_spd=118,
                ability={"name": "蓄电", "description": "回合结束回复2能量"},
                skill_names=["图谱功率中转", "图谱先制突袭"],
            ),
            # 与图谱充能蜂同条件，但仅图鉴可学「图谱先制突袭」、实战未携带
            PetRecord(
                id="dg_p7",
                insert_seq=900007,
                no=90007,
                name="图谱冷门鸟",
                form="",
                attributes=["电"],
                attributes_text="电",
                stats={"hp": 90, "atk": 90, "sp_atk": 105, "def": 85, "sp_def": 85, "spd": 118, "total": 573},
                stats_total=573,
                stats_spd=118,
                ability={"name": "羽翼", "description": "普通特性"},
                skill_names=["图谱先制突袭"],
            ),
        ]
        session.add_all(pets)

        skills = [
            SkillRecord(id="dg_s1", insert_seq=900001, name="图谱星陨", attribute="龙", category="魔攻", power=120, cost=4, description="强力龙系攻击"),
            SkillRecord(id="dg_s2", insert_seq=900002, name="图谱烈火冲锋", attribute="火", category="物攻", power=110, cost=3, description="高威力火系物攻"),
            SkillRecord(id="dg_s3", insert_seq=900003, name="图谱冰冻吐息", attribute="冰", category="魔攻", power=90, cost=3, description="冰系攻击"),
            SkillRecord(id="dg_s4", insert_seq=900004, name="图谱齿轮传动", attribute="机械", category="状态", power=0, cost=1, description="自己获得速度+80"),
            SkillRecord(id="dg_s5", insert_seq=900005, name="图谱功率中转", attribute="电", category="状态", power=0, cost=4, description="自己脱离，替换入场的精灵回复8能量"),
            SkillRecord(id="dg_s6", insert_seq=900006, name="图谱先制突袭", attribute="电", category="物攻", power=80, cost=2, description="先手+1，造成物伤"),
        ]
        session.add_all(skills)

        for atk, dfn, mul in _REQUIRED_MATCHUPS:
            exists = session.execute(
                select(TypeMatchupRecord).where(
                    TypeMatchupRecord.attack_type == atk,
                    TypeMatchupRecord.defend_type == dfn,
                )
            ).scalars().first()
            if exists is None:
                session.add(TypeMatchupRecord(attack_type=atk, defend_type=dfn, multiplier=mul))
                inserted_matchups.append((atk, dfn))

        lineups = [
            LineupRecord(
                id="dg_lu1",
                insert_seq=900001,
                wiki_id="dg_w1",
                title="骨龙烈焰速攻",
                lineup_type="pvp",
                author="测试玩家",
                blood_magic="星陨血脉",
                member_names=["图谱骨龙", "图谱烈焰马", "图谱蒸汽蟹"],
            ),
            LineupRecord(
                id="dg_lu2",
                insert_seq=900002,
                wiki_id="dg_w2",
                title="骨龙联防反制",
                lineup_type="pvp",
                author="测试玩家2",
                blood_magic="星陨血脉",
                member_names=["图谱骨龙", "图谱烈焰马", "图谱熔岩龟"],
            ),
            LineupRecord(
                id="dg_lu3",
                insert_seq=900003,
                wiki_id="dg_w3",
                title="骨龙中转充能",
                lineup_type="pvp",
                author="测试玩家3",
                blood_magic="星陨血脉",
                member_names=["图谱骨龙", "图谱充能蜂", "图谱蒸汽蟹"],
            ),
        ]
        session.add_all(lineups)
        session.flush()

        members = [
            LineupMemberRecord(lineup_id="dg_lu1", slot=1, pet_name="图谱骨龙", pet_base_name="图谱骨龙", skills=["图谱星陨"]),
            LineupMemberRecord(lineup_id="dg_lu1", slot=2, pet_name="图谱烈焰马", pet_base_name="图谱烈焰马", skills=["图谱烈火冲锋"]),
            LineupMemberRecord(lineup_id="dg_lu1", slot=3, pet_name="图谱蒸汽蟹", pet_base_name="图谱蒸汽蟹", skills=["图谱烈火冲锋", "图谱齿轮传动"]),
            LineupMemberRecord(lineup_id="dg_lu2", slot=1, pet_name="图谱骨龙", pet_base_name="图谱骨龙", skills=["图谱星陨"]),
            LineupMemberRecord(lineup_id="dg_lu2", slot=2, pet_name="图谱烈焰马", pet_base_name="图谱烈焰马", skills=["图谱烈火冲锋"]),
            LineupMemberRecord(lineup_id="dg_lu2", slot=3, pet_name="图谱熔岩龟", pet_base_name="图谱熔岩龟", skills=["图谱烈火冲锋"]),
            LineupMemberRecord(lineup_id="dg_lu3", slot=1, pet_name="图谱骨龙", pet_base_name="图谱骨龙", skills=["图谱星陨"]),
            LineupMemberRecord(lineup_id="dg_lu3", slot=2, pet_name="图谱充能蜂", pet_base_name="图谱充能蜂", skills=["图谱功率中转", "图谱先制突袭"]),
            LineupMemberRecord(lineup_id="dg_lu3", slot=3, pet_name="图谱蒸汽蟹", pet_base_name="图谱蒸汽蟹", skills=["图谱烈火冲锋", "图谱齿轮传动"]),
        ]
        session.add_all(members)

    try:
        yield
    finally:
        with transaction() as session:
            session.execute(delete(LineupMemberRecord).where(LineupMemberRecord.lineup_id.in_(_LINEUP_IDS)))
            session.execute(delete(LineupRecord).where(LineupRecord.id.in_(_LINEUP_IDS)))
            session.execute(delete(SkillRecord).where(SkillRecord.id.in_(_SKILL_IDS)))
            session.execute(delete(PetRecord).where(PetRecord.id.in_(_PET_IDS)))
            for atk, dfn in inserted_matchups:
                session.execute(
                    delete(TypeMatchupRecord).where(
                        TypeMatchupRecord.attack_type == atk,
                        TypeMatchupRecord.defend_type == dfn,
                    )
                )
        domain_graph.invalidate_graph_cache()


def test_multihop_effective_speed_and_coverage_counter(mini_graph):
    """验证有效出手权 + 补盲技能克制：中速提速水系蟹靠补盲火技 + 提速越线被召回，无提速低速龟仍被过滤。"""
    res = domain_graph.query_graph("既能联防冰系、速度超过120、又常和图谱骨龙组队的精灵有哪些？")

    assert res["triggered"] is True
    assert res["constraints"]["min_speed"] == 120

    by_name = {p["name"]: p for p in res["pets"]}
    # 图谱烈焰马本系克制+抵抗+原生高速128+同队，稳居前排
    assert res["pets"][0]["name"] == "图谱烈焰马"
    # 图谱蒸汽蟹基础速度 95 < 120，但借「图谱齿轮传动」(速度+80) 有效速度 175 越线，
    # 且水系 0.5x 抗冰 + 实战常带补盲火技「图谱烈火冲锋」2x 克制冰，必须被召回！
    assert "图谱蒸汽蟹" in by_name
    crab = by_name["图谱蒸汽蟹"]
    assert crab["speed_via_skill"] is True
    assert crab["effective_spd"] >= 175
    crab_reasons = " ".join(crab["reasons"])
    assert "补盲技能「图谱烈火冲锋」" in crab_reasons
    assert "越过 120 速度线" in crab_reasons
    # 图谱熔岩龟基础速度 72 且无先手/提速技，仍被过滤
    assert "图谱熔岩龟" not in by_name


def test_tactical_tags_pivot_and_energy_query(mini_graph):
    """验证战术功能标签节点：脱离中转 + 回能量查询命中图谱充能蜂并给出技能/特性出处。"""
    res = domain_graph.query_graph("推荐一个能脱离中转顺便回能量的图谱骨龙队友")

    assert res["triggered"] is True
    assert "脱离中转" in res["seeds"]["tactical_tags"]
    assert "能量操控" in res["seeds"]["tactical_tags"]
    assert res["pets"][0]["name"] == "图谱充能蜂"
    reasons = " ".join(res["pets"][0]["reasons"])
    assert "图谱功率中转" in reasons


def test_practical_loadout_outranks_pokedex_only_skill(mini_graph):
    """验证实战常带配招权重高于仅图鉴可学技能。"""
    res = domain_graph.query_graph("哪些精灵带先手技图谱先制突袭？")

    assert res["triggered"] is True
    names = [p["name"] for p in res["pets"]]
    assert "图谱充能蜂" in names
    assert "图谱冷门鸟" in names
    # 两只面板完全相同，但图谱充能蜂在投稿阵容里实际携带了「图谱先制突袭」，应排在前面
    assert names.index("图谱充能蜂") < names.index("图谱冷门鸟")
    assert any("实战常见" in r for r in res["pets"][0]["reasons"])


def test_retrieve_graph_context_and_domain_fusion(mini_graph):
    assert domain_graph.retrieve_graph_context("请介绍一下报销流程和审批时限") == ""

    ctx = roco_store.lookup_domain_context("推荐一个能反制冰系、速度120以上、适合和图谱骨龙搭配的精灵")
    assert "领域知识图谱多跳检索" in ctx
    assert "图谱烈焰马" in ctx
    assert "图谱蒸汽蟹" in ctx
    assert "不代表对局使用率" in ctx


def test_graph_query_api_endpoint(client, admin_headers, mini_graph):
    resp = client.get(
        "/api/v1/graph/query",
        params={"q": "能脱离中转并回能量的图谱骨龙队友"},
        headers=admin_headers,
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["code"] == 200
    assert body["data"]["triggered"] is True
    assert body["data"]["pets"][0]["name"] == "图谱充能蜂"
    assert "不代表对局使用率" in body["data"]["notice"]
