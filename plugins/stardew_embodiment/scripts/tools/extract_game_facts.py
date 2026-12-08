#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""从本地 1.6.15 游戏数据（datasets/real_world/game_data）抽取玩法事实。

产出 datasets/wt_v3_facts.json：鱼/作物/任务/节日/怪物/礼物喜好/料理材料。
这些是游戏本体数据，比 Wiki 更权威；Wiki 只用来补充描述性语料。
"""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Any, Dict, List

PLUGIN_ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = PLUGIN_ROOT / "datasets" / "real_world" / "game_data"
OUT_DEFAULT = PLUGIN_ROOT / "datasets" / "wt_v3_facts.json"

SEASON_NAMES = {0: "春季", 1: "夏季", 2: "秋季", 3: "冬季"}


def load(name: str) -> Dict[str, Any]:
    path = DATA_DIR / f"Data__{name}.json"
    if not path.exists():
        raise FileNotFoundError(path)
    blob = json.loads(path.read_text(encoding="utf-8"))
    data = blob.get("data")
    if not isinstance(data, dict):
        raise RuntimeError(f"{path.name} 缺少 data 字典")
    return data


def object_names() -> Dict[str, str]:
    out: Dict[str, str] = {}
    for item_id, raw in load("Objects").items():
        if isinstance(raw, dict):
            name = str(raw.get("Name") or "").strip()
        else:
            name = str(raw).split("/")[0].strip()
        if name:
            out[str(item_id)] = name
    return out


def fish_facts(objs: Dict[str, str]) -> List[Dict[str, Any]]:
    out = []
    for item_id, raw in load("Fish").items():
        parts = str(raw).split("/")
        if len(parts) < 8:
            continue
        name = objs.get(str(item_id)) or parts[0]
        out.append({
            "id": str(item_id), "name": name, "difficulty": parts[1],
            "time": parts[5], "seasons": parts[6], "weather": parts[7],
        })
    return out


def crop_facts(objs: Dict[str, str]) -> List[Dict[str, Any]]:
    out = []
    for crop_id, raw in load("Crops").items():
        if not isinstance(raw, dict):
            continue
        seasons = [SEASON_NAMES.get(int(s), str(s)) for s in raw.get("Seasons") or []]
        harvest_id = str(raw.get("HarvestItemId") or "")
        name = objs.get(harvest_id) or f"crop_{crop_id}"
        phases = raw.get("DaysInPhase") or []
        out.append({"id": str(crop_id), "name": name, "seasons": seasons,
                    "days": sum(int(x) for x in phases),
                    "regrow": int(raw.get("RegrowDays") or -1)})
    return out


def quest_facts() -> List[Dict[str, Any]]:
    out = []
    for quest_id, raw in load("Quests").items():
        parts = str(raw).split("/")
        if len(parts) < 4:
            continue
        out.append({"id": str(quest_id), "type": parts[0], "title": parts[1],
                    "description": parts[2], "objective": parts[3]})
    return out


def festival_facts() -> List[Dict[str, Any]]:
    out = []
    for key, raw in load("Festivals__FestivalDates").items():
        m = re.match(r"(spring|summer|fall|winter)(\d+)", key)
        season = {"spring": "春季", "summer": "夏季", "fall": "秋季", "winter": "冬季"}.get(
            m.group(1) if m else "", "")
        out.append({"key": key, "name": str(raw).split("/")[0], "season": season,
                    "day": int(m.group(2)) if m else 0})
    return out


def monster_facts() -> List[Dict[str, Any]]:
    out = []
    for name, raw in load("Monsters").items():
        parts = str(raw).split("/")
        out.append({"name": name, "hp": parts[0] if parts else "", "damage": parts[1] if len(parts) > 1 else ""})
    return out


def gift_facts(objs: Dict[str, str]) -> Dict[str, List[str]]:
    data = load("NPCGiftTastes")
    universal: Dict[str, List[str]] = {}
    for key in ("Universal_Love", "Universal_Like", "Universal_Dislike", "Universal_Hate"):
        ids = str(data.get(key) or "").split()
        universal[key] = [objs.get(i, i) for i in ids][:20]
    return universal


def cooking_facts(objs: Dict[str, str]) -> List[Dict[str, Any]]:
    out = []
    for item_id, raw in load("CookingRecipes").items():
        parts = str(raw).split("/")
        out.append({"id": str(item_id), "name": objs.get(str(item_id), str(item_id)),
                    "ingredients": parts[0] if parts else ""})
    return out


def main() -> int:
    global DATA_DIR
    parser = argparse.ArgumentParser(description="抽取本地游戏玩法事实")
    parser.add_argument("--data-dir", type=Path, default=DATA_DIR)
    parser.add_argument("--out", type=Path, default=OUT_DEFAULT)
    args = parser.parse_args()
    DATA_DIR = args.data_dir

    objs = object_names()
    facts = {
        "source": "Stardew Valley 1.6.15 Data/*",
        "fish": fish_facts(objs),
        "crops": crop_facts(objs),
        "quests": quest_facts(),
        "festivals": festival_facts(),
        "monsters": monster_facts(),
        "gifts": gift_facts(objs),
        "cooking": cooking_facts(objs),
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(facts, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({k: len(v) for k, v in facts.items() if isinstance(v, list)}, ensure_ascii=False))
    print(f"-> {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
