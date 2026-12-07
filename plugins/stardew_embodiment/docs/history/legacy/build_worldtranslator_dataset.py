# -*- coding: utf-8 -*-
"""从真实导出的 87 个 GameLocation 地图构建 WorldTranslator SFT 数据集。

数据来源：datasets/real_world/maps/*.json（游戏内 WorldDump 导出）。
标签规则只使用真实物体的类型/状态/坐标；不编造物体，不猜可达性。
按地图留出：Forest 验证、Mine 终测，其余地图训练。
"""
from __future__ import annotations

import argparse
import json
import random
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SYSTEM_PROMPT = (
    "你是星露谷 WorldTranslator（环境信息转换器）。"
    "根据输入地图对象、动态实体与 current_focus，仅输出与当前目标相关的结构化 JSON。"
    "严禁编造输入中不存在的 ID、坐标或状态；若无匹配物体必须诚实输出空列表 []；"
    "严禁推断路径可达性，environment_summary.target_accessibility 必须固定为 \"unknown\"。"
)

GOALS: List[Tuple[str, str]] = [
    ("collect_wood", "需要木材修鸡舍或做箱子"),
    ("clear_farm_debris", "清理农田里挡路的杂草、石头和树枝"),
    ("harvest_crops", "采收今天成熟的作物"),
    ("mine_ore", "找可敲的矿石和岩石"),
    ("forage", "捡路边成熟的野生采集物"),
    ("sell_items", "把东西放进出货箱换钱"),
    ("find_npc", "找一位村民聊天/送礼"),
    ("explore_surroundings", "看看周围有什么值得注意的东西"),
]

TRAIN_HOLDOUT_VAL = "Forest"
TRAIN_HOLDOUT_TEST = "Mine"


def _safe_name(name: str) -> str:
    return name.replace("\\", "/").replace("/", "__")


def _infer_object(obj: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    x, y = int(obj.get("x") or 0), int(obj.get("y") or 0)
    raw_name = str(obj.get("name") or "")
    display = str(obj.get("display") or raw_name)
    item_id = str(obj.get("item_id") or obj.get("qualified_id") or raw_name)
    name_l = raw_name.lower()
    otype = "object"
    state = "intact"
    interactable = True
    destructible = False
    break_cost = 0
    if "weeds" in name_l:
        otype, destructible, break_cost = "weed", True, 1
    elif "stone" in name_l or "boulder" in name_l or "rock" in name_l:
        otype, destructible, break_cost = "stone", True, 2
    elif "twig" in name_l or "branch" in name_l:
        otype, destructible, break_cost = "twig", True, 1
    elif "artifact spot" in name_l:
        otype, state = "artifact_spot", "available"
    elif "chest" in name_l:
        otype, state = "chest", "closed"
    elif bool(obj.get("is_spawned_object")):
        otype, state = "forage", "available"
    if bool(obj.get("ready_for_harvest")):
        state = "ready"
    return {
        "id": f"obj:{x}:{y}:{item_id}",
        "type": otype,
        "name": raw_name,
        "display": display,
        "position": [x, y],
        "state": state,
        "interactable": interactable,
        "destructible": destructible,
        "break_cost": break_cost,
    }


def _infer_terrain(tf: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    x, y = int(tf.get("x") or 0), int(tf.get("y") or 0)
    kind = str(tf.get("type") or "")
    if kind == "Tree":
        growth = int(tf.get("growth") or 0)
        stump = bool(tf.get("stump"))
        state = "stump" if stump else ("mature" if growth >= 3 else "sapling")
        return {
            "id": f"tree:{x}:{y}", "type": "tree", "name": "Tree", "display": "树",
            "position": [x, y], "state": state, "interactable": True,
            "destructible": True, "break_cost": 1 if stump or growth <= 2 else 3,
        }
    if kind == "HoeDirt":
        crop = tf.get("crop") or {}
        if not crop:
            return {
                "id": f"dirt:{x}:{y}", "type": "dirt", "name": "HoeDirt", "display": "耕地",
                "position": [x, y], "state": "tilled", "interactable": True,
                "destructible": False, "break_cost": 0,
            }
        state = "dead" if crop.get("dead") else ("mature" if crop.get("ready") else "growing")
        return {
            "id": f"crop:{x}:{y}", "type": "crop", "name": "Crop", "display": "作物",
            "position": [x, y], "state": state, "interactable": True,
            "destructible": False, "break_cost": 0,
        }
    if kind in ("Grass", "Bush"):
        return {
            "id": f"{kind.lower()}:{x}:{y}", "type": kind.lower(), "name": kind, "display": kind,
            "position": [x, y], "state": "intact", "interactable": True,
            "destructible": True, "break_cost": 1,
        }
    return None


def _infer_clump(rc: Dict[str, Any]) -> Dict[str, Any]:
    x, y = int(rc.get("x") or 0), int(rc.get("y") or 0)
    raw = str(rc.get("type") or "Rock")
    return {
        "id": f"clump:{x}:{y}", "type": "resource_clump", "name": raw, "display": raw,
        "position": [x, y], "state": "intact", "interactable": True,
        "destructible": True, "break_cost": 3,
    }


def _infer_furniture(f: Dict[str, Any]) -> Dict[str, Any]:
    x, y = int(f.get("x") or 0), int(f.get("y") or 0)
    return {
        "id": f"furniture:{x}:{y}", "type": "furniture", "name": str(f.get("name") or "Furniture"),
        "display": str(f.get("display") or f.get("name") or "家具"),
        "position": [x, y], "state": "intact", "interactable": True,
        "destructible": False, "break_cost": 0,
    }


def _infer_tile_action(tp: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    props = tp.get("props") or {}
    action = str(props.get("Action") or "")
    touch = str(props.get("TouchAction") or "")
    if not action and not touch:
        return None
    raw = action or touch
    head = raw.split(" ")[0] if raw else ""
    if head in ("Warp", "MagicWarp") and not action:
        return None
    x, y = int(tp.get("x") or 0), int(tp.get("y") or 0)
    otype = "door" if ("Door" in head or head in ("Warp", "LockedDoorWarp", "WarpCommunityCenter")) else "tile_action"
    return {
        "id": f"tile:{x}:{y}:{head or 'action'}", "type": otype, "name": head or "Action",
        "display": raw[:80], "position": [x, y], "state": "intact",
        "interactable": True, "destructible": False, "break_cost": 0,
    }


def _infer_building(b: Dict[str, Any]) -> Dict[str, Any]:
    x, y = int(b.get("x") or 0), int(b.get("y") or 0)
    btype = str(b.get("type") or "Building")
    otype = "shipping_bin" if "shipping" in btype.lower() else "building"
    return {
        "id": f"building:{x}:{y}", "type": otype, "name": btype, "display": btype,
        "position": [x, y], "state": "intact", "interactable": True,
        "destructible": False, "break_cost": 0,
    }


def build_objects(loc: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    objects: List[Dict[str, Any]] = []
    for raw in list(loc.get("objects") or []):
        item = _infer_object(raw)
        if item:
            objects.append(item)
    for raw in list(loc.get("terrain_features") or []):
        item = _infer_terrain(raw)
        if item:
            objects.append(item)
    for raw in list(loc.get("resource_clumps") or []):
        objects.append(_infer_clump(raw))
    for raw in list(loc.get("buildings") or []):
        objects.append(_infer_building(raw))
    for raw in list(loc.get("furniture") or []):
        objects.append(_infer_furniture(raw))
    for raw in list(loc.get("tile_properties") or []):
        item = _infer_tile_action(raw)
        if item:
            objects.append(item)

    entities: List[Dict[str, Any]] = []
    for npc in list(loc.get("characters") or []):
        name = str(npc.get("name") or "")
        if not name:
            continue
        entities.append(
            {
                "id": "npc:" + name,
                "kind": "monster" if npc.get("monster") else "npc",
                "name": name,
                "display": str(npc.get("display") or name),
                "position": [int(npc.get("x") or 0), int(npc.get("y") or 0)],
                "state": "hostile" if npc.get("monster") else "wandering",
            }
        )
    return objects, entities


def matches(goal: str, obj: Dict[str, Any], dist: int) -> bool:
    otype = obj["type"]
    state = obj["state"]
    if goal == "collect_wood":
        return otype == "tree" and state in ("mature", "stump")
    if goal == "clear_farm_debris":
        return otype in ("weed", "stone", "twig")
    if goal == "harvest_crops":
        return otype == "crop" and state == "mature"
    if goal == "mine_ore":
        return otype in ("stone", "resource_clump")
    if goal == "forage":
        return otype == "forage" and state == "available"
    if goal == "sell_items":
        return otype == "shipping_bin"
    if goal == "explore_surroundings":
        return obj.get("interactable") and dist <= 8
    return False


def _reason(rng: random.Random, obj: Dict[str, Any], goal: str, px: int, py: int) -> str:
    ox, oy = obj["position"]
    dist = abs(ox - px) + abs(oy - py)
    dx, dy = ox - px, oy - py
    vertical = "北" if dy < -1 else ("南" if dy > 1 else "")
    horizontal = "西" if dx < -1 else ("东" if dx > 1 else "")
    direction = f"{horizontal}{vertical}方向" if (horizontal or vertical) else "身旁"
    templates = [
        f"位于{direction}约 {dist} 格的 {obj['display']}（{obj['state']}），符合 {goal}",
        f"{obj['display']} 当前 {obj['state']}，距离 {dist} 格，可用于 {goal}",
        f"{goal} 优先候选：{direction} {dist} 格处发现 {obj['display']}",
        f"{obj['display']}({obj['state']}) 在{direction} {dist} 格，适合下一步操作",
    ]
    return rng.choice(templates)


def make_sample(
    loc: Dict[str, Any],
    objects: List[Dict[str, Any]],
    entities: List[Dict[str, Any]],
    rng: random.Random,
) -> Optional[Dict[str, Any]]:
    width, height = int(loc.get("width") or 0), int(loc.get("height") or 0)
    passability = loc.get("passability") or []
    if width <= 0 or height <= 0:
        return None
    candidates = [
        (x, y)
        for y in range(height)
        for x in range(width)
        if y < len(passability) and x < len(passability[y]) and passability[y][x].get("passable")
    ]
    if not candidates:
        return None
    px, py = rng.choice(candidates)

    ranked = sorted(
        objects,
        key=lambda o: abs(int(o["position"][0]) - px) + abs(int(o["position"][1]) - py),
    )
    nearby = ranked[:16]
    nearby_entities = sorted(
        entities,
        key=lambda e: abs(int(e["position"][0]) - px) + abs(int(e["position"][1]) - py),
    )[:8]

    # 先算这张快照里真正有匹配物的 goal，保证 80% 是正样本、20% 是困难负样本。
    matched_goals: List[str] = []
    for goal_name, _ in GOALS:
        if goal_name == "find_npc":
            if nearby_entities:
                matched_goals.append(goal_name)
            continue
        for obj in nearby:
            dist = abs(int(obj["position"][0]) - px) + abs(int(obj["position"][1]) - py)
            if matches(goal_name, obj, dist):
                matched_goals.append(goal_name)
                break
    if matched_goals and rng.random() < 0.8:
        goal = rng.choice(matched_goals)
        is_hard_negative = False
    else:
        negative_goals = [g for g, _ in GOALS if g not in matched_goals]
        goal = rng.choice(negative_goals or [g for g, _ in GOALS])
        is_hard_negative = True
    reason = next((r for g, r in GOALS if g == goal), "")
    if goal == "find_npc" and nearby_entities:
        goal = "find_" + str(nearby_entities[0]["name"])
        reason = f"找 {nearby_entities[0]['display']} 聊天或送礼"

    relevant: List[Dict[str, Any]] = []
    if not goal.startswith("find_") and goal != "find_npc":
        for obj in nearby:
            dist = abs(int(obj["position"][0]) - px) + abs(int(obj["position"][1]) - py)
            if not matches(goal, obj, dist):
                continue
            relevant.append(
                {
                    "id": obj["id"],
                    "type": obj["type"],
                    "name": obj["display"],
                    "display": obj["display"],
                    "position": list(obj["position"]),
                    "state": obj["state"],
                    "relevance": "high" if dist <= 6 else "medium",
                    "reason": _reason(rng, obj, goal, px, py),
                }
            )
    relevant = relevant[:8]

    nearby_obstacles = 0
    for obj in nearby:
        dist = abs(int(obj["position"][0]) - px) + abs(int(obj["position"][1]) - py)
        if dist <= 6 and obj.get("destructible"):
            nearby_obstacles += 1

    env_input = {
        "map": str(loc.get("name") or ""),
        "player": {"position": [px, py]},
        "current_focus": {"goal": goal, "intent_reason": reason},
        "objects": [
            {
                "id": o["id"],
                "type": o["type"],
                "name": o["display"],
                "display": o["display"],
                "position": o["position"],
                "state": o["state"],
                "interactable": o["interactable"],
                "destructible": o["destructible"],
                "break_cost": o["break_cost"],
            }
            for o in nearby
        ],
        "dynamic_entities": nearby_entities,
    }
    env_output = {
        "map": env_input["map"],
        "relevant_objects": relevant,
        "dynamic_entities_summary": [
            {
                "id": e["id"],
                "name": e["display"],
                "position": e["position"],
                "relation": f"距离玩家 {abs(int(e['position'][0])-px)+abs(int(e['position'][1])-py)} 格（{e['state']}）",
            }
            for e in nearby_entities
        ],
        "environment_summary": {
            "nearby_obstacles": nearby_obstacles,
            "target_accessibility": "unknown",
        },
    }
    return {
        "map": env_input["map"],
        "goal": goal,
        "is_hard_negative": bool(is_hard_negative),
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": json.dumps(env_input, ensure_ascii=False)},
            {"role": "assistant", "content": json.dumps(env_output, ensure_ascii=False)},
        ],
    }


def audit(rows: List[Dict[str, Any]]) -> None:
    for row in rows:
        env = json.loads(row["messages"][1]["content"])
        out = json.loads(row["messages"][2]["content"])
        assert out["environment_summary"]["target_accessibility"] == "unknown"
        valid = {o["id"]: tuple(o["position"]) for o in env["objects"]}
        for item in out["relevant_objects"]:
            assert item["id"] in valid, item["id"]
            assert valid[item["id"]] == tuple(item["position"]), (item["id"], item["position"])
        for ent in out["dynamic_entities_summary"]:
            assert str(ent["id"]).startswith("npc:")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", type=Path, default=Path(__file__).resolve().parents[1] / "datasets" / "real_world")
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument("--per-map", type=int, default=250)
    parser.add_argument("--seed", type=int, default=2026)
    args = parser.parse_args()

    data_dir: Path = args.data
    out_dir: Path = args.out or (data_dir / "wt")
    out_dir.mkdir(parents=True, exist_ok=True)
    rng = random.Random(args.seed)

    maps: Dict[str, Dict[str, Any]] = {}
    for path in sorted((data_dir / "maps").glob("*.json")):
        payload = json.loads(path.read_text(encoding="utf-8"))
        loc = payload.get("location") or {}
        name = str(loc.get("name") or "")
        if name:
            maps[name] = loc
    mines_dir = data_dir / "mines"
    if mines_dir.is_dir():
        for path in sorted(mines_dir.glob("level_*.json")):
            payload = json.loads(path.read_text(encoding="utf-8"))
            loc = payload.get("location") or {}
            name = str(loc.get("name") or path.stem)
            if name:
                maps[name] = loc
    if not maps:
        raise SystemExit("没有找到真实地图数据，先运行 export_real_world.py")

    train_rows: List[Dict[str, Any]] = []
    val_rows: List[Dict[str, Any]] = []
    test_rows: List[Dict[str, Any]] = []

    for name, loc in maps.items():
        objects, entities = build_objects(loc)
        if name == TRAIN_HOLDOUT_VAL:
            target = val_rows
        elif name == TRAIN_HOLDOUT_TEST:
            target = test_rows
        elif name.startswith("UndergroundMine"):
            try:
                level = int(name.replace("UndergroundMine", "").split("_")[0])
            except ValueError:
                level = 0
            target = test_rows if level >= 101 else (val_rows if level >= 81 else train_rows)
        else:
            target = train_rows
        limit = args.per_map if (objects or entities) else min(10, args.per_map)
        made = 0
        attempts = 0
        while made < limit and attempts < limit * 8:
            attempts += 1
            sample = make_sample(loc, objects, entities, rng)
            if sample is None:
                break
            target.append(sample)
            made += 1
        print(f"{name:24s} objects={len(objects):4d} entities={len(entities):2d} samples={made}")

    audit(train_rows)
    audit(val_rows)
    audit(test_rows)
    for filename, rows in (
        ("train.jsonl", train_rows),
        ("val_holdout_forest.jsonl", val_rows),
        ("test_holdout_mine.jsonl", test_rows),
    ):
        with (out_dir / filename).open("w", encoding="utf-8") as fp:
            for row in rows:
                fp.write(json.dumps(row, ensure_ascii=False) + "\n")
    manifest = {
        "maps": len(maps),
        "per_map": args.per_map,
        "train": len(train_rows),
        "val": len(val_rows),
        "test": len(test_rows),
        "holdout_val": TRAIN_HOLDOUT_VAL,
        "holdout_test": TRAIN_HOLDOUT_TEST,
        "source": str(data_dir),
    }
    (out_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"输出：{out_dir} | {manifest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
