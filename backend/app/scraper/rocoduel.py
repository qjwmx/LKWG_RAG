"""Roco Duel（洛克对决，https://rocoduel.com/zh/teams）玩家投稿 PvP 阵容爬虫。

特点
----
- 列表页 ``/zh/teams`` 是 React Router v7 SSR 页面，单次请求即可通过内嵌的
  ``__reactRouterContext.streamController.enqueue(...)`` 拿到完整当赛季 PvP 阵容
  （含中文精灵名、技能名、血脉、个体方向、血脉魔法、战术简介与可复制阵容码）。
- 仅请求公开页面，默认单次请求，无高频抓取压力。
- 产出与 ``importer.py`` 完全兼容的统一格式，落盘到 ``data/_scrape_cache/lineups_rocoduel.json``。
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

logger = logging.getLogger(__name__)

BASE_URL = "https://rocoduel.com"
LIST_URL = f"{BASE_URL}/zh/teams"
CACHE_PATH = (
    Path(__file__).resolve().parent.parent.parent / "data" / "_scrape_cache" / "lineups_rocoduel.json"
)

_STREAM_RE = re.compile(
    r'__reactRouterContext\.streamController\.enqueue\("(.*?)"\);',
    re.S,
)

# 洛克对决 bloodline / type 术语 -> 中文血脉名
_LEGACY_ZH: dict[str, str] = {
    "bloodline.leader": "首领血脉",
    "type.normal": "普通系血脉",
    "type.grass": "草系血脉",
    "type.fire": "火系血脉",
    "type.water": "水系血脉",
    "type.light": "光系血脉",
    "type.ground": "地系血脉",
    "type.ice": "冰系血脉",
    "type.dragon": "龙系血脉",
    "type.electric": "电系血脉",
    "type.poison": "毒系血脉",
    "type.bug": "虫系血脉",
    "type.fighting": "武系血脉",
    "type.flying": "翼系血脉",
    "type.fairy": "萌系血脉",
    "type.ghost": "幽系血脉",
    "type.dark": "恶系血脉",
    "type.psychic": "幻系血脉",
    "type.steel": "机械系血脉",
    "type.mechanical": "机械系血脉",
}

_TALENT_LABELS = ("生命", "物攻", "魔攻", "物防", "魔防", "速度")


def _decode_turbo_stream(raw_json: str) -> Any:
    """解码 React Router v7 turbo-stream 扁平引用数组。"""
    arr = json.loads(raw_json)
    memo: dict[int, Any] = {}

    def resolve(val: Any) -> Any:
        if isinstance(val, int):
            if val < 0:
                return None
            return resolve_idx(val)
        return val

    def resolve_idx(idx: int) -> Any:
        if idx in memo:
            return memo[idx]
        raw = arr[idx]
        if isinstance(raw, list):
            out: list[Any] = []
            memo[idx] = out
            for item in raw:
                out.append(resolve(item))
            return out
        if isinstance(raw, dict):
            out_dict: dict[str, Any] = {}
            memo[idx] = out_dict
            for k, v in raw.items():
                if k.startswith("_") and k[1:].isdigit():
                    key = resolve_idx(int(k[1:]))
                    out_dict[str(key)] = resolve(v)
                else:
                    out_dict[k] = resolve(v)
            return out_dict
        memo[idx] = raw
        return raw

    return resolve_idx(0)


def _format_ts(ms: Any) -> str:
    if not isinstance(ms, (int, float)) or ms <= 0:
        return ""
    try:
        d = dt.datetime.fromtimestamp(ms / 1000.0, tz=dt.timezone.utc)
        return f"{d.year}-{d.month}-{d.day}"
    except (OSError, OverflowError, ValueError):
        return ""


def _parse_talents(raw_talents: Any) -> list[str]:
    if not isinstance(raw_talents, list):
        return []
    result: list[str] = []
    for idx, val in enumerate(raw_talents[:6]):
        if isinstance(val, (int, float)) and val > 0:
            result.append(_TALENT_LABELS[idx])
    return result


def _convert_team(raw: dict) -> dict | None:
    short = (raw.get("short") or "").strip()
    if not short:
        return None
    members_raw = raw.get("members") or []
    slots_raw = raw.get("slots") or []
    if not isinstance(members_raw, list) or not members_raw:
        return None

    members: list[dict] = []
    for idx, m in enumerate(members_raw):
        if not isinstance(m, dict):
            continue
        form = m.get("form") if isinstance(m.get("form"), dict) else {}
        name_obj = form.get("name") if isinstance(form.get("name"), dict) else {}
        pet_name = (m.get("name") or name_obj.get("zh") or "").strip()
        if not pet_name:
            continue

        legacy = m.get("legacy") if isinstance(m.get("legacy"), dict) else {}
        term = (legacy.get("term") or "").strip()
        bloodline = _LEGACY_ZH.get(term, "")

        skills: list[str] = []
        for mv in m.get("moves") or []:
            if not isinstance(mv, dict):
                continue
            mv_name = mv.get("name")
            zh = mv_name.get("zh") if isinstance(mv_name, dict) else str(mv_name or "")
            zh = (zh or "").strip()
            if zh and zh not in skills:
                skills.append(zh)

        slot_meta = slots_raw[idx] if idx < len(slots_raw) and isinstance(slots_raw[idx], dict) else {}
        talents = _parse_talents(slot_meta.get("talents"))

        members.append(
            {
                "slot": idx + 1,
                "name": pet_name,
                "bloodline": bloodline,
                "nature": "",
                "talents": talents,
                "skills": skills,
            }
        )

    if len(members) < 3:
        return None

    titles = raw.get("titles") if isinstance(raw.get("titles"), dict) else {}
    title = (titles.get("zh") or raw.get("title") or f"洛克对决阵容 {short}").strip()
    magic = raw.get("magic") if isinstance(raw.get("magic"), dict) else {}
    blood_magic = (magic.get("name") or "").strip()
    kind = (raw.get("kind") or "").strip().lower()
    lineup_type = "pve" if "pve" in kind else "pvp"

    return {
        "wiki_id": f"rocoduel:{short}",
        "title": title,
        "lineup_type": lineup_type,
        "author": (raw.get("author") or "").strip(),
        "intro": (raw.get("strategyLine") or "").strip(),
        "blood_magic": blood_magic,
        "magic_label": "",
        "import_code": (raw.get("code") or "").strip(),
        "submitted_at": _format_ts(raw.get("edited") or raw.get("created")),
        "source": "rocoduel.com",
        "source_url": f"{BASE_URL}/zh/teams/{short}",
        "members": members,
    }


def scrape_lineups(
    *,
    limit: int | None = None,
    delay: float = 1.0,
    resume: bool = False,
    progress: Callable[[int, int, str], None] | None = None,
) -> tuple[list[dict], str]:
    """从 rocoduel.com/zh/teams 抓取全部公开玩家投稿阵容并写入缓存。"""
    del delay  # 单页 SSR 一次请求即可拿全，无需多次轮询

    existing_by_id: dict[str, dict] = {}
    if resume and CACHE_PATH.exists():
        try:
            cached = json.loads(CACHE_PATH.read_text(encoding="utf-8"))
            if isinstance(cached, list):
                for item in cached:
                    if isinstance(item, dict) and item.get("wiki_id"):
                        existing_by_id[item["wiki_id"]] = item
        except (OSError, ValueError):
            pass

    try:
        with httpx.Client(
            timeout=20.0,
            follow_redirects=True,
            trust_env=False,
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
        ) as client:
            resp = client.get(LIST_URL)
            resp.raise_for_status()
            html = resp.text
    except Exception as exc:  # noqa: BLE001
        return list(existing_by_id.values()), f"请求 rocoduel.com 失败：{type(exc).__name__}: {exc}"

    chunks = _STREAM_RE.findall(html)
    if not chunks:
        return list(existing_by_id.values()), "页面中未找到 React Router 阵容数据流"

    try:
        unescaped = json.loads('"' + chunks[0] + '"')
        decoded = _decode_turbo_stream(unescaped)
        loader = decoded.get("loaderData", {}).get("zh:teams", {})
    except Exception as exc:  # noqa: BLE001
        return list(existing_by_id.values()), f"解析 rocoduel.com 数据流失败：{type(exc).__name__}: {exc}"

    raw_teams: list[dict] = []
    seen_shorts: set[str] = set()
    for bucket in ("hot", "newest"):
        for item in loader.get(bucket) or []:
            if not isinstance(item, dict):
                continue
            short = (item.get("short") or "").strip()
            if short and short not in seen_shorts:
                seen_shorts.add(short)
                raw_teams.append(item)

    if limit and limit > 0:
        raw_teams = raw_teams[:limit]

    total = len(raw_teams)
    for idx, raw in enumerate(raw_teams, start=1):
        converted = _convert_team(raw)
        if not converted:
            continue
        existing_by_id[converted["wiki_id"]] = converted
        if progress:
            progress(idx, total, f"{converted['title']}（{len(converted['members'])} 宠）")

    results = list(existing_by_id.values())
    CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
    CACHE_PATH.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    return results, ""
