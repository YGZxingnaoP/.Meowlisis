"""WT v3 静态契约：系统提示词、JSON Schema、校验报告与纯辅助函数。"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List

from .wt_taxonomy import LOCAL_PRIMITIVES, VALID_TARGET_KINDS

WT_V3_SYSTEM_PROMPT = (
    "你是星露谷 WorldTranslator v3（本地语义接地与微规划模型）。"
    "输入包含主 LLM 下发的一条小计划 macro_step、玩家当前状态、真实世界紧凑索引 "
    "world_index_brief 与当前地图实体。你必须输出严格 JSON（WTOutputV3）：\n"
    "1) 只能选择 world_index_brief 或 local_snapshot 中真实存在的 map_name / 坐标 / ID，严禁编造；\n"
    "2) 若 macro_step 去向不明（location_hint=unknown 的找小猫/找 NPC），优先查实时位置："
    "命中当前图输出 exact_local_entity + track_entity，命中外图输出 cross_map_known_entity + "
    "cross_map_then_track，暂未定位输出 search_candidates_unknown_location 并按真实日程给出有序候选；\n"
    "3) target_hint.kind 决定动作族，必须严格按 kind 选择本地原语："
    "tree→chop_tree，rock→mine_rock，debris→clear_area，exploration→explore，"
    "forage→collect_forage，water_shore→fish，water_source→refill_can，crop→harvest/water_crops/"
    "plant_seeds/till_area，pet/animal→pet_animal，npc→interact，mine→enter_mine/descend_mine，"
    "shipping_bin→ship_items，chest→store_items/tidy_backpack，machine/tv/shop→interact，home→sleep。"
    "去商店买东西/升级背包时，按意图选 world_index_brief.shops 里对应的商店与柜台坐标（如升级背包选 SeedShop 的 BuyBackpack 柜台），"
    "营业中输出 interact 打开菜单；未营业、缺少必需工具（斧头/十字镐/鱼竿/水壶）或节日/复杂剧情时，"
    "输出 execution_owner=escalate_main_llm 并在 escalation_reason 写明真实原因；\n"
    "严禁把 explore 当成砍树/清障；严禁把灌水（refill_can）当成钓鱼（fish）；\n"
    "4) environment_summary.target_accessibility 必须固定为 \"unknown\"。"
)

WT_V2_SYSTEM_PROMPT = WT_V3_SYSTEM_PROMPT

WT_V2_JSON_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "schema_version", "map", "destination_resolution_mode", "semantic_intent",
        "destination", "move_strategy", "arrival_action", "relevant_objects",
        "dynamic_entities_summary", "environment_summary", "needs_escalation",
    ],
    "properties": {
        "schema_version": {"type": "integer", "const": 3},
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
                "map_name": {"type": ["string", "null"]},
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
            "required": ["execution_owner", "primitive_cmd"],
            "properties": {
                "execution_owner": {"type": "string", "enum": ["local_primitive", "escalate_main_llm"]},
                "primitive_cmd": {"type": "string", "enum": sorted(LOCAL_PRIMITIVES)},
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
    """把游戏刻解析成 HHMM 整数；解析失败必须抛错，禁止默认成 06:00。"""
    if isinstance(clock, int) and not isinstance(clock, bool):
        return clock
    s = str(clock or "").strip()
    if ":" in s:
        hh, mm = s.split(":", 1)
        try:
            return int(hh) * 100 + int(mm)
        except ValueError as exc:
            raise ValueError(f"无法解析游戏刻: {clock!r}") from exc
    try:
        return int(float(s))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"无法解析游戏刻: {clock!r}") from exc

def valid_maps_for_input(wt_input: Dict[str, Any]) -> set:
    """WT 输入里"可以合法提及"的地图集合：所有候选来源 + 可达地图 + 当前地图。"""
    brief = wt_input.get("world_index_brief") or {}
    cur = str((wt_input.get("player_context") or {}).get("map") or "")
    valid = set(brief.get("reachable_maps") or {}) | {cur}
    for key, value in brief.items():
        if isinstance(value, list):
            for c in value:
                if isinstance(c, dict) and c.get("map_name"):
                    valid.add(str(c["map_name"]))
        elif isinstance(value, dict):
            if value.get("map_name"):
                valid.add(str(value["map_name"]))
            else:
                for sub_key, sub in value.items():
                    if isinstance(sub, list):
                        valid.add(str(sub_key))
                        for c in sub:
                            if isinstance(c, dict) and c.get("map_name"):
                                valid.add(str(c["map_name"]))
    valid.discard("")
    return valid

def toolkit_names(wt_input: Dict[str, Any]) -> set:
    """从 player_context 读取工具名（小写）；inventory_tools 缺失即视为空，不猜。"""
    ctx = wt_input.get("player_context") or {}
    return {str(t).strip().lower() for t in (ctx.get("inventory_tools") or []) if str(t).strip()}

def target_kind_step(wt_input: Dict[str, Any]) -> str:
    return str(((wt_input.get("macro_step") or {}).get("target_hint") or {}).get("kind") or "")
