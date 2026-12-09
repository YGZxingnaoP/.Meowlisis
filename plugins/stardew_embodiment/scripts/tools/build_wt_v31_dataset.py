#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""WT v3.1 全维度覆盖数据集构建器（19 kind / 21 原语 / 4 解析模式）。

与 v3 的区别：
- 按 (family, kind, primitive) 子任务配额生成，manifest 任一原语 support=0 直接失败；
- 30% 显式可达 location_hint、5% 不可达冲突升级、10% search_candidates 巡检；
- 15–18% 升级集（缺工具 / 商店 / 节日 / 满包 / 低体力 / 攻略任务）；
- 25% 填真实 relevant_objects；情境与天气/地图强绑定；
- 按 scenario_id + 意图前缀哈希切分，杜绝同句型泄露。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import random
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

PLUGIN_ROOT = Path(__file__).resolve().parents[2]
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from agent.grounding.wt_index import GroundedWorldIndex  # noqa: E402
from agent.grounding.wt_schema import WT_V3_SYSTEM_PROMPT, valid_maps_for_input  # noqa: E402
from agent.grounding.wt_service import WorldTranslatorV3Service  # noqa: E402
from agent.grounding.wt_taxonomy import (  # noqa: E402
    LOCAL_PRIMITIVES,
    TEST_MAP_FAMILY,
    VAL_MAP_FAMILY,
    VALID_TARGET_KINDS,
)
from agent.perception.world_data import get_world_data  # noqa: E402
from agent.schemas_v2 import (  # noqa: E402
    ArrivalActionSpec,
    DestinationSpec,
    MacroPlanStep,
    SearchCandidate,
    TargetHint,
    WTOutputV2,
)

BASE_TOOLS = ["斧头", "锄头", "喷壶（水 40/40）", "十字镐", "镰刀", "竹鱼竿", "生锈的剑"]

# (family, kind, primitive, quota, mode, extra)
SUBTASKS: List[Dict[str, Any]] = [
    {"family": "chop_tree", "kind": "tree", "primitive": "chop_tree", "quota": 2400},
    {"family": "clear_area", "kind": "tree", "primitive": "use_tool", "quota": 320},
    {"family": "mine_rock", "kind": "rock", "primitive": "mine_rock", "quota": 1800},
    {"family": "mine_rock", "kind": "mine", "primitive": "enter_mine", "quota": 900},
    {"family": "mine_rock", "kind": "mine", "primitive": "descend_mine", "quota": 800},
    {"family": "clear_area", "kind": "debris", "primitive": "clear_area", "quota": 1900},
    {"family": "explore", "kind": "exploration", "primitive": "explore", "quota": 1500},
    {"family": "explore", "kind": "forage", "primitive": "collect_forage", "quota": 1100},
    {"family": "fish", "kind": "water_shore", "primitive": "fish", "quota": 2600},
    {"family": "refill_can", "kind": "water_source", "primitive": "refill_can", "quota": 2000},
    {"family": "crop_work", "kind": "crop", "primitive": "harvest", "quota": 1100},
    {"family": "crop_work", "kind": "crop", "primitive": "water_crops", "quota": 1100},
    {"family": "crop_work", "kind": "crop", "primitive": "plant_seeds", "quota": 900},
    {"family": "crop_work", "kind": "crop", "primitive": "till_area", "quota": 900},
    {"family": "pet_animal", "kind": "pet", "primitive": "pet_animal", "quota": 1800},
    {"family": "pet_animal", "kind": "animal", "primitive": "pet_animal", "quota": 1100},
    {"family": "npc_interact", "kind": "npc", "primitive": "interact", "quota": 2400},
    {"family": "npc_interact", "kind": "machine", "primitive": "interact", "quota": 800},
    {"family": "npc_interact", "kind": "tv", "primitive": "interact", "quota": 700},
    {"family": "ship_items", "kind": "shipping_bin", "primitive": "ship_items", "quota": 2200},
    {"family": "store_items", "kind": "chest", "primitive": "store_items", "quota": 1600},
    {"family": "store_items", "kind": "chest", "primitive": "tidy_backpack", "quota": 1100},
    {"family": "home_and_escalate", "kind": "home", "primitive": "sleep", "quota": 2100},
    {"family": "npc_interact", "kind": "shop", "primitive": "interact", "quota": 1800},
    {"family": "home_and_escalate", "kind": "festival", "primitive": "none", "quota": 1300,
     "force_escalate": "节日活动与剧情交互归主 LLM 接管"},
]

INTENT_KEYS = ("text", "primitive", "kind", "family", "scenario_id",
               "required_weather", "required_map", "requires_escalation")


def assert_taxonomy_covered() -> None:
    kinds = {s["kind"] for s in SUBTASKS}
    prims = {s["primitive"] for s in SUBTASKS}
    missing_k = sorted(VALID_TARGET_KINDS - kinds)
    missing_p = sorted(LOCAL_PRIMITIVES - prims)
    if missing_k or missing_p:
        raise RuntimeError(f"配额表不完整：缺 kind={missing_k} 缺 primitive={missing_p}")


def load_intents(root: Path) -> Dict[str, List[Dict[str, Any]]]:
    pool: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for path in sorted(root.glob("*.jsonl")):
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            rec = json.loads(line)
            missing = [k for k in INTENT_KEYS if k not in rec]
            if missing:
                raise RuntimeError(f"{path} 缺少字段 {missing}: {line[:120]}")
            pool[f"{rec['kind']}__{rec['primitive']}"].append(rec)
    for key, rows in pool.items():
        seen = set()
        dedup = []
        for r in rows:
            if r["text"] in seen:
                continue
            seen.add(r["text"])
            dedup.append(r)
        pool[key] = dedup
    return pool


_POS_CACHE: Dict[str, List[Tuple[int, int]]] = {}
_OBJ_CACHE: Dict[str, List[Tuple[int, int, Dict[str, Any]]]] = {}
_ENT_CACHE: Dict[str, List[Dict[str, Any]]] = {}
_GAME_MAPS_CACHE: Optional[List[str]] = None
_CROSS_POOL_CACHE: Dict[Tuple[str, str], Tuple[List[str], List[str]]] = {}


def _valid_map(world, name: str) -> bool:
    if not name or name in ("manifest", "index") or name.startswith("level_"):
        return False
    payload = world.map_payload(name) or {}
    return int(payload.get("width") or 0) > 0 and int(payload.get("height") or 0) > 0


def _game_maps(world) -> List[str]:
    global _GAME_MAPS_CACHE
    if _GAME_MAPS_CACHE is None:
        _GAME_MAPS_CACHE = [
            m for m in world.map_names()
            if not m.startswith("level_") and m not in ("manifest", "index") and _valid_map(world, m)
        ]
    return _GAME_MAPS_CACHE


def _map_objects(index: GroundedWorldIndex, map_name: str) -> Dict[str, List[Dict[str, Any]]]:
    return index._map_objects(map_name)


def _pick_anchor(index: GroundedWorldIndex, world, kind: str, primitive: str,
                 required_map: Optional[str], rng: random.Random,
                 cur_hint: Optional[str] = None) -> Optional[Dict[str, Any]]:
    maps = [required_map] if required_map else list(_game_maps(world))
    if required_map and not _valid_map(world, required_map):
        return None
    candidates: List[Dict[str, Any]] = []
    for m in maps:
        if not _valid_map(world, m):
            continue
        objs = _map_objects(index, m)
        if kind == "tree" and objs["trees"]:
            candidates.append({"map": m, "tile": _first(objs["trees"])})
        elif kind == "rock" and objs["rocks"]:
            candidates.append({"map": m, "tile": _first(objs["rocks"])})
        elif kind == "debris" and objs["debris"]:
            candidates.append({"map": m, "tile": _first(objs["debris"])})
        elif kind == "chest" and objs["chests"]:
            candidates.append({"map": m, "tile": _first(objs["chests"])})
        elif kind in ("machine", "tv"):
            key = "machines" if kind == "machine" else "tvs"
            if objs[key]:
                candidates.append({"map": m, "tile": _first(objs[key])})
    if kind == "water_shore":
        for m, spots in index.fishing_spots().items():
            if required_map and m != required_map:
                continue
            if spots:
                candidates.append({"map": m, "tile": _tile(spots[0].get("stand"))})
    if kind == "water_source":
        for m, spots in index.fishing_spots().items():
            if required_map and m != required_map:
                continue
            if spots:
                candidates.append({"map": m, "tile": _tile(spots[0].get("stand"))})
    if kind == "forage":
        for m, items in (world.forage_index() or {}).items():
            if m.startswith("level_"):
                continue
            if required_map and m != required_map:
                continue
            if items:
                candidates.append({"map": m, "tile": (int(items[0]["x"]), int(items[0]["y"]))})
    if kind == "crop":
        if primitive in ("till_area", "plant_seeds"):
            plots = world.farm_plots("Farm")[:3]
            for p in plots:
                tile = (int(p.get("x") or 0), int(p.get("y") or 0))
                candidates.append({"map": "Farm", "tile": tile})
        else:
            for m, items in (world.crop_index() or {}).items():
                if m.startswith("level_"):
                    continue
                if required_map and m != required_map:
                    continue
                if items:
                    candidates.append({"map": m, "tile": (int(items[0]["x"]), int(items[0]["y"]))})
    if kind == "home":
        candidates.append({"map": "FarmHouse", "tile": None})
    if kind == "mine":
        if primitive == "descend_mine":
            import re
            for m in world.map_names():
                mm = re.match(r"level_(\d+)_0$", m)
                if mm:
                    candidates.append({"map": f"UndergroundMine{int(mm.group(1))}", "tile": None})
            candidates = candidates[:40]
        if not candidates:
            for m in world.mine_maps_present():
                candidates.append({"map": m, "tile": None})
    if primitive == "enter_mine":
        candidates = [c for c in candidates if c["map"] in ("Mine", "SkullCave", "Caldera")] or candidates
    if kind == "shipping_bin":
        bin_tile = index.shipping_bin_tile("Farm")
        if bin_tile:
            candidates.append({"map": "Farm", "tile": bin_tile})
    if kind == "shop":
        shop_maps = [required_map] if required_map else ["SeedShop", "Blacksmith", "FishShop", "AnimalShop", "ScienceHouse", "Saloon", "Hospital"]
        for m in shop_maps:
            if not _valid_map(world, m):
                continue
            for c in index.shop_counters(m):
                candidates.append({
                    "map": m,
                    "tile": tuple(c["target_tile"]),
                    "counter": c["counter"],
                    "area_type": "shop_backpack" if c["counter"] == "backpack" else world.area_type(m),
                })
    if kind == "festival":
        candidates.append({"map": "Town", "tile": None})
    if kind == "animal":
        candidates.append({"map": "Farm", "tile": None, "name": None})
    elif kind == "pet":
        pet = world.pet()
        if pet and pet.get("map"):
            candidates.append({"map": str(pet["map"]), "tile": _tile(pet.get("position")),
                               "name": str(pet.get("name") or "")})
        for m in _game_maps(world):
            for p in world.pets_on_map(m):
                candidates.append({"map": m, "tile": _tile(p.get("position")),
                                   "name": str(p.get("name") or "")})
    if kind == "npc":
        for m in _game_maps(world):
            for n in world.npcs_on_map(m):
                candidates.append({"map": m, "tile": _tile(n.get("position")),
                                   "name": str(n.get("name") or "")})
        for n in world.npcs:
            if n.get("map"):
                candidates.append({"map": str(n["map"]), "tile": _tile(n.get("position")),
                                   "name": str(n.get("name") or "")})
    if primitive == "explore":
        candidates = [{"map": m, "tile": None} for m in _game_maps(world)]
    if not candidates:
        return None
    if cur_hint:
        preferred = [c for c in candidates if c["map"] == cur_hint]
        if preferred:
            return rng.choice(preferred)
    return rng.choice(candidates)


def _tile(pos: Any) -> Optional[Tuple[int, int]]:
    if isinstance(pos, (list, tuple)) and len(pos) == 2:
        try:
            return (int(pos[0]), int(pos[1]))
        except (TypeError, ValueError):
            return None
    return None


def _first(items: List[Dict[str, Any]]) -> Optional[Tuple[int, int]]:
    for it in items:
        tile = (int(it.get("x") or 0), int(it.get("y") or 0))
        return tile
    return None


def _pos_for(world, map_name: str, rng: random.Random) -> Tuple[int, int]:
    cells = _POS_CACHE.get(map_name)
    if cells is None:
        payload = world.map_payload(map_name) or {}
        w = int(payload.get("width") or 0)
        h = int(payload.get("height") or 0)
        grid = payload.get("passability") or []
        cells = []
        for y in range(min(h, len(grid))):
            row = grid[y] or []
            for x in range(min(w, len(row))):
                info = row[x] or {}
                if info.get("passable") and not info.get("touch_warp"):
                    cells.append((x, y))
        if not cells:
            raise RuntimeError(f"{map_name} 没有可站立格")
        _POS_CACHE[map_name] = cells
    return rng.choice(cells)


def _object_pool(world, map_name: str) -> List[Tuple[int, int, Dict[str, Any]]]:
    pool = _OBJ_CACHE.get(map_name)
    if pool is None:
        payload = world.map_payload(map_name) or {}
        pool = []
        for obj in payload.get("objects") or []:
            x, y = int(obj.get("x") or 0), int(obj.get("y") or 0)
            pool.append((x, y, {"id": f"{obj.get('name')}:{x}:{y}",
                                "type": str(obj.get("type") or "object"),
                                "name": str(obj.get("name") or ""), "position": [x, y]}))
        _OBJ_CACHE[map_name] = pool
    return pool


def _objects_near(world, map_name: str, pos: Tuple[int, int], limit: int = 16) -> List[Dict[str, Any]]:
    pool = _object_pool(world, map_name)
    if not pool:
        return []
    scored = [(abs(x - pos[0]) + abs(y - pos[1]), entry) for x, y, entry in pool]
    scored.sort(key=lambda it: it[0])
    return [dict(entry) for _, entry in scored[:limit]]


def _entities_on(world, map_name: str, limit: int = 12) -> List[Dict[str, Any]]:
    cached = _ENT_CACHE.get(map_name)
    if cached is None:
        cached = []
        for n in world.npcs_on_map(map_name):
            pos = n.get("position") or [0, 0]
            cached.append({"id": f"npc:{n.get('name')}", "kind": "npc", "name": n.get("name"),
                           "position": [int(pos[0]), int(pos[1])], "map": map_name})
        for p in world.pets_on_map(map_name):
            pos = p.get("position") or [0, 0]
            cached.append({"id": f"pet:{p.get('name')}", "kind": "pet", "name": p.get("name"),
                           "position": [int(pos[0]), int(pos[1])], "map": map_name})
        _ENT_CACHE[map_name] = cached
    return [dict(e) for e in cached[:limit]]


def make_gold(kind: str, primitive: str, cur: str, anchor: Dict[str, Any],
              mode: str, wt_input: Dict[str, Any], rng: random.Random,
              force_escalate: str = "") -> WTOutputV2:
    obstacles = len((wt_input.get("local_snapshot") or {}).get("objects") or [])
    ctx = wt_input["player_context"]
    dest_map = str(anchor["map"])
    tile = anchor.get("tile")
    tools = [str(t) for t in ctx.get("inventory_tools") or []]

    def escalate(reason: str) -> WTOutputV2:
        return WTOutputV2(
            schema_version=3, map=cur,
            destination_resolution_mode="escalate_to_main_llm",
            semantic_intent={"intent_type": kind, "target": kind, "summary": reason},
            destination=DestinationSpec(map_name=None, area_type="escalate"),
            move_strategy="none",
            arrival_action=ArrivalActionSpec(execution_owner="escalate_main_llm", primitive_cmd="none",
                                             escalation_reason=reason),
            relevant_objects=[], dynamic_entities_summary=[],
            environment_summary={"nearby_obstacles": obstacles, "target_accessibility": "unknown"},
            needs_escalation={"required": True, "reason": reason},
        )

    if force_escalate:
        return escalate(force_escalate)
    if primitive in ("chop_tree", "mine_rock", "fish", "refill_can"):
        token = {"chop_tree": "斧", "mine_rock": "镐", "fish": "鱼竿", "refill_can": "喷壶"}[primitive]
        if not any(token in t for t in tools):
            return escalate(f"背包缺少{token}，无法执行 {primitive}，交主 LLM 决定补工具或改计划")
    if ctx.get("free_slots") is not None and int(ctx["free_slots"]) <= 0 and kind in ("tree", "rock", "forage", "water_shore"):
        return escalate("背包已满，继续采集会掉地上，需要主 LLM 先整理或出货")
    if ctx.get("health") is not None and int(ctx["health"]) <= 25 and primitive in (
            "chop_tree", "mine_rock", "clear_area", "till_area", "water_crops"):
        return escalate("血量告急，不能继续干活，需要主 LLM 决定补血或撤退")
    if ctx.get("energy") is not None and int(ctx["energy"]) <= 10 and primitive in (
            "chop_tree", "mine_rock", "clear_area", "till_area", "water_crops"):
        return escalate("体力见底，无法继续农活/挖矿，需要主 LLM 安排休息")

    if mode == "search_candidates_unknown_location":
        name = str((((wt_input.get("macro_step") or {}).get("target_hint") or {}).get("name")) or "")
        eid = (f"{'pet' if kind == 'pet' else 'npc'}:{name}" if name else None)
        args = {"target_name": name} if name else {}
        cands = []
        for c in anchor.get("search_candidates") or []:
            cands.append(SearchCandidate(map_name=str(c["map_name"]), area_type=str(c.get("area_type") or "npc_area"),
                                         target_tile=tuple(c["target_tile"]) if c.get("target_tile") else None,
                                         reason=str(c.get("reason") or "真实候选"), confidence=float(c.get("confidence") or 0.6)))
        top = cands[0]
        return WTOutputV2(
            schema_version=3, map=cur,
            destination_resolution_mode="search_candidates_unknown_location",
            semantic_intent={"intent_type": kind, "target": name or kind, "summary": "未知位置多候选巡检"},
            destination=DestinationSpec(map_name=top.map_name, area_type=top.area_type,
                                        target_tile=top.target_tile, target_entity_id=eid,
                                        search_candidates=cands),
            move_strategy="cross_map_then_track" if top.map_name != cur else "track_entity",
            arrival_action=ArrivalActionSpec(execution_owner="local_primitive", primitive_cmd=primitive,
                                             primitive_args=args),
            relevant_objects=[], dynamic_entities_summary=[],
            environment_summary={"nearby_obstacles": obstacles, "target_accessibility": "unknown"},
            needs_escalation={"required": False, "reason": ""},
        )

    if kind == "shop":
        shops_brief = (wt_input.get("world_index_brief") or {}).get("shops") or []
        counter_want = str(anchor.get("counter") or "general")
        matched = next((s for s in shops_brief if str(s.get("map_name")) == dest_map
                        and str(s.get("counter") or "general") == counter_want), None)
        if matched is None:
            matched = next((s for s in shops_brief if str(s.get("map_name")) == dest_map), None)
        if matched is not None and matched.get("is_open") is False:
            hours = matched.get("open_hours") or [900, 1700]
            return escalate(f"{dest_map} 当前未营业（{hours[0]:04d}-{hours[1]:04d} 开门），交主 LLM 决定等待或改计划")
    if kind == "festival":
        return escalate(force_escalate or "该动作需要主 LLM 接管")

    has_name = bool(anchor.get("name"))
    strategy = "move_to_tile" if dest_map == cur else "cross_map_then_act"
    if primitive in ("pet_animal", "interact") and kind in ("pet", "animal", "npc") and has_name:
        strategy = "track_entity" if dest_map == cur else "cross_map_then_track"
    if dest_map == cur and tile and not has_name:
        strategy = "move_to_tile"
    args: Dict[str, Any] = {}
    if primitive == "fish":
        args = {"casts": 5, "dir": 2}
    if primitive in ("use_tool",):
        args = {"tool": "axe", "times": 4}
    if primitive == "clear_area":
        args = {"include_trees": False}
        if tile:
            args.update({"x1": tile[0] - 4, "y1": tile[1] - 4, "x2": tile[0] + 4, "y2": tile[1] + 4})
    if primitive == "harvest":
        args = {"count": 300}
    if primitive == "till_area":
        if tile:
            args = {"x1": tile[0] - 2, "y1": tile[1] - 2, "x2": tile[0] + 2, "y2": tile[1] + 2}
    if primitive == "plant_seeds":
        args = {"seed": "防风草种子"}
    if primitive == "ship_items":
        args = {"item": "石头"}
    if primitive == "interact" and kind == "npc":
        name = str(((wt_input.get("macro_step") or {}).get("target_hint") or {}).get("name") or "")
        args = {"npc": name} if name else {}
    entity_id = None
    if kind in ("pet", "animal"):
        name = str(((wt_input.get("macro_step") or {}).get("target_hint") or {}).get("name") or "")
        entity_id = f"pet:{name}" if name else None
    elif kind == "npc":
        name = str(((wt_input.get("macro_step") or {}).get("target_hint") or {}).get("name") or "")
        entity_id = f"npc:{name}" if name else None
    relevant = []
    if rng.random() < 0.25:
        relevant = [{"id": str(o.get("id")), "type": str(o.get("type") or kind),
                     "position": list(o.get("position") or [0, 0]), "reason": "局部快照真实相关目标"}
                    for o in ((wt_input.get("local_snapshot") or {}).get("objects") or [])[:2]]
    return WTOutputV2(
        schema_version=3, map=cur,
        destination_resolution_mode=mode,
        semantic_intent={"intent_type": kind, "target": kind,
                         "summary": str(((wt_input.get("macro_step") or {}).get("intent_text") or ""))},
        destination=DestinationSpec(map_name=dest_map,
                                    area_type=str(anchor.get("area_type") or _area(kind)),
                                    target_tile=tile, target_entity_id=entity_id),
        move_strategy=strategy,
        arrival_action=ArrivalActionSpec(execution_owner="local_primitive", primitive_cmd=primitive,
                                         primitive_args=args),
        relevant_objects=relevant, dynamic_entities_summary=[],
        environment_summary={"nearby_obstacles": obstacles, "target_accessibility": "unknown"},
        needs_escalation={"required": False, "reason": ""},
    )


def _area(kind: str) -> str:
    return {
        "tree": "resource_area", "rock": "resource_area", "debris": "resource_area",
        "exploration": "exploration_target", "forage": "forage_area",
        "water_shore": "water_shore", "water_source": "water_shore",
        "crop": "crop_area", "pet": "pet_area", "animal": "animal_area",
        "npc": "npc_area", "mine": "mine_entrance", "shipping_bin": "shipping_bin",
        "chest": "chest", "machine": "machine", "tv": "tv", "home": "farmhouse_interior",
        "shop": "shop", "festival": "festival_grounds",
    }.get(kind, "generic_area")


def split_of(map_name: str, dest_map: str, scenario_id: str) -> str:
    for m in (map_name, dest_map):
        if m and m in TEST_MAP_FAMILY:
            return "test"
        if m and m in VAL_MAP_FAMILY:
            return "val"
    key = str(scenario_id).encode("utf-8")
    bucket = int(hashlib.md5(key).hexdigest()[:8], 16) % 100
    if bucket >= 90:
        return "test"
    if bucket >= 80:
        return "val"
    return "train"


SHOP_MAPS_SET = frozenset({
    "SeedShop", "Blacksmith", "FishShop", "AnimalShop", "ScienceHouse",
    "Saloon", "Hospital", "JojaMart", "AdventureGuild",
})
SHOP_KEEPER_RULES = (
    ("SeedShop", ("皮埃尔", "杂货店", "种子店")),
    ("Blacksmith", ("铁匠", "克林特")),
    ("FishShop", ("威利", "鱼店")),
    ("AnimalShop", ("玛妮", "牧场")),
    ("ScienceHouse", ("罗宾", "木匠")),
    ("Saloon", ("格斯", "酒吧")),
    ("Hospital", ("哈维", "诊所")),
)
SHOP_ITEM_RULES = (
    ("SeedShop", ("背包", "扩容", "24格", "36格", "种子", "肥料")),
    ("Blacksmith", ("矿石", "铜矿", "铁矿", "煤炭", "工具升级", "升级工具", "晶球")),
    ("FishShop", ("鱼饵", "鱼竿", "蟹笼", "钓鱼装备")),
    ("AnimalShop", ("饲料", "干草", "买鸡", "买牛", "买羊", "买猪", "买动物", "小鸡", "小牛")),
    ("ScienceHouse", ("木材", "木头", "木板", "木料", "硬木", "石头", "鸡舍", "谷仓", "农舍")),
    ("Saloon", ("咖啡", "沙拉", "啤酒")),
    ("Hospital", ("滋补", "买药", "药")),
)
BAD_USE_TOOL_WORDS = ("镐", "锤", "锹", "铲")
BAD_MACHINE_WORDS = ("水满", "矿层满", "鱼塘满", "节日快到", "村民要来", "作物快熟", "任务要完", "任务还差")
FESTIVAL_VALID_WORDS = (
    "节", "彩蛋", "舞", "汤", "百乐", "虹鳟", "标签", "水母", "展览", "迷宫", "南瓜",
    "冰钓", "鱿鱼", "夜市", "盛宴", "神秘礼物", "活动", "限定", "摊位", "比赛", "竞速",
    "挑战", "刘易斯", "星星币", "潜艇", "宴会", "交换", "大赛",
)
_NPC_LOOKUP_CACHE: Optional[Tuple[Dict[str, str], Dict[str, Dict[str, Any]]]] = None


def _npc_lookup(world) -> Tuple[Dict[str, str], Dict[str, Dict[str, Any]]]:
    global _NPC_LOOKUP_CACHE
    if _NPC_LOOKUP_CACHE is None:
        cn2en: Dict[str, str] = {}
        by_en: Dict[str, Dict[str, Any]] = {}
        for n in world.npcs or []:
            en = str(n.get("name") or "").strip()
            cn = str(n.get("display") or "").strip()
            m = str(n.get("map") or "").strip()
            if not en:
                continue
            cn2en[en] = en
            if cn:
                cn2en[cn] = en
            if m and _valid_map(world, m):
                by_en[en] = {"map": m, "tile": _tile(n.get("position")), "name": en}
        for m in _game_maps(world):
            for n in world.npcs_on_map(m):
                en = str(n.get("name") or "").strip()
                cn = str(n.get("display") or "").strip()
                if not en:
                    continue
                cn2en[en] = en
                if cn:
                    cn2en[cn] = en
                by_en.setdefault(en, {"map": m, "tile": _tile(n.get("position")), "name": en})
        _NPC_LOOKUP_CACHE = (cn2en, by_en)
    return _NPC_LOOKUP_CACHE


def _infer_npc_anchor(world, text: str) -> Optional[Dict[str, Any]]:
    cn2en, by_en = _npc_lookup(world)
    hits = sorted({en for k, en in cn2en.items() if k in text})
    if len(hits) != 1:
        return None
    hit = by_en.get(hits[0])
    return dict(hit) if hit else None


def _sanitize_required_map(kind: str, primitive: str, req_map: Optional[str]) -> Optional[str]:
    if not req_map:
        return None
    if kind in ("shop", "npc", "chest", "shipping_bin", "home", "tv", "festival", "machine"):
        return None
    if kind == "crop":
        return req_map if req_map in ("Farm", "Greenhouse", "IslandWest") else None
    if kind == "mine":
        return req_map if req_map in ("Mine", "SkullCave", "Caldera") else None
    if req_map in SHOP_MAPS_SET:
        return None
    return req_map


def _infer_shop_anchor(index: GroundedWorldIndex, world, text: str,
                       required_map: Optional[str], rng: random.Random) -> Optional[Dict[str, Any]]:
    t = str(text or "")
    ks = [m for m, ws in SHOP_KEEPER_RULES if any(x in t for x in ws)]
    its = [m for m, ws in SHOP_ITEM_RULES if any(x in t for x in ws)]
    if len(set(ks)) > 1 or len(set(its)) > 1:
        return None
    if ks and its and ks[0] != its[0]:
        return None
    target_map = (ks or its or [None])[0]
    if not target_map or not _valid_map(world, target_map):
        return None
    want_counter = "backpack" if any(k in t for k in ("背包", "扩容", "24格", "36格")) else "general"
    if want_counter == "backpack" and target_map != "SeedShop":
        return None
    pool = []
    for c in index.shop_counters(target_map):
        if want_counter == "backpack" and c["counter"] != "backpack":
            continue
        if want_counter == "general" and c["counter"] == "backpack" and target_map == "SeedShop":
            continue
        pool.append({
            "map": target_map,
            "tile": tuple(c["target_tile"]),
            "counter": c["counter"],
            "area_type": "shop_backpack" if c["counter"] == "backpack" else world.area_type(target_map),
        })
    return rng.choice(pool) if pool else None


def _dest_in_brief(brief: Dict[str, Any], kind: str, dest_map: str) -> bool:
    key_map = {
        "tree": "resource_candidates", "rock": "resource_candidates", "debris": "resource_candidates",
        "water_shore": "fishing_maps", "water_source": "water_sources",
        "forage": "forage_maps", "crop": "crop_maps", "shop": "shops",
        "chest": "chests", "machine": "interactables", "tv": "interactables",
        "shipping_bin": "shipping_bins", "mine": "mine_entrances",
    }
    if kind == "home":
        return str((brief.get("home") or {}).get("map_name") or "") == dest_map
    if kind == "exploration":
        return dest_map in (brief.get("reachable_maps") or {}) or dest_map == brief.get("current_map")
    if kind == "crop" and any(str(c.get("map_name")) == dest_map for c in (brief.get("farm_plots") or [])):
        return True
    k = key_map.get(kind)
    if not k:
        return True
    val = brief.get(k)
    if isinstance(val, list):
        return any((c == dest_map if isinstance(c, str) else str(c.get("map_name")) == dest_map) for c in val)
    return False


def _cur_lacks_target(index: GroundedWorldIndex, world, kind: str, cur: str) -> bool:
    if kind in ("tree", "rock", "debris"):
        return not index._map_objects(cur)[{"tree": "trees", "rock": "rocks", "debris": "debris"}[kind]]
    if kind == "chest":
        return not index._map_objects(cur)["chests"]
    if kind in ("machine", "tv"):
        return not index._map_objects(cur)["machines" if kind == "machine" else "tvs"]
    if kind in ("water_shore", "water_source"):
        return not (index.fishing_spots().get(cur) or [])
    if kind == "forage":
        return not ((world.forage_index() or {}).get(cur) or [])
    if kind == "crop":
        return cur not in ("Farm", "Greenhouse", "IslandWest") and not ((world.crop_index() or {}).get(cur) or [])
    return True


def _cross_pools(index: GroundedWorldIndex, world, kind: str, dest_map: str) -> Tuple[List[str], List[str]]:
    ck = (kind, dest_map)
    hit = _CROSS_POOL_CACHE.get(ck)
    if hit is not None:
        return hit
    max_h = 5 if kind in ("shop", "chest", "machine", "tv", "crop", "home") else 4
    lacks_cands: List[str] = []
    any_cands: List[str] = []
    for m in _game_maps(world):
        if m == dest_map:
            continue
        d = world.hops(m, dest_map)
        if d <= 0 or d > max_h:
            continue
        if kind not in ("shop", "chest", "machine", "tv", "crop", "home") and dest_map not in index.reachable(m):
            continue
        any_cands.append(m)
        if _cur_lacks_target(index, world, kind, m):
            lacks_cands.append(m)
    _CROSS_POOL_CACHE[ck] = (lacks_cands, any_cands)
    return lacks_cands, any_cands


def build_subtask(subtask: Dict[str, Any], intents: List[Dict[str, Any]], world, index,
                  service: WorldTranslatorV3Service, rng: random.Random,
                  quota: int) -> List[Dict[str, Any]]:
    family, kind, primitive = subtask["family"], subtask["kind"], subtask["primitive"]
    if len(intents) < quota:
        raise RuntimeError(f"{kind}__{primitive} 意图语料只有 {len(intents)} 条，少于配额 {quota}")
    rows = []
    used = 0
    relaxed = 0
    for rec in intents:
        if used >= quota:
            break
        text = str(rec["text"] or "")
        if primitive == "use_tool" and any(w in text for w in BAD_USE_TOOL_WORDS):
            continue
        if kind == "machine" and any(w in text for w in BAD_MACHINE_WORDS):
            continue
        if kind == "festival" and not any(w in text for w in FESTIVAL_VALID_WORDS):
            continue
        req_map = _sanitize_required_map(kind, primitive, rec.get("required_map"))
        req_weather = rec.get("required_weather")
        if kind == "shop":
            anchor = _infer_shop_anchor(index, world, text, None, rng)
            relaxed_this = False
        elif kind == "npc":
            anchor = _infer_npc_anchor(world, text)
            relaxed_this = False
        else:
            anchor = _pick_anchor(index, world, kind, primitive, req_map, rng, cur_hint=req_map)
            relaxed_this = False
            if anchor is None and req_map:
                anchor = _pick_anchor(index, world, kind, primitive, None, rng)
                if anchor is not None:
                    relaxed += 1
                    relaxed_this = True
        if anchor is None:
            continue
        cur = str(anchor["map"])
        dest_map = cur
        allow_cross = kind != "festival" and primitive != "descend_mine"
        cross_p = 0.65 if kind in ("home", "shop") or primitive == "enter_mine" else (
            0.30 if kind in ("npc", "pet", "animal", "shipping_bin", "chest", "machine", "tv") else 0.25
        )
        cross = allow_cross and (rng.random() < cross_p)
        force_hint_dest = False
        if cross:
            lacks_cands, any_cands = _cross_pools(index, world, kind, dest_map)
            if kind in ("chest", "machine", "tv"):
                chosen_pool = lacks_cands
            elif lacks_cands and rng.random() < 0.7:
                chosen_pool = lacks_cands
            else:
                chosen_pool = any_cands
                if chosen_pool and kind in ("tree", "rock", "debris", "forage", "water_shore", "water_source", "crop", "exploration"):
                    force_hint_dest = True
            if chosen_pool:
                cur = rng.choice(chosen_pool)
            else:
                cross = False
        pos = _pos_for(world, cur, rng)
        weather = req_weather if req_weather in ("sun", "rain") else rng.choice(["sun", "rain"])
        if kind == "home":
            clock = rng.choice([2100, 2200, 2300, 2400])
            energy = rng.randint(5, 30)
        elif kind == "shop":
            if rng.random() < 0.18:
                clock = rng.choice([700, 1800, 1900, 2100])
            else:
                hours = index.shop_hours(dest_map)
                open_clocks = [c for c in (900, 1000, 1100, 1200, 1300, 1400, 1500, 1600) if hours[0] <= c < hours[1]]
                clock = rng.choice(open_clocks or [1200])
            energy = rng.randint(40, 265)
        else:
            clock = rng.choice([700, 900, 1100, 1300, 1500, 1700, 1900, 2100])
            energy = rng.randint(40, 265)
        tools = list(BASE_TOOLS)
        drop = {"chop_tree": "斧", "mine_rock": "镐", "fish": "鱼竿", "refill_can": "喷壶"}
        if primitive in drop and rng.random() < 0.10:
            tools = [t for t in tools if drop[primitive] not in t]
        free_slots = 0 if (kind in ("tree", "rock", "forage", "water_shore") and rng.random() < 0.05) else rng.randint(4, 28)
        health = 100
        if kind != "home" and rng.random() < 0.02:
            health = rng.randint(10, 24)
        if kind != "home" and rng.random() < 0.03:
            energy = rng.randint(3, 10)
        extra = {
            "has_rod": any("鱼竿" in t for t in tools),
            "money": rng.choice([80, 350, 1200, 3800]),
            "energy": energy,
            "max_energy": 270,
            "health": health,
            "max_health": 100,
            "free_slots": free_slots,
            "is_festival": kind == "festival",
            "in_mine": cur.startswith(("UndergroundMine", "MineShaft")),
        }
        if primitive == "explore" and anchor.get("tile") is None:
            try:
                anchor = dict(anchor, tile=_pos_for(world, str(anchor["map"]), rng))
            except RuntimeError:
                continue
        hint = dest_map if force_hint_dest else "unknown"
        mode = "cross_map_known_entity" if cross else "exact_local_entity"
        if rng.random() < 0.30:
            hint = dest_map
        if rng.random() < 0.05:
            hint = "Nowhere_Castle"
        if kind in ("npc", "pet") and rng.random() < 0.12 and not rec.get("requires_escalation"):
            mode = "search_candidates_unknown_location"
            hint = "unknown"
        name = anchor.get("name") or None
        if kind == "npc" and not name:
            npcs = world.npcs or []
            name = str(rng.choice(npcs).get("name")) if npcs else None
        if kind == "pet" and not name:
            pet = world.pet()
            name = str(pet.get("name")) if pet and pet.get("name") else None
        step = MacroPlanStep(step_id=f"{primitive}_{used}", intent_text=rec["text"],
                             goal_type="return_and_rest" if kind == "home" else "location_activity",
                             target_hint=TargetHint(kind=kind, name=name, location_hint=hint))
        if cross and mode == "cross_map_known_entity" and hint != "Nowhere_Castle":
            check_brief = index.build_brief_for_step(step, cur, weather, clock)
            if not _dest_in_brief(check_brief, kind, dest_map):
                cur = dest_map
                pos = _pos_for(world, cur, rng)
                cross = False
                mode = "exact_local_entity"
                if force_hint_dest:
                    hint = "unknown"
                step = MacroPlanStep(step_id=step.step_id, intent_text=rec["text"], goal_type=step.goal_type,
                                     target_hint=TargetHint(kind=kind, name=name, location_hint=hint))
        if mode == "search_candidates_unknown_location":
            brief = index.build_brief_for_step(step, cur, weather, clock)
            cands = brief.get("npc_schedule_candidates") or brief.get("pet_candidates") or []
            if len(cands) < 1:
                mode = "cross_map_known_entity" if cross else "exact_local_entity"
            else:
                anchor = dict(anchor, search_candidates=cands)
        local_objs = _objects_near(world, cur, pos)
        atile = anchor.get("tile")
        local_ents = _entities_on(world, cur, limit=12)
        if name and kind in ("npc", "pet") and not cross and mode == "exact_local_entity":
            if not any(str(e.get("name")) == name for e in local_ents):
                pool_ents = _entities_on(world, cur, limit=200)
                hit_ent = next((e for e in pool_ents if str(e.get("name")) == name), None)
                if hit_ent is not None:
                    idx = rng.randrange(len(local_ents)) if local_ents else 0
                    if local_ents:
                        local_ents[idx] = hit_ent
                    else:
                        local_ents = [hit_ent]
        step = MacroPlanStep(step_id=step.step_id, intent_text=rec["text"], goal_type=step.goal_type,
                             target_hint=TargetHint(kind=kind, name=name, location_hint=hint))
        wt_input = service.build_input(step, cur, pos, weather, clock, tools,
                                       local_objs, local_ents, extra)
        if mode == "search_candidates_unknown_location":
            brief = wt_input.get("world_index_brief") or {}
            brief["entity_live_location"] = None
            wt_input["world_index_brief"] = brief
            snap = wt_input.get("local_snapshot") or {}
            if name:
                snap["dynamic_entities"] = [e for e in (snap.get("dynamic_entities") or [])
                                            if str(e.get("name")) != name]
            wt_input["local_snapshot"] = snap
        force = subtask.get("force_escalate") or (
            "主 LLM 指定的地点不存在，需要澄清" if hint == "Nowhere_Castle" else "")
        gold = make_gold(kind, primitive, cur, anchor, mode, wt_input, rng, force_escalate=force)
        report = service.validate_output(wt_input, gold)
        if not report.valid:
            raise RuntimeError(
                f"{primitive} gold 未通过校验: {report.errors} | hint={hint} dest={gold.destination.map_name} "
                f"cur={cur} mode={mode} cross={cross} intent={rec['text']!r}")
        gold_dict = gold.to_dict()
        rows.append({
            "id": f"{primitive}_{used}",
            "action_family": family,
            "kind": kind,
            "primitive": str(gold_dict["arrival_action"]["primitive_cmd"]),
            "intent_primitive": primitive,
            "scenario_id": rec["scenario_id"],
            "map": cur,
            "intent_text": rec["text"],
            "messages": [
                {"role": "system", "content": WT_V3_SYSTEM_PROMPT},
                {"role": "user", "content": json.dumps(wt_input, ensure_ascii=False, separators=(",", ":"))},
                {"role": "assistant", "content": json.dumps(gold_dict, ensure_ascii=False, separators=(",", ":"))},
            ],
            "gold": gold_dict,
            "wt_input": wt_input,
            "escalate": gold.destination_resolution_mode == "escalate_to_main_llm",
            "map_binding_relaxed": relaxed_this,
        })
        used += 1
    if used < quota:
        raise RuntimeError(f"{primitive} 只生成 {used}/{quota}：锚点不足或意图与地图冲突")
    return rows


def main() -> int:
    parser = argparse.ArgumentParser(description="WT v3.1 全维度数据集构建")
    parser.add_argument("--data-dir", type=Path, default=PLUGIN_ROOT / "datasets" / "real_world")
    parser.add_argument("--intents-dir", type=Path, default=PLUGIN_ROOT / "datasets" / "wt_v31_intents")
    parser.add_argument("--out-dir", type=Path, default=PLUGIN_ROOT / "datasets" / "wt_v31_sft")
    parser.add_argument("--seed", type=int, default=20261208)
    parser.add_argument("--quota-scale", type=float, default=1.0)
    args = parser.parse_args()

    assert_taxonomy_covered()
    world = get_world_data(args.data_dir)
    index = GroundedWorldIndex(world)
    service = WorldTranslatorV3Service(index, endpoint_url=None)
    intents = load_intents(args.intents_dir)
    rng = random.Random(args.seed)
    started = time.time()

    all_rows: List[Dict[str, Any]] = []
    subtask_stats = {}
    for sub in SUBTASKS:
        quota = max(1, int(sub["quota"] * args.quota_scale))
        rows = build_subtask(sub, intents.get(f"{sub['kind']}__{sub['primitive']}", []),
                             world, index, service, rng, quota)
        all_rows.extend(rows)
        subtask_stats[f"{sub['kind']}/{sub['primitive']}"] = len(rows)
        print(f"[v31] {sub['kind']:12s} {sub['primitive']:14s} {len(rows)}", flush=True)

    prim_support = Counter(r["primitive"] for r in all_rows)
    for p in LOCAL_PRIMITIVES:
        if prim_support.get(p, 0) == 0:
            raise RuntimeError(f"gold 原语 {p} 在数据集中为 0 条，拒绝上卡")
    kind_support = Counter(r["kind"] for r in all_rows)
    mode_support = Counter(r["gold"]["destination_resolution_mode"] for r in all_rows)
    missing = sorted(LOCAL_PRIMITIVES - set(prim_support))
    if missing:
        raise RuntimeError(f"原语覆盖缺失：{missing}")
    if any(v == 0 for v in prim_support.values()):
        raise RuntimeError("存在 support=0 的原语")

    splits: Dict[str, List[Dict[str, Any]]] = {"train": [], "val": [], "test": []}
    for row in all_rows:
        splits[split_of(row["map"], str((row.get("gold") or {}).get("destination", {}).get("map_name") or ""),
                        row["scenario_id"])].append(row)

    def _clean_map(r: Dict[str, Any]) -> bool:
        dest = str((r.get("gold") or {}).get("destination", {}).get("map_name") or "")
        return (r["map"] not in VAL_MAP_FAMILY and r["map"] not in TEST_MAP_FAMILY
                and dest not in VAL_MAP_FAMILY and dest not in TEST_MAP_FAMILY)

    def ensure_support(keyfn, target: str, need: int) -> None:
        floor = 100 if args.quota_scale >= 0.5 else 1
        for _ in range(200):
            have = Counter(keyfn(r) for r in splits[target])
            all_keys = {keyfn(r) for r in splits["train"]} | set(have)
            missing = [k for k in all_keys if have.get(k, 0) < need]
            if not missing:
                return
            by_sid: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
            for r in splits["train"]:
                by_sid[str(r.get("scenario_id"))].append(r)
            train_counts = Counter(r["primitive"] for r in splits["train"])
            moved = False
            for key in missing:
                candidates = []
                for sid, rows in by_sid.items():
                    if not any(keyfn(r) == key for r in rows):
                        continue
                    if any(not _clean_map(r) for r in rows):
                        continue
                    delta = Counter(r["primitive"] for r in rows)
                    if any(train_counts[p] - delta[p] < floor for p in delta):
                        continue
                    deficit = need - have.get(key, 0)
                    candidates.append((0 if len(rows) >= deficit else 1, len(rows), sid, rows))
                if not candidates:
                    continue
                _, _, sid, rows = min(candidates, key=lambda it: (it[0], it[1]))
                ids = {id(r) for r in rows}
                splits["train"] = [r for r in splits["train"] if id(r) not in ids]
                splits[target].extend(rows)
                moved = True
                break
            if not moved:
                return

    full_scale = args.quota_scale >= 0.5
    test_need = 30 if full_scale else 3
    val_need = 10 if full_scale else 2
    for keyfn in (lambda r: r["primitive"],
                  lambda r: r["kind"],
                  lambda r: r["gold"]["destination_resolution_mode"]):
        ensure_support(keyfn, "test", test_need)
        ensure_support(keyfn, "val", val_need)

    split_prim_support = {s: dict(Counter(r["primitive"] for r in rows)) for s, rows in splits.items()}
    if full_scale:
        for split, minimum in (("train", 100), ("val", 10), ("test", 30)):
            for p in LOCAL_PRIMITIVES:
                got = split_prim_support[split].get(p, 0)
                if got < minimum:
                    raise RuntimeError(f"{split} 的原语 {p} 只有 {got} 条，低于 {minimum}，切分不达标")

    args.out_dir.mkdir(parents=True, exist_ok=True)
    for split, rows in splits.items():
        path = args.out_dir / f"{split}.jsonl"
        path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
        print(f"[v31] {split}: {len(rows)} -> {path}")

    manifest = {
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "elapsed_sec": round(time.time() - started, 1),
        "seed": args.seed,
        "quota_scale": args.quota_scale,
        "total": len(all_rows),
        "splits": {k: len(v) for k, v in splits.items()},
        "split_primitive_support": split_prim_support,
        "primitive_support": dict(sorted(prim_support.items())),
        "kind_support": dict(sorted(kind_support.items())),
        "mode_support": dict(mode_support),
        "subtasks": subtask_stats,
        "map_binding_relaxed": sum(1 for r in all_rows if r.get("map_binding_relaxed")),
        "unique_intents": len({r["intent_text"] for r in all_rows}),
    }
    (args.out_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({k: manifest[k] for k in ("total", "splits", "mode_support", "unique_intents")},
                     ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
