# -*- coding: utf-8 -*-
"""WT v2 静态契约：系统提示词、JSON Schema、校验报告与纯辅助函数。"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List


WT_V2_SYSTEM_PROMPT = (
    "你是星露谷 WorldTranslator v2（本地语义接地与微规划模型）。"
    "输入包含主 LLM 下发的一条小计划 macro_step、玩家当前状态、真实世界紧凑索引 world_index_brief 与当前地图实体。"
    "你必须输出严格 JSON（WTOutputV2）："
    "1) 只能选择 world_index_brief 或 local_snapshot 中真实存在的 map_name / 坐标 / ID，严禁编造；"
    "2) 若 macro_step 去向不明（如 location_hint=unknown 的找小猫/找 NPC），优先查实时位置，"
    "命中当前图输出 exact_local_entity + track_entity，命中外图输出 cross_map_known_entity + cross_map_then_track，"
    "暂未定位输出 search_candidates_unknown_location 并按真实日程/习性给出有序 search_candidates；"
    "3) 到达后若属简单原语（fish/interact/pet_animal/harvest/water_crops/refill_can/sleep 等）设 execution_owner=local_primitive；"
    "water_shore 只有在目标是钓鱼时才是 fish；intent 里是灌水/灌满/补水/水壶/喷壶时必须用 refill_can，"
    "intent 是浇水/浇地时必须用 water_crops。"
    "若属复杂交互（对话选项/买菜/给宠物取名/节日/战斗）或缺少必需工具，设 execution_owner=escalate_main_llm；"
    "4) environment_summary.target_accessibility 必须固定为 \"unknown\"。"
)

WT_V2_JSON_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "schema_version", "map", "destination_resolution_mode", "semantic_intent",
        "destination", "move_strategy", "arrival_action", "relevant_objects",
        "dynamic_entities_summary", "environment_summary", "needs_escalation",
    ],
    "properties": {
        "schema_version": {"type": "integer", "const": 2},
        "map": {"type": "string"},
        "destination_resolution_mode": {
            "type": "string",
            "enum": [
                "exact_local_entity", "cross_map_known_entity",
                "search_candidates_unknown_location", "escalate_to_main_llm",
            ],
        },
        "semantic_intent": {
            "type": "object",
            "additionalProperties": True,
            "required": ["intent_type"],
            "properties": {"intent_type": {"type": "string"}, "target": {"type": "string"}, "summary": {"type": "string"}},
        },
        "destination": {
            "type": "object",
            "additionalProperties": False,
            "required": ["map_name", "area_type"],
            "properties": {
                "map_name": {"type": "string"},
                "area_type": {"type": "string"},
                "target_tile": {"type": ["array", "null"], "items": {"type": "integer"}, "minItems": 2, "maxItems": 2},
                "target_entity_id": {"type": ["string", "null"]},
                "entry_portal_id": {"type": ["string", "null"]},
                "search_candidates": {
                    "type": "array",
                    "maxItems": 6,
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["map_name", "area_type"],
                        "properties": {
                            "map_name": {"type": "string"},
                            "area_type": {"type": "string"},
                            "target_tile": {"type": ["array", "null"], "items": {"type": "integer"}, "minItems": 2, "maxItems": 2},
                            "reason": {"type": "string"},
                            "confidence": {"type": "number"},
                        },
                    },
                },
            },
        },
        "move_strategy": {
            "type": "string",
            "enum": ["move_to_tile", "move_to_area", "track_entity", "cross_map_then_track", "cross_map_then_act", "none"],
        },
        "arrival_action": {
            "type": "object",
            "additionalProperties": False,
            "required": ["execution_owner"],
            "properties": {
                "execution_owner": {"type": "string", "enum": ["local_primitive", "escalate_main_llm"]},
                "primitive_cmd": {
                    "type": "string",
                    "enum": [
                        "none",
                        "build",
                        "bundle_info",
                        "buy",
                        "buy_animal",
                        "care_animals",
                        "check_crab_pots",
                        "choose_profession",
                        "clear_area",
                        "close_menu",
                        "cook",
                        "crack_geodes",
                        "craft",
                        "cross_warp",
                        "dialogue",
                        "donate_bundles",
                        "donate_museum",
                        "eat",
                        "explore_mine",
                        "festival",
                        "fight",
                        "fish",
                        "refill_can",
                        "fishing_spots",
                        "follow",
                        "gift_info",
                        "give_gift",
                        "harvest_crops",
                        "interact",
                        "leave_festival",
                        "menu_click",
                        "move_to",
                        "open_shop",
                        "place_item",
                        "plant_seeds",
                        "propose",
                        "quest_board",
                        "say",
                        "sell",
                        "set_mode",
                        "set_name",
                        "ship_items",
                        "skip_event",
                        "sleep",
                        "store_items",
                        "take_items",
                        "tidy_backpack",
                        "till_area",
                        "travel_to",
                        "upgrade_house",
                        "upgrade_tool",
                        "use_tool",
                        "wait",
                        "wait_chat",
                        "walk_path",
                        "watch_tv",
                        "water_crops"
                    ],
                },
                "primitive_args": {"type": "object", "additionalProperties": True},
                "repeat_budget": {"type": "integer"},
                "escalation_reason": {"type": "string"},
            },
        },
        "relevant_objects": {
            "type": "array",
            "maxItems": 8,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["id", "type", "position"],
                "properties": {
                    "id": {"type": "string"},
                    "type": {"type": "string"},
                    "position": {"type": "array", "items": {"type": "integer"}, "minItems": 2, "maxItems": 2},
                    "reason": {"type": "string"},
                },
            },
        },
        "dynamic_entities_summary": {
            "type": "array",
            "maxItems": 6,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["id", "name", "position"],
                "properties": {
                    "id": {"type": "string"},
                    "name": {"type": "string"},
                    "position": {"type": "array", "items": {"type": "integer"}, "minItems": 2, "maxItems": 2},
                    "relation": {"type": "string"},
                },
            },
        },
        "environment_summary": {
            "type": "object",
            "additionalProperties": False,
            "required": ["target_accessibility"],
            "properties": {
                "nearby_obstacles": {"type": "integer"},
                "target_accessibility": {"type": "string", "const": "unknown"},
                "notes": {"type": "array", "items": {"type": "string"}, "maxItems": 4},
            },
        },
        "needs_escalation": {
            "type": "object",
            "additionalProperties": False,
            "required": ["required"],
            "properties": {"required": {"type": "boolean"}, "reason": {"type": "string"}},
        },
    },
}


@dataclass
class WTv2ValidationReport:
    valid: bool
    errors: List[str]


def _clock_int(clock: Any) -> int:
    if isinstance(clock, int):
        return clock
    s = str(clock or "")
    if ":" in s:
        try:
            hh, mm = s.split(":", 1)
            return int(hh) * 100 + int(mm)
        except ValueError:
            return 600
    try:
        return int(float(s))
    except (TypeError, ValueError):
        return 600


def valid_maps_for_input(wt_input: Dict[str, Any]) -> set:
    """WT 输入里"可以合法提及"的地图集合；校验器与训练门禁必须用同一份口径。"""
    brief = wt_input.get("world_index_brief") or {}
    cur = str((wt_input.get("player_context") or {}).get("map") or "")
    valid = set(brief.get("reachable_maps") or {}) | {cur}
    for key in ("fishing_maps", "mine_entrances", "shops", "crop_maps", "forage_maps",
                "npc_schedule_candidates", "pet_candidates"):
        for c in brief.get(key) or []:
            if isinstance(c, dict) and c.get("map_name"):
                valid.add(str(c["map_name"]))
    for m in (brief.get("fishing_spots") or {}):
        valid.add(str(m))
    for key in ("home", "festival"):
        sub = brief.get(key) or {}
        if isinstance(sub, dict) and sub.get("map_name"):
            valid.add(str(sub["map_name"]))
    live = (brief.get("entity_live_location") or {})
    if isinstance(live, dict) and live.get("map_name"):
        valid.add(str(live["map_name"]))
    valid.discard("")
    return valid
