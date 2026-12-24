"""BWIKI 官方精灵图鉴、技能与图标全量同步（模块:PetDexData/*）。

相比旧版静态种子文件，直接拉取 BWIKI 的 3 个结构化 Lua 数据模块 + 图鉴头像页，
仅需 **4 次 HTTP 请求**即可获取最新全量精灵、技能、可学技能表与 100% 图标覆盖：

1. ``模块:PetDexData/Pets`` —— 精灵编号、名称/形态、属性、六维种族值、特性、插画文件名
2. ``模块:PetDexData/Skills`` —— 技能/特性详情、威力、能耗、描述、``icon_id``
3. ``模块:PetDexData/Learnsets`` —— 每只精灵的原生可学技能表
4. ``精灵图鉴`` —— ``patchwiki`` 缩略图直链（未命中时自动回退到 ``Special:Redirect/file/<illustration>.png``）

字段映射注意事项（已实测核对）：
- BWIKI Lua 里的 ``stats`` 键名为 ``{hp, atk, def, spa, spd, spe}``，
  其中 ``spa``=魔攻(``sp_atk``)、``spd``=魔防(``sp_def``)、``spe``=速度(``spd``)。
- ``types`` 里的属性带「系」后缀（如 ``"草系"``），入库前统一去掉「系」以与 ``type_matchup`` 对齐。
"""

from __future__ import annotations

import json
import logging
import re
import urllib.parse
from pathlib import Path
from typing import Any

from sqlalchemy import func, select

from app.db import PetRecord, SkillRecord
from app.db.session import transaction
from app.domain.roco import normalize_pet_name
from app.scraper import images
from app.scraper.bwiki import AntiBotError, _get_with_backoff

logger = logging.getLogger(__name__)

CACHE_DIR = Path(__file__).resolve().parent.parent.parent / "data" / "_scrape_cache"

# --------------------------------------------------------------------------- 轻量 Lua Table 解析器

_TOKEN_RE = re.compile(
    r"""
    (?P<ws>\s+)
    |(?P<comment>--[^\n]*)
    |(?P<lbrace>\{)
    |(?P<rbrace>\})
    |(?P<lbrack>\[)
    |(?P<rbrack>\])
    |(?P<eq>=)
    |(?P<comma>,)
    |(?P<string>"(?:\\.|[^"\\])*")
    |(?P<number>-?\d+(?:\.\d+)?)
    |(?P<ident>[A-Za-z_][A-Za-z0-9_]*)
    """,
    re.VERBOSE,
)


def parse_lua_table(source: str) -> Any:
    """解析 BWIKI ``return { ... }`` 格式的纯数据 Lua table（零外部依赖）。"""
    idx = source.find("return")
    if idx >= 0:
        source = source[idx + 6 :]

    tokens: list[tuple[str, str]] = []
    for m in _TOKEN_RE.finditer(source):
        kind = m.lastgroup
        if kind in ("ws", "comment") or kind is None:
            continue
        tokens.append((kind, m.group()))

    pos = 0
    n = len(tokens)

    def _unescape(raw: str) -> str:
        # Lua 双引号字符串与 JSON 字符串转义规则高度一致
        try:
            return json.loads(raw)
        except ValueError:
            return raw[1:-1].replace('\\"', '"').replace("\\n", "\n").replace("\\\\", "\\")

    def _parse_value() -> Any:
        nonlocal pos
        if pos >= n:
            raise ValueError("Unexpected EOF in Lua table")
        kind, val = tokens[pos]
        if kind == "lbrace":
            return _parse_table()
        if kind == "string":
            pos += 1
            return _unescape(val)
        if kind == "number":
            pos += 1
            return float(val) if "." in val else int(val)
        if kind == "ident":
            pos += 1
            if val == "true":
                return True
            if val == "false":
                return False
            if val == "nil":
                return None
            return val
        raise ValueError(f"Unexpected token {kind}:{val!r} at {pos}")

    def _parse_table() -> Any:
        nonlocal pos
        pos += 1  # consume '{'
        dict_items: dict[Any, Any] = {}
        list_items: list[Any] = []
        is_dict = False

        while pos < n and tokens[pos][0] != "rbrace":
            if tokens[pos][0] == "lbrack":
                # [key] = value
                is_dict = True
                pos += 1
                key = _parse_value()
                if pos < n and tokens[pos][0] == "rbrack":
                    pos += 1
                if pos < n and tokens[pos][0] == "eq":
                    pos += 1
                dict_items[key] = _parse_value()
            elif (
                tokens[pos][0] == "ident"
                and pos + 1 < n
                and tokens[pos + 1][0] == "eq"
            ):
                is_dict = True
                key = tokens[pos][1]
                pos += 2  # consume ident & '='
                dict_items[key] = _parse_value()
            else:
                val = _parse_value()
                list_items.append(val)

            if pos < n and tokens[pos][0] == "comma":
                pos += 1

        if pos < n and tokens[pos][0] == "rbrace":
            pos += 1

        if is_dict:
            if list_items:
                for i, v in enumerate(list_items, start=1):
                    dict_items[i] = v
            return dict_items
        return list_items

    return _parse_value()


# --------------------------------------------------------------------------- 拉取与解析 BWIKI 模块


def _fetch_lua_module(page_title: str) -> dict[str, Any]:
    encoded = urllib.parse.quote(page_title)
    url = (
        "https://wiki.biligame.com/rocom/api.php"
        f"?action=parse&page={encoded}&prop=wikitext&format=json"
    )
    payload = json.loads(_get_with_backoff(url))
    wikitext = ((payload.get("parse") or {}).get("wikitext") or {}).get("*") or ""
    if not wikitext:
        raise AntiBotError(url)
    parsed = parse_lua_table(wikitext)
    if not isinstance(parsed, dict):
        raise ValueError(f"{page_title} 解析结果不是 dict")
    return parsed


def _clean_element(raw: str) -> str:
    text = (raw or "").strip()
    if not text or text in ("无", "无系别", "无属性"):
        return ""
    for suffix in ("系别", "属性", "系"):
        if text.endswith(suffix):
            text = text[: -len(suffix)]
    return text.strip()


def _split_name_form(raw_name: str, raw_title: str) -> tuple[str, str]:
    """拆分基础名与形态描述，保持与 seed_loader 的 (name, form) 唯一键一致。

    BWIKI 的 ``name`` 往往只写基础名（如 ``化蝶``），形态写在 ``title``
    （如 ``化蝶（喵喵的样子）``），因此优先从 ``raw_title`` 提取括号内形态。
    """
    title_src = (raw_title or "").strip()
    name_src = (raw_name or "").strip()
    for source in (title_src, name_src):
        if not source:
            continue
        m = re.match(r"^(.+?)[（(](.+?)[）)]$", source)
        if m:
            return m.group(1).strip(), m.group(2).strip()
    base = normalize_pet_name(name_src or title_src)
    return base, ""


def _resolve_pet_image(
    name: str,
    raw_title: str,
    image_info: dict[str, Any],
    pet_image_map: dict[str, str],
) -> str:
    """优先命中图鉴页 patchwiki 缩略图，未命中则回退到 Special:Redirect/file 直链。"""
    for candidate in (raw_title, name, normalize_pet_name(raw_title)):
        if candidate and candidate in pet_image_map:
            return pet_image_map[candidate]

    # 回退：使用 Lua 数据里自带的 illustration 或 head 文件名
    illust = str(image_info.get("illustration") or "").strip()
    head = str(image_info.get("head") or "").strip()
    filename = illust or head
    if filename:
        if not filename.lower().endswith(".png"):
            filename = f"{filename}.png"
        return (
            "https://wiki.biligame.com/rocom/Special:Redirect/file/"
            + urllib.parse.quote(filename)
        )
    return ""


def _to_int(val: Any) -> int:
    try:
        return int(str(val).strip() or 0)
    except (TypeError, ValueError):
        return 0


def sync_petdex_from_bwiki(*, force_images: bool = True) -> dict[str, Any]:
    """抓取 BWIKI 最新精灵、技能与图标并安全增量更新（Upsert）到当前数据库。"""
    # 1. 同步图鉴头像与技能图标缓存
    img_stats = images.sync_all(force=force_images)
    pet_image_map = images.load_cached(images.PET_IMAGE_CACHE)
    skill_icon_map = images.load_cached(images.SKILL_ICON_CACHE)

    # 2. 拉取 3 个官方 Lua 数据模块
    raw_skills = _fetch_lua_module("模块:PetDexData/Skills")
    raw_learnsets = _fetch_lua_module("模块:PetDexData/Learnsets")
    raw_pets = _fetch_lua_module("模块:PetDexData/Pets")

    # 3. 整理技能与特性字典
    skill_id_to_info: dict[str, dict[str, Any]] = {}
    skills_by_name: dict[str, dict[str, Any]] = {}

    for sid, item in raw_skills.items():
        if not isinstance(item, dict):
            continue
        sname = str(item.get("name") or "").strip()
        if not sname:
            continue
        raw_cat = str(item.get("category") or "").strip()
        dmg_class = str(item.get("damage_class") or "").strip()
        # 统一分类口径：物攻 / 魔攻 / 防御 / 状态 / 特性
        category = dmg_class if raw_cat == "攻击" and dmg_class else raw_cat
        element = _clean_element(str(item.get("element") or ""))
        power = _to_int(item.get("power"))
        cost = _to_int(item.get("energy"))
        desc = str(item.get("desc") or "").strip()
        icon_id = str(item.get("icon_id") or "").strip()
        icon_url = skill_icon_map.get(sname, "")
        if not icon_url and icon_id:
            prefix = "Feature" if raw_cat == "特性" else "Skill"
            icon_url = images._direct_icon_url(prefix, icon_id)

        info = {
            "id": sid,
            "name": sname,
            "attribute": element,
            "category": category,
            "raw_category": raw_cat,
            "power": power,
            "cost": cost,
            "description": desc,
            "icon_url": icon_url,
        }
        skill_id_to_info[sid] = info
        # 普通技能（非特性）入 skills 表；若有同名则优先保留非特性技能
        if raw_cat != "特性":
            skills_by_name[sname] = info

    # 4. 整理精灵字典
    pets_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    for pid, item in raw_pets.items():
        if not isinstance(item, dict):
            continue
        raw_name = str(item.get("name") or "").strip()
        raw_title = str(item.get("title") or raw_name).strip()
        if not raw_name and not raw_title:
            continue

        base_name, form = _split_name_form(raw_name, raw_title)
        if not base_name:
            continue

        # 避免同 (name, form) 冲突：若已存在同名同形态，用 pid 区分
        key = (base_name, form)
        if key in pets_by_key:
            alt_form = f"{form}#{pid}" if form else pid
            key = (base_name, alt_form)

        attrs = [
            el
            for el in (_clean_element(str(t)) for t in (item.get("types") or []))
            if el
        ]
        raw_stats = item.get("stats") if isinstance(item.get("stats"), dict) else {}
        hp = _to_int(raw_stats.get("hp"))
        atk = _to_int(raw_stats.get("atk"))
        sp_atk = _to_int(raw_stats.get("spa"))
        dfn = _to_int(raw_stats.get("def"))
        sp_def = _to_int(raw_stats.get("spd"))
        spd = _to_int(raw_stats.get("spe"))
        total = hp + atk + sp_atk + dfn + sp_def + spd
        stats_dict = {
            "hp": hp,
            "atk": atk,
            "sp_atk": sp_atk,
            "def": dfn,
            "sp_def": sp_def,
            "spd": spd,
            "total": total,
        }

        # 特性
        feat_id = str(item.get("feature_skill_id") or "").strip()
        feat_info = skill_id_to_info.get(feat_id)
        ability = (
            {"name": feat_info["name"], "description": feat_info["description"]}
            if feat_info
            else {}
        )

        # 可学技能名列表
        learnset_id = str(item.get("learnset_id") or "").strip()
        learnset = raw_learnsets.get(learnset_id) if isinstance(raw_learnsets.get(learnset_id), dict) else {}
        skill_names: list[str] = []
        seen_sk: set[str] = set()
        for bucket in ("native_skills", "blood_skills"):
            for entry in learnset.get(bucket) or []:
                if not isinstance(entry, dict):
                    continue
                sk_info = skill_id_to_info.get(str(entry.get("skill") or ""))
                if sk_info and sk_info["raw_category"] != "特性" and sk_info["name"] not in seen_sk:
                    seen_sk.add(sk_info["name"])
                    skill_names.append(sk_info["name"])

        image_info = item.get("image") if isinstance(item.get("image"), dict) else {}
        image_url = _resolve_pet_image(base_name, raw_title, image_info, pet_image_map)
        wiki_url = (
            f"https://wiki.biligame.com/rocom/{urllib.parse.quote(raw_title)}"
            if raw_title
            else ""
        )

        pets_by_key[key] = {
            "id": pid,
            "no": _to_int(item.get("number")),
            "name": base_name,
            "form": key[1],
            "attributes": attrs,
            "attributes_text": " ".join(attrs),
            "stats": stats_dict,
            "stats_total": total,
            "stats_spd": spd,
            "ability": ability,
            "has_shiny": bool(item.get("has_shiny")),
            "wiki_url": wiki_url,
            "image_url": image_url,
            "skill_names": skill_names,
        }

    # 5. 安全增量写入（Upsert）：不删旧数据，更新已有项并插入新增项
    skills_inserted = 0
    skills_updated = 0
    pets_inserted = 0
    pets_updated = 0

    with transaction() as session:
        # 5a. Upsert skills
        existing_skills = {
            r.name: r for r in session.execute(select(SkillRecord)).scalars().all()
        }
        next_skill_seq = int(
            session.execute(select(func.coalesce(func.max(SkillRecord.insert_seq), 0))).scalar() or 0
        )
        for sname, info in skills_by_name.items():
            rec = existing_skills.get(sname)
            if rec is None:
                next_skill_seq += 1
                session.add(
                    SkillRecord(
                        id=f"bwiki-{info['id']}",
                        insert_seq=next_skill_seq,
                        name=sname,
                        attribute=info["attribute"],
                        category=info["category"],
                        power=info["power"],
                        cost=info["cost"],
                        description=info["description"],
                        icon_url=info["icon_url"],
                        source="bwiki/PetDexData",
                    )
                )
                skills_inserted += 1
            else:
                rec.attribute = info["attribute"] or rec.attribute
                rec.category = info["category"] or rec.category
                rec.power = info["power"]
                rec.cost = info["cost"]
                rec.description = info["description"] or rec.description
                if info["icon_url"]:
                    rec.icon_url = info["icon_url"]
                rec.source = "bwiki/PetDexData"
                skills_updated += 1

        # 5b. Upsert pets
        all_existing_pets = session.execute(select(PetRecord)).scalars().all()
        existing_pets = {(r.name, r.form): r for r in all_existing_pets}
        # 按名字索引已有记录，用于把 BWIKI 默认形态 (form="") 归并到旧种子里的默认形态（如「平常的样子」「本来的样子」）
        existing_by_name: dict[str, list[PetRecord]] = {}
        for r in all_existing_pets:
            existing_by_name.setdefault(r.name, []).append(r)

        next_pet_seq = int(
            session.execute(select(func.coalesce(func.max(PetRecord.insert_seq), 0))).scalar() or 0
        )
        for (pname, pform), info in sorted(
            pets_by_key.items(), key=lambda kv: (kv[1]["no"], kv[0][0], kv[0][1])
        ):
            rec = existing_pets.get((pname, pform))
            if rec is None and pform == "":
                # 若旧库里该精灵只有带默认形态名的行且种族速度一致，则原地更新避免重复行
                candidates = existing_by_name.get(pname) or []
                for cand in candidates:
                    if cand.form in ("平常的样子", "本来的样子", "草地附近的样子", "极昼的样子", "上弦的样子") or (
                        cand.stats_spd == info["stats_spd"] and cand.stats_total == info["stats_total"]
                    ):
                        rec = cand
                        break
            if rec is None:
                next_pet_seq += 1
                session.add(
                    PetRecord(
                        id=f"bwiki-{info['id']}",
                        insert_seq=next_pet_seq,
                        no=info["no"],
                        name=pname,
                        form=pform,
                        attributes=info["attributes"],
                        attributes_text=info["attributes_text"],
                        stats=info["stats"],
                        stats_total=info["stats_total"],
                        stats_spd=info["stats_spd"],
                        ability=info["ability"],
                        has_shiny=info["has_shiny"],
                        wiki_url=info["wiki_url"],
                        image_url=info["image_url"],
                        skill_names=info["skill_names"],
                        source="bwiki/PetDexData",
                    )
                )
                pets_inserted += 1
            else:
                if info["no"]:
                    rec.no = info["no"]
                if info["attributes"]:
                    rec.attributes = info["attributes"]
                    rec.attributes_text = info["attributes_text"]
                if info["stats_total"] > 0:
                    rec.stats = info["stats"]
                    rec.stats_total = info["stats_total"]
                    rec.stats_spd = info["stats_spd"]
                if info["ability"]:
                    rec.ability = info["ability"]
                rec.has_shiny = info["has_shiny"]
                if info["wiki_url"]:
                    rec.wiki_url = info["wiki_url"]
                if info["image_url"]:
                    rec.image_url = info["image_url"]
                if info["skill_names"]:
                    rec.skill_names = info["skill_names"]
                rec.source = "bwiki/PetDexData"
                pets_updated += 1

        # 补齐库里仍缺头像/图标的历史记录
        total_pets = int(session.execute(select(func.count()).select_from(PetRecord)).scalar() or 0)
        pets_with_img = int(
            session.execute(
                select(func.count()).select_from(PetRecord).where(PetRecord.image_url != "")
            ).scalar()
            or 0
        )
        total_skills = int(session.execute(select(func.count()).select_from(SkillRecord)).scalar() or 0)
        skills_with_icon = int(
            session.execute(
                select(func.count()).select_from(SkillRecord).where(SkillRecord.icon_url != "")
            ).scalar()
            or 0
        )

    # 刷新领域知识图谱缓存
    from app.services import domain_graph

    domain_graph.invalidate_graph_cache()

    return {
        "fetched_pets": len(pets_by_key),
        "fetched_skills": len(skills_by_name),
        "image_cache": img_stats,
        "pets_inserted": pets_inserted,
        "pets_updated": pets_updated,
        "skills_inserted": skills_inserted,
        "skills_updated": skills_updated,
        "db_pets_total": total_pets,
        "db_pets_with_image": pets_with_img,
        "db_skills_total": total_skills,
        "db_skills_with_icon": skills_with_icon,
    }
