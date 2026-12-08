"""WT v3 十二动作族均衡数据集构建器（离线 Oracle + 物理真值硬校验）。"""
from __future__ import annotations

import argparse
import json
import random
import re
import sys
import time
import urllib.request
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

PLUGIN_ROOT = Path(__file__).resolve().parents[2]
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from agent.grounding.wt_index import GroundedWorldIndex
from agent.grounding.wt_schema import WT_V3_SYSTEM_PROMPT
from agent.grounding.wt_service import WorldTranslatorV3Service
from agent.grounding.wt_taxonomy import (
    ACTION_FAMILIES,
    FAMILY_TARGET_QUOTAS,
    KIND_TO_PRIMITIVES,
    PRIMITIVE_REQUIRED_TOOL,
    TEST_MAP_FAMILY,
    VAL_MAP_FAMILY,
    primitive_to_family,
)
from agent.perception.world_data import get_world_data
from agent.schemas_v2 import (
    ArrivalActionSpec,
    DestinationSpec,
    MacroPlanStep,
    TargetHint,
    WTOutputV2,
)

BASE_TOOLS = ["斧头", "锄头", "喷壶（水 40/40）", "十字镐", "镰刀", "竹鱼竿", "生锈的剑"]

FAMILY_KIND: Dict[str, str] = {
    "chop_tree": "tree",
    "mine_rock": "rock",
    "clear_area": "debris",
    "explore": "exploration",
    "fish": "water_shore",
    "crop_work": "crop",
    "refill_can": "water_source",
    "pet_animal": "pet",
    "npc_interact": "npc",
    "ship_items": "shipping_bin",
    "store_items": "chest",
    "home_and_escalate": "home",
}

OUTDOOR_MAPS = ("Farm", "Town", "Mountain", "Forest", "Beach", "Backwoods", "Woods",
                "BusStop", "Railroad", "Desert", "Mine")

def load_world(data_dir: Optional[Path]):
    world = get_world_data(data_dir)
    if not world.map_names():
        raise RuntimeError(f"world 数据为空：{data_dir}")
    return world

def player_pos(world, map_name: str, rng: random.Random) -> Tuple[int, int]:
    payload = world.map_payload(map_name) or {}
    w = int(payload.get("width") or 0)
    h = int(payload.get("height") or 0)
    passability = payload.get("passability") or []
    cells: List[Tuple[int, int]] = []
    for y in range(min(h, len(passability))):
        row = passability[y] or []
        for x in range(min(w, len(row))):
            info = row[x] or {}
            if info.get("passable") and not info.get("touch_warp"):
                cells.append((x, y))
    if not cells:
        raise RuntimeError(f"{map_name} 没有可站立格，无法生成真实玩家位置")
    mid = sorted(cells, key=lambda c: abs(c[0] - w / 2) + abs(c[1] - h / 2))[: max(1, len(cells) // 2)]
    return rng.choice(mid)

def make_gold(world, wt_input: Dict[str, Any], family: str, rng: random.Random) -> WTOutputV2:
    """按动作族生成物理真值 gold；任何缺前提都返回 escalate gold（不是丢掉样本）。"""
    step = wt_input["macro_step"]
    ctx = wt_input["player_context"]
    brief = wt_input["world_index_brief"]
    cur = str(ctx["map"])
    kind = str(step["target_hint"]["kind"])
    tools = set(t.lower() for t in (ctx.get("inventory_tools") or []))
    obstacles = len((wt_input.get("local_snapshot") or {}).get("objects") or [])

    def esc(reason: str) -> WTOutputV2:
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

    def out(mode: str, dest_map: str, tile: Optional[Tuple[int, int]], primitive: str,
            args: Optional[Dict[str, Any]] = None, strategy: str = "move_to_tile") -> WTOutputV2:
        if primitive in PRIMITIVE_REQUIRED_TOOL:
            token = PRIMITIVE_REQUIRED_TOOL[primitive]
            if not _tool_present(tools, token):
                return esc(f"缺少必需工具 {token}，不能本地执行 {primitive}")
        return WTOutputV2(
            schema_version=3, map=cur,
            destination_resolution_mode=mode,
            semantic_intent={"intent_type": kind, "target": kind, "summary": step["intent_text"]},
            destination=DestinationSpec(map_name=dest_map, area_type=_area_for(family),
                                        target_tile=tile,
                                        target_entity_id=(f"pet:{step['target_hint']['name']}"
                                                          if kind in ("pet", "animal") and step["target_hint"].get("name")
                                                          else f"npc:{step['target_hint']['name']}"
                                                          if kind == "npc" and step["target_hint"].get("name") else None)),
            move_strategy=strategy,
            arrival_action=ArrivalActionSpec(execution_owner="local_primitive", primitive_cmd=primitive,
                                             primitive_args=args or {}),
            relevant_objects=[], dynamic_entities_summary=[],
            environment_summary={"nearby_obstacles": obstacles, "target_accessibility": "unknown"},
            needs_escalation={"required": False, "reason": ""},
        )

    if family in ("chop_tree", "mine_rock", "clear_area"):
        cands = brief.get("resource_candidates") or []
        if not cands:
            return esc(f"当前可达范围没有真实的 {kind} 目标")
        cand = cands[0]
        tile = tuple(cand["target_tile"]) if cand.get("target_tile") else None
        dest = str(cand["map_name"])
        mode = "exact_local_entity" if dest == cur else "cross_map_known_entity"
        strategy = "move_to_tile" if dest == cur else "cross_map_then_act"
        primitive = {"tree": "chop_tree", "rock": "mine_rock", "debris": "clear_area"}[kind]
        return out(mode, dest, tile, primitive, {}, strategy)

    if family == "explore":
        pos = player_pos(world, cur, rng)
        payload = world.map_payload(cur) or {}
        cells = []
        passability = payload.get("passability") or []
        for dy in range(-6, 7):
            for dx in range(-6, 7):
                x, y = pos[0] + dx, pos[1] + dy
                if 0 <= y < len(passability) and 0 <= x < len(passability[y]):
                    if (passability[y][x] or {}).get("passable"):
                        cells.append((x, y))
        if not cells:
            return esc("当前地图没有可巡游的落点")
        return out("exact_local_entity", cur, rng.choice(cells), "explore", {}, "move_to_tile")

    if family == "fish":
        spots = brief.get("fishing_spots") or {}
        for m in [cur] + [x for x in (brief.get("fishing_maps") or []) if x != cur]:
            if spots.get(m):
                spot = spots[m][0]
                return out("exact_local_entity" if m == cur else "cross_map_known_entity",
                           m, tuple(spot["stand"]), "fish",
                           {"casts": 5, "dir": int(spot["dir"])},
                           "move_to_tile" if m == cur else "cross_map_then_act")
        return esc("当前可达范围没有真实可钓岸边")

    if family == "refill_can":
        for cand in brief.get("water_sources") or []:
            m = str(cand["map_name"])
            return out("exact_local_entity" if m == cur else "cross_map_known_entity",
                       m, tuple(cand["target_tile"]), "refill_can", {},
                       "move_to_tile" if m == cur else "cross_map_then_act")
        return esc("当前可达范围没有可灌水的水边")

    if family == "crop_work":
        cands = brief.get("crop_maps") or []
        if cands:
            cand = cands[0]
            m = str(cand["map_name"])
            return out("exact_local_entity" if m == cur else "cross_map_known_entity",
                       m, tuple(cand["target_tile"]), "harvest", {},
                       "move_to_tile" if m == cur else "cross_map_then_act")
        crop_tiles = (world.crop_index() or {}).get(cur) or []
        if crop_tiles:
            c = crop_tiles[0]
            return out("exact_local_entity", cur, (int(c["x"]), int(c["y"])), "water_crops", {"count": 300})
        return esc("当前没有可收获/可浇水的真实作物")

    if family == "pet_animal":
        name = str(step["target_hint"].get("name") or "")
        pet = world.pet(name or None)
        if not pet or not pet.get("map"):
            return esc("没有真实宠物数据")
        m = str(pet["map"])
        pos = pet.get("position") or []
        tile = (int(pos[0]), int(pos[1])) if len(pos) == 2 else None
        return out("exact_local_entity" if m == cur else "cross_map_known_entity",
                   m, tile, "pet_animal", {}, "track_entity" if m == cur else "cross_map_then_track")

    if family == "npc_interact":
        name = str(step["target_hint"].get("name") or "")
        if not name:
            return esc("NPC 目标缺少名字")
        for cand in brief.get("npc_schedule_candidates") or []:
            m = str(cand["map_name"])
            tile = tuple(cand["target_tile"]) if cand.get("target_tile") else None
            return out("exact_local_entity" if m == cur else "cross_map_known_entity",
                       m, tile, "interact", {}, "track_entity" if m == cur else "cross_map_then_track")
        live = brief.get("entity_live_location") or {}
        if str(live.get("name") or "") == name and live.get("map_name"):
            m = str(live["map_name"])
            return out("exact_local_entity" if m == cur else "cross_map_known_entity",
                       m, None, "interact", {}, "track_entity" if m == cur else "cross_map_then_track")
        return esc(f"没有 {name} 的真实位置线索")

    if family == "ship_items":
        bins = brief.get("shipping_bins") or []
        if not bins:
            return esc("真实地图里没有找到发货箱")
        m = str(bins[0]["map_name"])
        return out("exact_local_entity" if m == cur else "cross_map_known_entity",
                   m, tuple(bins[0]["target_tile"]), "ship_items", {},
                   "move_to_tile" if m == cur else "cross_map_then_act")

    if family == "store_items":
        chests = brief.get("chests") or []
        if not chests:
            return esc("当前地图没有真实箱子")
        return out("exact_local_entity", cur, tuple(chests[0]["target_tile"]), "store_items", {},
                   "move_to_tile")

    if family == "home_and_escalate":
        home = (brief.get("home") or {}).get("map_name")
        if not home:
            return esc("没有真实农舍地图")
        return out("exact_local_entity" if home == cur else "cross_map_known_entity",
                   home, None, "sleep", {},
                   "none" if home == cur else "cross_map_then_act")

    raise RuntimeError(f"未知动作族 {family}")

def _tool_present(tools: set, token: str) -> bool:
    token = token.lower()
    for t in tools:
        if token in t:
            return True
        if token == "axe" and "斧" in t:
            return True
        if token == "pickaxe" and "镐" in t:
            return True
        if token == "fishingrod" and ("鱼竿" in t or "rod" in t):
            return True
        if token == "wateringcan" and ("喷壶" in t or "水壶" in t):
            return True
    return False

def _area_for(family: str) -> str:
    return {
        "chop_tree": "resource_area", "mine_rock": "resource_area", "clear_area": "resource_area",
        "explore": "exploration_target", "fish": "water_shore", "refill_can": "water_shore",
        "crop_work": "crop_area", "pet_animal": "pet_area", "npc_interact": "npc_area",
        "ship_items": "shipping_bin", "store_items": "chest", "home_and_escalate": "farmhouse_interior",
    }[family]

def rewrite_with_teacher(base_url: str, model: str, intent: str, family: str,
                         timeout: float = 60.0) -> List[str]:
    payload = {
        "model": model, "temperature": 0.8, "max_tokens": 256,
        "chat_template_kwargs": {"enable_thinking": False},
        "messages": [{"role": "user", "content": TEACHER_PROMPT.format(intent=intent, family=family)}],
    }
    req = urllib.request.Request(f"{base_url.rstrip('/')}/chat/completions",
                                 data=json.dumps(payload).encode("utf-8"),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = json.loads(resp.read().decode("utf-8"))
    content = body["choices"][0]["message"]["content"]
    arr = json.loads(content)
    if not isinstance(arr, list) or not arr:
        raise RuntimeError(f"强师改写返回非法结构: {content[:200]}")
    return [str(x).strip() for x in arr if str(x).strip()][:4]

def split_of(map_name: str, phrase_cluster: int) -> str:
    if map_name in TEST_MAP_FAMILY or phrase_cluster % 10 == 9:
        return "test"
    if map_name in VAL_MAP_FAMILY or phrase_cluster % 10 == 8:
        return "val"
    return "train"

_W: Dict[str, Any] = {}
_PASSABLE: Dict[str, List[Tuple[int, int]]] = {}
_OBJECTS: Dict[str, List[Tuple[int, int, Dict[str, Any]]]] = {}
_ENTITIES: Dict[str, List[Dict[str, Any]]] = {}
_INTENTS: Dict[str, List[str]] = {}


def _init_worker(data_dir: Optional[str], teacher_url: str, teacher_model: str,
                 intents_dir: Optional[str]) -> None:
    world = load_world(Path(data_dir) if data_dir else None)
    index = GroundedWorldIndex(world)
    _W.update(world=world, index=index, teacher_url=teacher_url, teacher_model=teacher_model)
    if intents_dir:
        root = Path(intents_dir)
        for family in ACTION_FAMILIES:
            path = root / f"{family}.jsonl"
            if not path.exists():
                raise RuntimeError(f"缺少意图语料 {path}：先运行 gen_wt_v3_intents.py")
            texts = [json.loads(line)["text"] for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
            _INTENTS[family] = texts


def _passable_cells(world, map_name: str) -> List[Tuple[int, int]]:
    if map_name in _PASSABLE:
        return _PASSABLE[map_name]
    payload = world.map_payload(map_name) or {}
    w = int(payload.get("width") or 0)
    h = int(payload.get("height") or 0)
    passability = payload.get("passability") or []
    cells: List[Tuple[int, int]] = []
    for y in range(min(h, len(passability))):
        row = passability[y] or []
        for x in range(min(w, len(row))):
            info = row[x] or {}
            if info.get("passable") and not info.get("touch_warp"):
                cells.append((x, y))
    if not cells:
        raise RuntimeError(f"{map_name} 没有可站立格")
    _PASSABLE[map_name] = cells
    return cells


def _object_pool(world, map_name: str) -> List[Tuple[int, int, Dict[str, Any]]]:
    if map_name in _OBJECTS:
        return _OBJECTS[map_name]
    payload = world.map_payload(map_name) or {}
    pool: List[Tuple[int, int, Dict[str, Any]]] = []
    for obj in payload.get("objects") or []:
        x, y = int(obj.get("x") or 0), int(obj.get("y") or 0)
        pool.append((x, y, {"id": f"{obj.get('name')}:{x}:{y}", "type": str(obj.get("type") or "object"),
                            "name": str(obj.get("name") or ""), "position": [x, y]}))
    for tf in payload.get("terrain_features") or []:
        kind = str(tf.get("type") or "")
        if kind not in ("Tree", "HoeDirt", "Grass", "Bush"):
            continue
        x, y = int(tf.get("x") or 0), int(tf.get("y") or 0)
        name = "Tree" if kind == "Tree" else ("Crop" if tf.get("crop") else kind)
        pool.append((x, y, {"id": f"{name}:{x}:{y}", "type": kind.lower(),
                            "name": name, "position": [x, y]}))
    _OBJECTS[map_name] = pool
    return pool


def _entity_pool(world, map_name: str) -> List[Dict[str, Any]]:
    if map_name in _ENTITIES:
        return _ENTITIES[map_name]
    out: List[Dict[str, Any]] = []
    for npc in world.npcs_on_map(map_name):
        pos = npc.get("position") or [0, 0]
        out.append({"id": f"npc:{npc.get('name')}", "kind": "npc", "name": npc.get("name"),
                    "position": [int(pos[0]), int(pos[1])], "map": map_name})
    for pet in world.pets_on_map(map_name):
        pos = pet.get("position") or [0, 0]
        out.append({"id": f"pet:{pet.get('name')}", "kind": "pet", "name": pet.get("name"),
                    "position": [int(pos[0]), int(pos[1])], "map": map_name})
    _ENTITIES[map_name] = out
    return out


def _anchors_for(family: str) -> List[Tuple[str, Dict[str, Any]]]:
    world = _W["world"]
    index = _W["index"]
    kind = FAMILY_KIND[family]
    probe_name = str(world.npcs[0].get("name")) if kind == "npc" and world.npcs else None
    probe_maps = [m for m in world.map_names()
                  if m in OUTDOOR_MAPS or m in ("FarmHouse", "Greenhouse", "SeedShop",
                                                "AnimalShop", "Saloon", "ScienceHouse", "Town")]
    if family == "store_items":
        probe_maps = [m for m in world.map_names()
                      if (world.map_payload(m) or {}) and index._map_objects(m)["chests"]]
    if family == "explore":
        return [(m, {}) for m in probe_maps if world.map_payload(m)]
    out: List[Tuple[str, Dict[str, Any]]] = []
    for m in probe_maps:
        if not world.map_payload(m):
            continue
        step = MacroPlanStep(step_id="probe", intent_text="probe", goal_type="location_activity",
                             target_hint=TargetHint(kind=kind, name=probe_name))
        brief = index.build_brief_for_step(step, m, "sun", 800)
        if family in ("chop_tree", "mine_rock", "clear_area"):
            hit = bool(brief.get("resource_candidates"))
        elif family == "fish":
            hit = bool(brief.get("fishing_maps"))
        elif family == "refill_can":
            hit = bool(brief.get("water_sources"))
        elif family == "crop_work":
            hit = bool(brief.get("crop_maps"))
        elif family == "ship_items":
            hit = bool(brief.get("shipping_bins"))
        elif family == "store_items":
            hit = bool(brief.get("chests"))
        elif family == "home_and_escalate":
            hit = bool(brief.get("home"))
        elif family == "npc_interact":
            hit = bool(brief.get("npc_schedule_candidates") or brief.get("entity_live_location"))
        elif family == "pet_animal":
            hit = bool(brief.get("pet_candidates") or brief.get("entity_live_location"))
        else:
            hit = False
        if hit:
            out.append((m, brief))
    if not out:
        raise RuntimeError(f"动作族 {family} 在真实数据里没有任何锚点")
    return out


def generate_family(task: Tuple[str, int, int]) -> Dict[str, Any]:
    family, quota, seed = task
    world = _W["world"]
    index = _W["index"]
    service = WorldTranslatorV3Service(index, endpoint_url=None)
    rng = random.Random(seed)
    anchors = _anchors_for(family)
    records: List[Dict[str, Any]] = []
    used_intents: set = set()
    if not _INTENTS.get(family):
        raise RuntimeError(f"{family} 没有加载意图语料：禁止退化成模板句")
    if len(_INTENTS[family]) < quota:
        raise RuntimeError(f"{family} 意图语料只有 {len(_INTENTS[family])} 条，少于配额 {quota}；"
                           "请先用强师生成更多意图")
    if family == "npc_interact":
        names = [str(n.get("name")) for n in (world.npcs or []) if n.get("name")]
        pairs = []
        for text in _INTENTS[family]:
            hit = next((n for n in sorted(names, key=len, reverse=True) if n in text), "")
            if hit:
                pairs.append((hit, text))
        if len(pairs) < quota:
            raise RuntimeError(f"NPC 语料里能匹配真实村民名的只有 {len(pairs)} 条，少于配额 {quota}")
        rng.shuffle(pairs)
        intent_pool = pairs
    else:
        intent_pool = list(_INTENTS[family])
        rng.shuffle(intent_pool)
    escalates = 0
    attempts = 0
    while len(records) < quota:
        attempts += 1
        if attempts > quota * 40:
            raise RuntimeError(f"{family} 生成失败（{len(records)}/{quota}）")
        cur = rng.choice(anchors)[0]
        if family == "npc_interact":
            name, intent = intent_pool[len(records)]
            step = MacroPlanStep(
                step_id=f"{family}_{len(records)}",
                intent_text=intent,
                goal_type="location_activity",
                target_hint=TargetHint(kind=FAMILY_KIND[family], name=name),
            )
        else:
            intent = intent_pool[len(records)]
            pet_name = None
            if family == "pet_animal":
                pet = world.pet()
                if not pet or not pet.get("name"):
                    raise RuntimeError("真实数据里没有宠物，无法生成 pet_animal 样本")
                pet_name = str(pet.get("name"))
            step = MacroPlanStep(
                step_id=f"{family}_{len(records)}",
                intent_text=intent,
                goal_type="return_and_rest" if family == "home_and_escalate" else "location_activity",
                target_hint=TargetHint(kind=FAMILY_KIND[family], name=pet_name),
            )
        pos = rng.choice(_passable_cells(world, cur))
        tools = list(BASE_TOOLS)
        if family == "chop_tree" and rng.random() < 0.08:
            tools = [t for t in tools if "斧" not in t]
        extra = {
            "has_rod": any("鱼竿" in t for t in tools),
            "money": 1200, "energy": 240, "max_energy": 270,
            "health": 100, "max_health": 100, "free_slots": 20,
            "is_festival": False, "in_mine": cur.startswith(("Mine", "UndergroundMine")),
        }
        clock = rng.choice([700, 800, 900, 1000, 1100, 1300, 1500, 1700, 1900, 2100])
        if family == "home_and_escalate":
            clock = rng.choice([2100, 2200, 2300, 2350])
        if family == "fish":
            clock = rng.choice([700, 900, 1300, 1500, 1700, 1900])
        pool = _object_pool(world, cur)
        pool.sort(key=lambda it: abs(it[0] - pos[0]) + abs(it[1] - pos[1]))
        wt_input = service.build_input(
            step, cur, pos, rng.choice(["sun", "rain"]), clock, tools,
            [it[2] for it in pool[:16]], _entity_pool(world, cur)[:12], extra,
        )
        gold = make_gold(world, wt_input, family, rng)
        report = service.validate_output(wt_input, gold)
        if not report.valid:
            raise RuntimeError(f"{family} gold 未通过校验: {report.errors}")
        if gold.destination_resolution_mode == "escalate_to_main_llm":
            escalates += 1
            if family == "chop_tree" and "缺少必需工具" not in str(gold.arrival_action.escalation_reason):
                continue
        intent_text = step.intent_text
        if _W["teacher_url"]:
            intent_text = rng.choice(rewrite_with_teacher(
                _W["teacher_url"], _W["teacher_model"], intent_text, family))
        gold_dict = gold.to_dict()
        records.append({
            "id": f"{family}_{len(records)}",
            "action_family": family,
            "kind": FAMILY_KIND[family],
            "map": cur,
            "intent_text": intent_text,
            "messages": [
                {"role": "system", "content": WT_V3_SYSTEM_PROMPT},
                {"role": "user", "content": json.dumps(wt_input, ensure_ascii=False, separators=(",", ":"))},
                {"role": "assistant", "content": json.dumps(gold_dict, ensure_ascii=False, separators=(",", ":"))},
            ],
            "gold": gold_dict,
            "wt_input": wt_input,
            "escalate": gold.destination_resolution_mode == "escalate_to_main_llm",
        })
        if len(records) % 250 == 0:
            print(f"[WT v3] {family}: {len(records)}/{quota}", flush=True)
    return {"family": family, "records": records, "escalates": escalates,
            "anchors": len(anchors), "unique_intents": len({r["intent_text"] for r in records})}


def main() -> int:
    parser = argparse.ArgumentParser(description="构建 WT v3 12 动作族均衡数据集")
    parser.add_argument("--data-dir", type=Path, default=None)
    parser.add_argument("--out-dir", type=Path, default=PLUGIN_ROOT / "datasets" / "wt_v3_sft")
    parser.add_argument("--seed", type=int, default=20261208)
    parser.add_argument("--quota-scale", type=float, default=1.0)
    parser.add_argument("--teacher-url", type=str, default="")
    parser.add_argument("--teacher-model", type=str, default="Qwen/Qwen3-30B-A3B")
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--intents-dir", type=Path, default=PLUGIN_ROOT / "datasets" / "wt_v3_intents")
    args = parser.parse_args()

    quotas = {f: max(1, int(n * args.quota_scale)) for f, n in FAMILY_TARGET_QUOTAS.items()}
    total = sum(quotas.values())
    print(f"[WT v3] 配额 {total} 条，workers={args.workers}", flush=True)
    started = time.time()
    tasks = [(f, quotas[f], args.seed + idx) for idx, f in enumerate(ACTION_FAMILIES)]
    results: List[Dict[str, Any]] = []
    if args.workers <= 1:
        _init_worker(str(args.data_dir) if args.data_dir else None, args.teacher_url,
                     args.teacher_model, str(args.intents_dir))
        for task in tasks:
            results.append(generate_family(task))
    else:
        from concurrent.futures import ProcessPoolExecutor, as_completed
        with ProcessPoolExecutor(max_workers=args.workers, initializer=_init_worker,
                                 initargs=(str(args.data_dir) if args.data_dir else None,
                                           args.teacher_url, args.teacher_model,
                                           str(args.intents_dir))) as pool:
            futures = {pool.submit(generate_family, t): t[0] for t in tasks}
            for fut in as_completed(futures):
                fam = futures[fut]
                res = fut.result()
                results.append(res)
                print(f"[WT v3] {fam} 完成 {len(res['records'])} 条（锚点 {res['anchors']}）", flush=True)

    args.out_dir.mkdir(parents=True, exist_ok=True)
    splits: Dict[str, List[Dict[str, Any]]] = {"train": [], "val": [], "test": []}
    family_counts = Counter()
    escalate_counts = Counter()
    unique_intents: Dict[str, int] = {}
    for res in sorted(results, key=lambda r: r["family"]):
        family = res["family"]
        escalate_counts[family] = res["escalates"]
        unique_intents[family] = res["unique_intents"]
        for idx, rec in enumerate(res["records"]):
            split = split_of(rec["map"], idx)
            splits[split].append(rec)
            family_counts[(split, family)] += 1

    manifest = {
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "elapsed_sec": round(time.time() - started, 1),
        "workers": args.workers,
        "seed": args.seed,
        "quota_scale": args.quota_scale,
        "teacher": args.teacher_url or "none",
        "family_quotas": quotas,
        "family_counts": {f"{s}/{f}": n for (s, f), n in sorted(family_counts.items())},
        "unique_intents_by_family": unique_intents,
        "escalate_by_family": dict(escalate_counts),
        "splits": {s: len(v) for s, v in splits.items()},
        "schema_version": 3,
    }
    for split, rows in splits.items():
        path = args.out_dir / f"{split}.jsonl"
        with path.open("w", encoding="utf-8") as f:
            for row in rows:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
        print(f"[WT v3] {split}: {len(rows)} 条 -> {path}", flush=True)
    (args.out_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(manifest, ensure_ascii=False, indent=2))
    counts = Counter(r["action_family"] for r in splits["train"])
    if counts["explore"] / max(1, sum(counts.values())) > 0.12:
        raise RuntimeError("explore 占比超过 12%，配额失衡")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
