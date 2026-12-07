# -*- coding: utf-8 -*-
"""WT 目的地锚定：location_hint 是真实地图时，不允许模型随机换图。"""
from __future__ import annotations

from typing import Any, Dict

from ..schemas_v2 import WTOutputV2
from .wt_schema import valid_maps_for_input


def anchor_location_hint(wt_input: Dict[str, Any], out: WTOutputV2) -> WTOutputV2:
    """用户/主 LLM 已给出真实地图名时，WT 的目的地必须锚定该地图。

    典型故障：主 LLM 说“去森林采集”，WT 偶尔把目的地接成 Backwoods/Desert；
    导致同一回合反复换图。location_hint 是真实地图时以它为准，动作/传感器仍由 WT 给。
    """
    hint = str((wt_input.get("macro_step") or {}).get("target_hint", {}).get("location_hint") or "")
    kind = str((wt_input.get("macro_step") or {}).get("target_hint", {}).get("kind") or "")
    if not hint or hint == "unknown":
        return out
    if hint not in valid_maps_for_input(wt_input):
        return out
    if kind not in ("forage", "fish", "water_shore", "mine", "area_exploration",
                    "exploration", "tree", "rock", "location_activity", "shop", "npc", "pet"):
        return out
    cur = str((wt_input.get("player_context") or {}).get("map") or "")
    out.destination.map_name = hint
    out.destination.target_tile = None
    out.destination_resolution_mode = "exact_local_entity" if hint == cur else "cross_map_known_entity"
    out.move_strategy = "move_to_tile" if hint == cur else "cross_map_then_act"
    if hint.startswith(("UndergroundMine", "MineShaft")):
        out.destination.area_type = "mine_interior"
    elif hint == "Mine":
        out.destination.area_type = "mine_entrance"
    elif kind == "fish" or kind == "water_shore":
        out.destination.area_type = "water_shore"
    elif kind == "shop":
        out.destination.area_type = "shop"
    else:
        out.destination.area_type = out.destination.area_type or "search_zone"
    return out
