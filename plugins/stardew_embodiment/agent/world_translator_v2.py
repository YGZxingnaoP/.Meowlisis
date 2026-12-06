# -*- coding: utf-8 -*-
"""
WorldTranslator v2 服务（6GB 显存友好：Qwen3-1.7B GGUF/LoRA + GBNF / json_schema 约束解码）

职责：
1. 接收主 LLM 的 1 条 MacroPlanStep（含去向不明的 location_hint="unknown"）+ 真实世界紧凑索引；
2. 四态去向解析：exact_local_entity / cross_map_known_entity /
   search_candidates_unknown_location / escalate_to_main_llm；
3. 编排到达后的简单动作原语，压缩环境感知摘要回传主 LLM；
4. 严格物理真值校验，拦截任何编造地点/ID/坐标/越权猜测可达性。

本模块同时是训练数据的标签生成器：`resolve_reference(wt_input)` 是完全确定性的四态接地实现，
训练集用它产出 gold，运行时无模型时也用它兜底，保证训练/推理同一套真值口径。
"""
from __future__ import annotations

import json
import urllib.request
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .schemas_v2 import (
    ArrivalActionSpec,
    DestinationSpec,
    LOCAL_SIMPLE_PRIMITIVES,
    MacroPlanStep,
    RawAuditLogger,
    SearchCandidate,
    WTOutputV2,
)

WT_V2_SYSTEM_PROMPT = (
    "你是星露谷 WorldTranslator v2（本地语义接地与微规划模型）。"
    "输入包含主 LLM 下发的一条小计划 macro_step、玩家当前状态、真实世界紧凑索引 world_index_brief 与当前地图实体。"
    "你必须输出严格 JSON（WTOutputV2）："
    "1) 只能选择 world_index_brief 或 local_snapshot 中真实存在的 map_name / 坐标 / ID，严禁编造；"
    "2) 若 macro_step 去向不明（如 location_hint=unknown 的找小猫/找 NPC），优先查实时位置，"
    "命中当前图输出 exact_local_entity + track_entity，命中外图输出 cross_map_known_entity + cross_map_then_track，"
    "暂未定位输出 search_candidates_unknown_location 并按真实日程/习性给出有序 search_candidates；"
    "3) 到达后若属简单原语（fish/interact/pet_animal/harvest/water_crops/sleep 等）设 execution_owner=local_primitive；"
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
                "primitive_cmd": {"type": "string"},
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


def _tool_set(ctx: Dict[str, Any]) -> set:
    raw = ctx.get("inventory_tools") or []
    tools = {str(t).lower() for t in raw}
    if ctx.get("has_rod"):
        tools.add("fishing_rod")
    return tools


def _has_rod(ctx: Dict[str, Any]) -> bool:
    if ctx.get("has_rod") is not None:
        return bool(ctx.get("has_rod"))
    return any("rod" in t or "鱼竿" in t for t in _tool_set(ctx))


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


class GroundedWorldIndex:
    """真实导出的只读世界索引（locations / maps / fishing_spots / npcs_and_pets / world_graph）。"""

    def __init__(self, world: Any = None, max_reachable: int = 4) -> None:
        self.world = world
        self.max_reachable = max_reachable

    # ---- 兼容旧构造方式（显式传字典） ----
    @classmethod
    def from_dicts(cls, known_maps: Sequence[str], fishing_spots: Dict[str, List[Dict[str, Any]]],
                   npc_live_map: Dict[str, str], npc_schedules: Dict[str, List[Dict[str, Any]]],
                   pet_candidates: Optional[List[Dict[str, Any]]] = None) -> "GroundedWorldIndex":
        obj = cls(world=None)
        obj.known_maps = list(known_maps)
        obj.fishing = dict(fishing_spots)
        obj.npc_live = dict(npc_live_map)
        obj.npc_sched = dict(npc_schedules)
        obj.pet_cands = list(pet_candidates or [])
        return obj

    # ---- 真实数据驱动 ----
    def _w(self) -> Any:
        if self.world is None:
            from .world_data import get_world_data
            self.world = get_world_data()
        return self.world

    def known_maps(self) -> List[str]:
        if self.world is not None:
            return self._w().known_maps()
        return list(getattr(self, "known_maps", []))

    def reachable(self, current_map: str) -> Dict[str, int]:
        if self.world is not None:
            return self._w().reachable_maps(current_map, self.max_reachable)
        return {m: 1 for m in self.known_maps()}

    def fishing_spots(self) -> Dict[str, List[Dict[str, Any]]]:
        if self.world is not None:
            return self._w().fishing
        return dict(getattr(self, "fishing", {}))

    def npc_live_map(self, name: str) -> Optional[str]:
        if self.world is not None:
            return self._w().npc_live_map(name)
        return getattr(self, "npc_live", {}).get(name)

    def npc_candidates(self, name: str, clock: Any) -> List[Dict[str, Any]]:
        if self.world is not None:
            return self._w().npc_candidates(name, clock)
        return list(getattr(self, "npc_sched", {}).get(name) or [])

    def pet_candidates(self, weather: str) -> List[Dict[str, Any]]:
        if self.world is not None:
            return self._w().pet_candidates(weather)
        return list(getattr(self, "pet_cands", []))

    def pet_live(self) -> Optional[Dict[str, Any]]:
        if self.world is not None:
            return self._w().pet()
        return None

    def area_type(self, map_name: str) -> str:
        if self.world is not None:
            return self._w().area_type(map_name)
        return "generic_location"

    def map_size(self, map_name: str) -> Optional[Tuple[int, int]]:
        if self.world is None:
            return None
        try:
            w, h = self._w().map_size(map_name)
            return (w, h) if w > 0 and h > 0 else None
        except Exception:  # noqa: BLE001
            return None

    # ---------------- 紧凑索引 ----------------
    def build_brief_for_step(
        self, step: MacroPlanStep, current_map: str, weather: str,
        clock: Any = 600, target_name: Optional[str] = None,
    ) -> Dict[str, Any]:
        """按小计划语义动态检索紧凑真实候选，控制在 ~700 tokens 内适配 1.7B 推理。"""
        hint = step.target_hint
        kind = str(hint.kind or "")
        name = (hint.name or target_name or "").strip()
        reach = self.reachable(current_map) if current_map else {}
        hops = lambda m: int(reach.get(m, 99))  # noqa: E731

        brief: Dict[str, Any] = {
            "current_map": current_map,
            "weather": weather,
            "clock": _clock_int(clock),
            "reachable_maps": {m: h for m, h in sorted(reach.items(), key=lambda kv: kv[1])[:24]},
        }

        def add_candidates(key: str, items: Sequence[Dict[str, Any]], limit: int = 5) -> None:
            out = []
            for c in items:
                if not c.get("map_name") or str(c.get("map_name")) not in set(reach) | {current_map}:
                    continue
                item = {
                    "map_name": str(c.get("map_name")),
                    "area_type": str(c.get("area_type") or self.area_type(str(c.get("map_name")))),
                    "target_tile": c.get("target_tile"),
                    "reason": str(c.get("reason") or ""),
                    "confidence": float(c.get("confidence") or 0.5),
                    "hops": hops(str(c.get("map_name"))),
                }
                for extra_key in ("open", "close"):
                    if c.get(extra_key) is not None:
                        item[extra_key] = c[extra_key]
                out.append(item)
            brief[key] = out[:limit]

        if kind == "water_shore":
            spots = self.fishing_spots()
            ordered = sorted((m for m in spots if spots.get(m)), key=hops)[:5]
            brief["fishing_spots"] = {
                m: [
                    {"stand": list(s.get("stand") or []), "dir": int(s.get("dir") or 2), "clear": int(s.get("clear") or 1)}
                    for s in (spots.get(m) or [])[:3]
                ]
                for m in ordered
            }
            brief["fishing_maps"] = ordered

        elif kind in ("npc", "pet", "animal"):
            live = None
            if kind == "npc" and name:
                m = self.npc_live_map(name)
                if m:
                    live = {"name": name, "map_name": m}
            elif kind in ("pet", "animal"):
                pet = self.pet_live()
                if pet:
                    live = {
                        "name": pet.get("name"),
                        "display": pet.get("display"),
                        "map_name": pet.get("map"),
                        "position": pet.get("position"),
                    }
            brief["entity_live_location"] = live
            if kind == "npc" and name:
                add_candidates("npc_schedule_candidates", self.npc_candidates(name, clock))
            else:
                add_candidates("pet_candidates", self.pet_candidates(weather))

        elif kind == "mine":
            w = self._w() if self.world is not None else None
            entrance = []
            if w is not None:
                for m in w.mine_maps_present():
                    entrance.append({"map_name": m, "area_type": w.area_type(m), "reason": "真实矿洞入口地点", "confidence": 0.9})
                mountain = w.portal_tiles("Mountain") if w.has_map("Mountain") else {}
                for (x, y), meta in mountain.items():
                    if str(meta.get("to")) in ("Mine", "SkullCave"):
                        entrance.append({
                            "map_name": str(meta.get("to")), "area_type": "mine_entrance",
                            "target_tile": [int(meta.get("to_x")), int(meta.get("to_y"))],
                            "reason": f"Mountain ({x},{y}) 的真实矿洞入口", "confidence": 0.95,
                        })
            add_candidates("mine_entrances", entrance, limit=4)

        elif kind == "shop":
            w = self._w() if self.world is not None else None
            shops = []
            if w is not None:
                for m in w.shop_maps_present():
                    hours = w.shop_hours(m) or (0, 2400)
                    shops.append({"map_name": m, "area_type": w.area_type(m),
                                  "reason": f"{m} 真实商店地点（{hours[0]:04d}-{hours[1]:04d} 开门）",
                                  "confidence": 0.8, "open": hours[0], "close": hours[1]})
            add_candidates("shops", shops, limit=5)

        elif kind in ("crop", "forage"):
            w = self._w() if self.world is not None else None
            areas: List[Dict[str, Any]] = []
            if w is not None:
                index = w.crop_index() if kind == "crop" else w.forage_index()
                for m, items in index.items():
                    if kind == "crop":
                        tiles = [[c["x"], c["y"]] for c in items if c["ready"]]
                    else:
                        tiles = [[c["x"], c["y"]] for c in items]
                    if tiles:
                        areas.append({
                            "map_name": m, "area_type": w.area_type(m),
                            "target_tile": tiles[0],
                            "reason": f"{m} 真实{'成熟作物' if kind == 'crop' else '地面采集物'} {len(tiles)} 处",
                            "confidence": 0.8,
                        })
            areas.sort(key=lambda a: hops(str(a["map_name"])))
            add_candidates("crop_maps" if kind == "crop" else "forage_maps", areas, limit=4)

        elif kind == "home":
            home = "FarmHouse"
            brief["home"] = {"map_name": home, "area_type": "farmhouse_interior", "hops": hops(home)}

        elif kind == "festival":
            w = self._w() if self.world is not None else None
            special = getattr(w, "special", {}) if w is not None else {}
            truth = getattr(w, "festival_truth", {}) if w is not None else {}
            brief["festival"] = {
                "is_festival": bool(truth.get("is_festival")) or bool(special.get("is_festival") and truth.get("map_name")),
                "festival_id": str(truth.get("festival_id") or special.get("festival_id") or ""),
                # 节日地图只能来自"节日当时"的真实快照，绝不用普通快照里的 current_map 冒充
                "map_name": str(truth.get("map_name") or ""),
                "festival_day": truth.get("day"),
            }

        return brief


class WorldTranslatorV2Service:
    """
    部署：llama-server -m Qwen3-1.7B-WTv2-Q4_K_M.gguf --port 8089 -ngl 99 --ctx-size 4096
    OpenAI 兼容接口 + response_format(json_schema) / GBNF 约束解码。
    """

    def __init__(
        self,
        world_index: GroundedWorldIndex,
        endpoint_url: Optional[str] = None,
        model_name: str = "Qwen/Qwen3-1.7B",
        audit_logger: Optional[RawAuditLogger] = None,
        constrained_decoding: bool = True,
    ) -> None:
        self.world_index = world_index
        self.endpoint_url = endpoint_url
        self.model_name = model_name
        self.audit = audit_logger or RawAuditLogger()
        self.constrained_decoding = constrained_decoding
        self.last_mode = ""

    # ---------------- 输入 ----------------
    def build_input(
        self,
        step: MacroPlanStep,
        current_map: str,
        player_pos: Tuple[int, int],
        weather: str,
        clock: Any,
        inventory_tools: List[str],
        local_objects: List[Dict[str, Any]],
        local_entities: List[Dict[str, Any]],
        extra_context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        extra = dict(extra_context or {})
        ctx: Dict[str, Any] = {
            "map": current_map,
            "position": [int(player_pos[0]), int(player_pos[1])],
            "weather": weather,
            "clock": clock if isinstance(clock, str) else f"{int(_clock_int(clock)) // 100:02d}:{int(_clock_int(clock)) % 100:02d}",
            "inventory_tools": list(inventory_tools)[:12],
        }
        for key in ("has_rod", "money", "energy", "max_energy", "health", "max_health", "menu",
                    "is_festival", "in_mine", "mine_level", "free_slots"):
            if key in extra:
                ctx[key] = extra[key]
        return {
            "macro_step": step.to_dict(),
            "player_context": ctx,
            "world_index_brief": self._brief_with_state(step, current_map, weather, _clock_int(clock), extra),
            "local_snapshot": {
                "objects": list(local_objects)[:16],
                "dynamic_entities": list(local_entities)[:12],
            },
        }

    def _brief_with_state(self, step: MacroPlanStep, current_map: str, weather: str, clock: int,
                          extra: Dict[str, Any]) -> Dict[str, Any]:
        brief = self.world_index.build_brief_for_step(step, current_map, weather, clock)
        # 玩家上下文里的实时状态优先于落盘快照（节日是否开启、当前地图等）
        if "is_festival" in extra and isinstance(brief.get("festival"), dict):
            brief["festival"] = dict(brief["festival"])
            brief["festival"]["is_festival"] = bool(extra["is_festival"])
        return brief

    # ---------------- 校验 ----------------
    def validate_output(self, wt_input: Dict[str, Any], output: WTOutputV2) -> WTv2ValidationReport:
        errors: List[str] = []
        brief = wt_input.get("world_index_brief") or {}
        snap = wt_input.get("local_snapshot") or {}
        reachable = valid_maps_for_input(wt_input)
        local_obj_ids = {str(o.get("id")) for o in (snap.get("objects") or [])}
        local_ent_ids = {str(e.get("id")) for e in (snap.get("dynamic_entities") or [])}
        # 实时索引里的宠物/NPC 也算"真实存在"，即使调用方没塞进 local_snapshot
        live_hint = brief.get("entity_live_location") or {}
        if live_hint.get("name"):
            local_ent_ids.add(f"pet:{live_hint.get('name')}")
            local_ent_ids.add(f"npc:{live_hint.get('name')}")

        if output.schema_version != 2:
            errors.append(f"schema_version 必须为 2，实际 {output.schema_version}")
        if output.environment_summary.get("target_accessibility") != "unknown":
            errors.append("越权猜测可达性：target_accessibility 必须固定为 'unknown'")

        if output.destination.map_name and output.destination.map_name not in reachable:
            errors.append(f"编造不存在/不可达的地图名: {output.destination.map_name}")
        for idx, cand in enumerate(output.destination.search_candidates):
            if cand.map_name not in reachable:
                errors.append(f"search_candidates[{idx}] 编造地图: {cand.map_name}")
        if output.destination_resolution_mode == "search_candidates_unknown_location" and not output.destination.search_candidates:
            errors.append("search_candidates_unknown_location 必须提供至少 1 个真实候选地点")
        if output.destination_resolution_mode == "exact_local_entity":
            eid = output.destination.target_entity_id
            # 只有"追踪实体"才强制要有真实实体 ID；本地作物/岸边/床这些是 tile 目标
            if output.move_strategy == "track_entity" or eid:
                if not eid or eid not in local_ent_ids:
                    errors.append(f"exact_local_entity 目标 ID 不存在于当前地图: {eid!r}")
        for obj in output.relevant_objects:
            if str(obj.get("id")) not in local_obj_ids:
                errors.append(f"relevant_objects 幻觉 ID: {obj.get('id')}")
        for ent in output.dynamic_entities_summary:
            if str(ent.get("id")) not in local_ent_ids:
                errors.append(f"dynamic_entities_summary 幻觉 ID: {ent.get('id')}")
        if output.arrival_action.execution_owner == "local_primitive":
            if output.arrival_action.primitive_cmd not in LOCAL_SIMPLE_PRIMITIVES:
                errors.append(f"非法本地原语越权: {output.arrival_action.primitive_cmd}")

        # 坐标必须落在真实地图尺寸内（防止模型/规则输出 9999 这类野坐标）
        def _bad_tile(map_name: str, tile: Any) -> bool:
            if not tile or not isinstance(tile, (list, tuple)) or len(tile) != 2:
                return False
            size = self.world_index.map_size(str(map_name))
            if not size:
                return False
            x, y = int(tile[0]), int(tile[1])
            return not (0 <= x < size[0] and 0 <= y < size[1])

        if _bad_tile(output.destination.map_name, output.destination.target_tile):
            errors.append(f"target_tile 超出真实地图范围: {output.destination.map_name} {output.destination.target_tile}")
        for idx, cand in enumerate(output.destination.search_candidates):
            if _bad_tile(cand.map_name, cand.target_tile):
                errors.append(f"search_candidates[{idx}] target_tile 越界: {cand.map_name} {cand.target_tile}")
        return WTv2ValidationReport(valid=not errors, errors=errors)

    # ---------------- 推理入口 ----------------
    def ground_step(
        self,
        step: MacroPlanStep,
        current_map: str,
        player_pos: Tuple[int, int],
        weather: str,
        clock: Any,
        inventory_tools: List[str],
        local_objects: List[Dict[str, Any]],
        local_entities: List[Dict[str, Any]],
        extra_context: Optional[Dict[str, Any]] = None,
    ) -> Tuple[WTOutputV2, WTv2ValidationReport]:
        wt_input = self.build_input(
            step, current_map, player_pos, weather, clock,
            inventory_tools, local_objects, local_entities, extra_context,
        )
        if self.endpoint_url:
            try:
                raw = self._call_constrained_local_model(wt_input)
            except Exception as exc:  # noqa: BLE001
                self.audit.record("wt_v2", f"<request failed: {exc}>", False, [str(exc)], step.step_id)
                self.last_mode = "fallback_model_unreachable"
                return resolve_reference(wt_input), WTv2ValidationReport(False, [f"本地 WT 不可用，已回退确定性接地：{exc}"])
            out = self._parse_wt_json(raw)
            if out is None:
                self.audit.record("wt_v2", raw, False, ["WT v2 JSON 解析失败"], step.step_id)
                fallback = resolve_reference(wt_input)
                self.last_mode = "fallback_parse_error"
                return fallback, WTv2ValidationReport(False, ["WT v2 输出解析失败，已记录审计并回退确定性真值"])
            report = self.validate_output(wt_input, out)
            self.audit.record("wt_v2", raw, report.valid, report.errors, step.step_id)
            if not report.valid:
                self.last_mode = "fallback_validation_error"
                return resolve_reference(wt_input), report
            self.last_mode = "model"
            return out, report

        self.last_mode = "deterministic"
        ref = resolve_reference(wt_input)
        return ref, self.validate_output(wt_input, ref)

    def _call_constrained_local_model(self, wt_input: Dict[str, Any]) -> str:
        payload: Dict[str, Any] = {
            "model": self.model_name,
            "temperature": 0.0,
            "max_tokens": 512,
            "messages": [
                {"role": "system", "content": WT_V2_SYSTEM_PROMPT},
                {"role": "user", "content": json.dumps(wt_input, ensure_ascii=False, separators=(",", ":"))},
            ],
        }
        if self.constrained_decoding:
            # llama.cpp server 支持 json_schema（内部转 GBNF）；vLLM 支持 guided_json；
            # 老版本只认 json_object。三选一，全部不改输出契约。
            payload["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "WTOutputV2", "strict": True, "schema": WT_V2_JSON_SCHEMA},
            }
            payload["guided_json"] = WT_V2_JSON_SCHEMA
        else:
            payload["response_format"] = {"type": "json_object"}
        req = urllib.request.Request(
            self.endpoint_url or "",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        return str(body["choices"][0]["message"]["content"])

    def _parse_wt_json(self, raw_json: str) -> Optional[WTOutputV2]:
        try:
            d = json.loads(raw_json)
            dest_d = d["destination"]
            cands = [
                SearchCandidate(
                    map_name=str(c["map_name"]),
                    area_type=str(c.get("area_type") or "search_zone"),
                    target_tile=tuple(c["target_tile"]) if c.get("target_tile") else None,
                    reason=str(c.get("reason") or ""),
                    confidence=float(c.get("confidence") or 0.5),
                )
                for c in dest_d.get("search_candidates") or []
            ]
            arr_d = d["arrival_action"]
            return WTOutputV2(
                schema_version=int(d.get("schema_version") or 0),
                map=str(d["map"]),
                destination_resolution_mode=d["destination_resolution_mode"],
                semantic_intent=dict(d.get("semantic_intent") or {}),
                destination=DestinationSpec(
                    map_name=str(dest_d["map_name"]),
                    area_type=str(dest_d.get("area_type") or ""),
                    target_tile=tuple(dest_d["target_tile"]) if dest_d.get("target_tile") else None,
                    target_entity_id=dest_d.get("target_entity_id"),
                    entry_portal_id=dest_d.get("entry_portal_id"),
                    search_candidates=cands,
                ),
                move_strategy=d["move_strategy"],
                arrival_action=ArrivalActionSpec(
                    execution_owner=arr_d["execution_owner"],
                    primitive_cmd=str(arr_d.get("primitive_cmd") or "none"),
                    primitive_args=dict(arr_d.get("primitive_args") or {}),
                    repeat_budget=int(arr_d.get("repeat_budget") or 1),
                    escalation_reason=str(arr_d.get("escalation_reason") or ""),
                ),
                relevant_objects=list(d.get("relevant_objects") or []),
                dynamic_entities_summary=list(d.get("dynamic_entities_summary") or []),
                environment_summary=dict(d.get("environment_summary") or {}),
                needs_escalation=dict(d.get("needs_escalation") or {"required": False, "reason": ""}),
            )
        except Exception:  # noqa: BLE001
            return None


# =====================================================================================
# 确定性四态接地（训练 gold 与运行时兜底共用同一套真值口径）
# =====================================================================================
def _out(
    cur_map: str,
    mode: str,
    intent_type: str,
    target: str,
    summary: str,
    dest: DestinationSpec,
    strategy: str,
    owner: str = "local_primitive",
    primitive: str = "none",
    args: Optional[Dict[str, Any]] = None,
    repeat: int = 1,
    escalation_reason: str = "",
    needs_escalation: bool = False,
    notes: Optional[List[str]] = None,
    relevant: Optional[List[Dict[str, Any]]] = None,
    dynamic: Optional[List[Dict[str, Any]]] = None,
    obstacles: int = 0,
) -> WTOutputV2:
    return WTOutputV2(
        schema_version=2,
        map=cur_map,
        destination_resolution_mode=mode,  # type: ignore[arg-type]
        semantic_intent={"intent_type": intent_type, "target": target, "summary": summary},
        destination=dest,
        move_strategy=strategy,  # type: ignore[arg-type]
        arrival_action=ArrivalActionSpec(
            execution_owner=owner,  # type: ignore[arg-type]
            primitive_cmd=primitive,
            primitive_args=dict(args or {}),
            repeat_budget=repeat,
            escalation_reason=escalation_reason,
        ),
        relevant_objects=list(relevant or []),
        dynamic_entities_summary=list(dynamic or []),
        environment_summary={
            "nearby_obstacles": int(obstacles),
            "target_accessibility": "unknown",
            "notes": list(notes or [])[:4],
        },
        needs_escalation={"required": bool(needs_escalation), "reason": escalation_reason if needs_escalation else ""},
    )


def resolve_reference(wt_input: Dict[str, Any]) -> WTOutputV2:
    """完全确定性的四态接地：只读 wt_input 里的真实索引，不访问网络/文件。"""
    step = wt_input.get("macro_step") or {}
    ctx = wt_input.get("player_context") or {}
    brief = wt_input.get("world_index_brief") or {}
    snap = wt_input.get("local_snapshot") or {}
    cur = str(ctx.get("map") or brief.get("current_map") or "")
    clock = _clock_int(ctx.get("clock"))
    weather = str(ctx.get("weather") or "")
    intent = str(step.get("intent_text") or "")
    hint = step.get("target_hint") or {}
    kind = str(hint.get("kind") or "")
    name = str(hint.get("name") or "")
    local_objs = list(snap.get("objects") or [])
    local_ents = list(snap.get("dynamic_entities") or [])
    obstacles = len(local_objs)
    money = ctx.get("money")
    location_hint = str(hint.get("location_hint") or "unknown")
    reachable_now = set(brief.get("reachable_maps") or {}) | {cur}

    # ---- 0. 硬前提：编造地点 / 宵禁 / 背包满 / 危险 / 复杂界面 ----
    if location_hint not in ("", "unknown") and location_hint not in reachable_now:
        return _out(cur, "escalate_to_main_llm", str(step.get("goal_type") or "unknown"), name or location_hint, intent,
                    DestinationSpec(map_name=cur, area_type="fabricated_location_hint"), "none",
                    "escalate_main_llm", "none",
                    escalation_reason=f"location_hint 指向不存在/不可达的地点 {location_hint!r}，主 LLM 需要澄清",
                    needs_escalation=True, notes=["fabricated_location_hint"], obstacles=obstacles)
    if clock >= 2400 or clock < 500:
        return _out(cur, "escalate_to_main_llm", str(step.get("goal_type") or "unknown"), name or kind, intent,
                    DestinationSpec(map_name=cur, area_type="too_late"), "none",
                    "escalate_main_llm", "none",
                    escalation_reason=f"已经 {clock:04d}，再做事会晕倒（2 点前必须睡觉），主 LLM 应先安排回家",
                    needs_escalation=True, notes=["past_midnight"], obstacles=obstacles)
    if ctx.get("free_slots") is not None and int(ctx.get("free_slots")) <= 0:
        return _out(cur, "escalate_to_main_llm", str(step.get("goal_type") or "unknown"), name or kind, intent,
                    DestinationSpec(map_name=cur, area_type="inventory_full"), "none",
                    "escalate_main_llm", "none",
                    escalation_reason="背包已经满了，再采集/钓鱼/收获都会掉地上，需要主 LLM 先决定整理还是出货",
                    needs_escalation=True, notes=["inventory_full"], obstacles=obstacles)
    if ctx.get("health") is not None and ctx.get("max_health"):
        if int(ctx.get("health")) <= max(1, int(ctx.get("max_health"))) * 0.25:
            return _out(cur, "escalate_to_main_llm", str(step.get("goal_type") or "unknown"), name or kind, intent,
                        DestinationSpec(map_name=cur, area_type="health_critical"), "none",
                        "escalate_main_llm", "none",
                        escalation_reason=f"血量只剩 {ctx.get('health')}，继续干活可能被打死，必须交主 LLM 决定补血/撤退",
                        needs_escalation=True, notes=["health_critical"], obstacles=obstacles)
    menu_type = str(ctx.get("menu") or "")
    if menu_type:
        return _out(cur, "escalate_to_main_llm", "complex_ui", menu_type, intent,
                    DestinationSpec(map_name=cur, area_type="complex_ui"), "none",
                    "escalate_main_llm", "none",
                    escalation_reason=f"当前处于复杂界面 {menu_type}，必须由主 LLM 用交互工具决策",
                    needs_escalation=True, notes=[f"menu:{menu_type}"], obstacles=obstacles)
    # 取名/命名必然走 NamingMenu，本地层绝不擅自填名字
    if any(k in intent for k in ("取名", "起名", "命名", "名字")):
        return _out(cur, "escalate_to_main_llm", "naming", name or kind, intent,
                    DestinationSpec(map_name=cur, area_type="naming_menu"), "none",
                    "escalate_main_llm", "none",
                    escalation_reason="给宠物/孩子取名必须由主 LLM 结合人格决定，本地层只负责把角色带到宠物身边",
                    needs_escalation=True, notes=["naming_requires_main_llm"], obstacles=obstacles)

    def reached_owner_is_complex(cmd: str) -> str:
        return "local_primitive"

    # ---- 1. 钓鱼 / 岸边 ----
    if kind == "water_shore":
        if not _has_rod(ctx):
            return _out(cur, "escalate_to_main_llm", "fishing", "fishable_shore", intent,
                        DestinationSpec(map_name=cur, area_type="missing_prerequisite"),
                        "none", "escalate_main_llm", "none",
                        escalation_reason="背包没有鱼竿，无法抛竿：需要主 LLM 先决定拿鱼竿、买鱼竿还是换计划",
                        needs_escalation=True, notes=["missing_fishing_rod"], obstacles=obstacles)
        spots = brief.get("fishing_spots") or {}
        if not spots:
            return _out(cur, "escalate_to_main_llm", "fishing", "fishable_shore", intent,
                        DestinationSpec(map_name=cur, area_type="no_water_access"),
                        "none", "escalate_main_llm", "none",
                        escalation_reason="当前可达范围没有真实可抛竿岸边", needs_escalation=True, obstacles=obstacles)
        order = [m for m in (brief.get("fishing_maps") or list(spots)) if spots.get(m)]
        if not order:
            order = list(spots)
        chosen = next((m for m in order if m == cur and spots.get(m)), order[0])
        s = (spots.get(chosen) or [{}])[0]
        tile = s.get("stand") or None
        cands = [
            SearchCandidate(map_name=m, area_type="fishable_shore",
                            target_tile=tuple((spots.get(m) or [{}])[0].get("stand") or ()) or None,
                            reason=f"{m} 真实可抛竿岸边（开阔度 {(spots.get(m) or [{}])[0].get('clear', 1)}）",
                            confidence=round(max(0.4, 0.85 - i * 0.15), 2))
            for i, m in enumerate(order)
            if m != chosen and spots.get(m)
        ]
        local = chosen == cur
        return _out(
            cur,
            "exact_local_entity" if local else "cross_map_known_entity",
            "fishing", f"{chosen}_shore", intent,
            DestinationSpec(map_name=chosen, area_type="fishable_shore", target_tile=tuple(tile) if tile else None,
                            search_candidates=cands),
            "move_to_tile" if local else "cross_map_then_act",
            "local_primitive", "fish",
            {"casts": int(step.get("repeat") or 5), "dir": int(s.get("dir") or 2)},
            repeat=int(step.get("repeat") or 5),
            notes=[f"钓点来自真实导出：{chosen} 开阔度 {s.get('clear', 1)}" if s else ""], obstacles=obstacles,
        )

    # ---- 2. 实体（NPC / 宠物 / 动物）----
    if kind in ("npc", "pet", "animal"):
        # 2a. 当前图直接命中
        live_hint = brief.get("entity_live_location") or {}
        if live_hint.get("map_name") and str(live_hint.get("map_name")) == cur:
            if kind in ("pet", "animal"):
                eid = f"pet:{live_hint.get('name')}"
                pos = tuple(live_hint.get("position") or ()) or None
                return _out(
                    cur, "exact_local_entity", "entity_interaction", str(live_hint.get("display") or live_hint.get("name")), intent,
                    DestinationSpec(map_name=cur, area_type="entity_live_local", target_tile=pos, target_entity_id=eid),
                    "track_entity", "local_primitive", "pet_animal",
                    {"target_id": eid, "target_name": live_hint.get("name")},
                    dynamic=[{"id": eid, "name": live_hint.get("display") or live_hint.get("name"),
                              "position": live_hint.get("position"),
                              "relation": "宠物实时就在当前地图，直接 track_entity 追上再摸"}],
                    obstacles=obstacles,
                )
            if kind == "npc" and name:
                eid = f"npc:{name}"
                return _out(
                    cur, "exact_local_entity", "entity_interaction", name, intent,
                    DestinationSpec(map_name=cur, area_type="entity_live_local", target_entity_id=eid,
                                    target_tile=tuple(live_hint.get("position") or ()) or None),
                    "track_entity", "escalate_main_llm", "none", {"target_name": name},
                    escalation_reason="NPC 就在当前地图：追上后进入对话界面，由主 LLM 决定聊什么/送礼",
                    needs_escalation=True,
                    dynamic=[{"id": eid, "name": name, "position": live_hint.get("position"),
                              "relation": "目标 NPC 实时就在当前地图"}],
                    obstacles=obstacles,
                )

        for ent in local_ents:
            ent_name = str(ent.get("name") or "")
            ent_id = str(ent.get("id") or "")
            hit = bool(name and (name in ent_name or name.lower() in ent_id.lower()))
            if not hit and kind in ("pet", "animal") and str(ent.get("kind")) in ("pet", "animal"):
                hit = True
            if not hit:
                continue
            complex_ui = kind == "npc"
            return _out(
                cur, "exact_local_entity", "entity_interaction", ent_name, intent,
                DestinationSpec(map_name=cur, area_type="entity_live_local",
                                target_tile=tuple(ent.get("position") or ()) or None,
                                target_entity_id=ent_id),
                "track_entity",
                "escalate_main_llm" if complex_ui else "local_primitive",
                "none" if complex_ui else ("pet_animal" if kind in ("pet", "animal") else "interact"),
                {"target_id": ent_id, "target_name": ent_name},
                escalation_reason="到达 NPC 身边会触发对话界面，由主 LLM 决定聊什么/是否送礼" if complex_ui else "",
                needs_escalation=complex_ui,
                dynamic=[{"id": ent_id, "name": ent_name, "position": ent.get("position"),
                          "relation": f"目标 {ent_name} 就在当前地图，启用 track_entity 追踪"}],
                obstacles=obstacles,
            )

        # 2b. 跨图实时命中
        live = brief.get("entity_live_location") or {}
        live_map = str(live.get("map_name") or "")
        reachable = set(brief.get("reachable_maps") or {}) | {cur}
        if live_map and live_map in reachable:
            cands_key = "pet_candidates" if kind in ("pet", "animal") else "npc_schedule_candidates"
            cands = [
                SearchCandidate(map_name=str(c["map_name"]), area_type=str(c.get("area_type") or "search_zone"),
                                target_tile=tuple(c["target_tile"]) if c.get("target_tile") else None,
                                reason=str(c.get("reason") or "真实候选地点"), confidence=float(c.get("confidence") or 0.6))
                for c in (brief.get(cands_key) or [])
                if c.get("map_name") and c.get("map_name") != live_map
            ]
            complex_ui = kind == "npc"
            return _out(
                cur, "cross_map_known_entity", "cross_map_find_entity", name or str(live.get("display") or kind), intent,
                DestinationSpec(map_name=live_map, area_type="entity_live_cross_map",
                                target_tile=tuple(live.get("position") or ()) or None,
                                search_candidates=cands),
                "cross_map_then_track",
                "escalate_main_llm" if complex_ui else "local_primitive",
                "none" if complex_ui else "pet_animal",
                {"target_name": name or live.get("display")},
                escalation_reason="跨图到达并找到 NPC 后进入对话，由主 LLM 接管" if complex_ui else "",
                needs_escalation=complex_ui, obstacles=obstacles,
            )

        # 2c. 去向不明：真实日程/习性候选巡检
        key = "pet_candidates" if kind in ("pet", "animal") else "npc_schedule_candidates"
        raw_cands = [c for c in (brief.get(key) or []) if c.get("map_name") in reachable]
        if not raw_cands:
            return _out(cur, "escalate_to_main_llm", "search_unknown_entity", name or kind, intent,
                        DestinationSpec(map_name=cur, area_type="no_known_candidate"),
                        "none", "escalate_main_llm", "none",
                        escalation_reason=f"真实索引里没有 {name or kind} 的任何候选地点（日程为空且不在任何可达地图）",
                        needs_escalation=True, obstacles=obstacles)
        cands = [
            SearchCandidate(map_name=str(c["map_name"]), area_type=str(c.get("area_type") or "search_zone"),
                            target_tile=tuple(c["target_tile"]) if c.get("target_tile") else None,
                            reason=str(c.get("reason") or ""), confidence=float(c.get("confidence") or 0.5))
            for c in raw_cands[:5]
        ]
        first = cands[0]
        complex_ui = kind == "npc"
        return _out(
            cur, "search_candidates_unknown_location", "search_unknown_entity", name or kind, intent,
            DestinationSpec(map_name=first.map_name, area_type=first.area_type,
                            target_tile=first.target_tile, search_candidates=cands),
            "cross_map_then_track",
            "escalate_main_llm" if complex_ui else "local_primitive",
            "none" if complex_ui else "pet_animal",
            {"target_name": name},
            escalation_reason="巡检命中 NPC 后交由主 LLM 聊天" if complex_ui else "",
            needs_escalation=complex_ui,
            notes=[f"候选 {len(cands)} 个，第一站 {first.map_name}"], obstacles=obstacles,
        )

    # ---- 3. 矿洞 ----
    if kind == "mine":
        in_mine = bool(ctx.get("in_mine")) or cur in ("Mine", "SkullCave", "Caldera") or str(cur).startswith("MineShaft")
        if in_mine:
            return _out(cur, "exact_local_entity", "mine_descent", "mine_ladder", intent,
                        DestinationSpec(map_name=cur, area_type="mine_interior"),
                        "move_to_area", "local_primitive", "descend_mine", {}, repeat=1,
                        notes=["已在矿洞内，找真实下楼梯/竖井连接点"], obstacles=obstacles)
        ent = brief.get("mine_entrances") or []
        if not ent:
            return _out(cur, "escalate_to_main_llm", "mine_descent", "mine_entrance", intent,
                        DestinationSpec(map_name=cur, area_type="no_mine_entrance"),
                        "none", "escalate_main_llm", "none",
                        escalation_reason="当前可达范围没有真实矿洞入口（矿洞可能未解锁）", needs_escalation=True, obstacles=obstacles)
        target = ent[0]
        return _out(cur, "cross_map_known_entity", "mine_descent", str(target.get("map_name")), intent,
                    DestinationSpec(map_name=str(target["map_name"]), area_type="mine_entrance",
                                    target_tile=tuple(target["target_tile"]) if target.get("target_tile") else None,
                                    search_candidates=[
                                        SearchCandidate(map_name=str(c["map_name"]), area_type=str(c.get("area_type") or "mine_entrance"),
                                                        target_tile=tuple(c["target_tile"]) if c.get("target_tile") else None,
                                                        reason=str(c.get("reason") or ""), confidence=float(c.get("confidence") or 0.6))
                                        for c in ent[1:4]
                                    ]),
                    "cross_map_then_act", "local_primitive", "enter_mine", {}, obstacles=obstacles)

    # ---- 4. 商店（到达后是复杂界面 -> 主 LLM）----
    if kind == "shop":
        shops = brief.get("shops") or []
        if not shops:
            return _out(cur, "escalate_to_main_llm", "shopping", "shop", intent,
                        DestinationSpec(map_name=cur, area_type="no_shop"), "none", "escalate_main_llm", "none",
                        escalation_reason="没有真实商店地点可用", needs_escalation=True, obstacles=obstacles)
        target = shops[0]
        open_at = int(target.get("open") or 0)
        close_at = int(target.get("close") or 2400)
        closed = clock < open_at or clock >= close_at
        if closed:
            return _out(cur, "escalate_to_main_llm", "shopping", str(target["map_name"]), intent,
                        DestinationSpec(map_name=str(target["map_name"]), area_type="shop_closed"),
                        "none", "escalate_main_llm", "none",
                        escalation_reason=(
                            f"现在 {clock:04d}，{target['map_name']} 真实营业时间 {open_at:04d}-{close_at:04d} 已关门，"
                            "需要主 LLM 决定改计划或等明天"
                        ),
                        needs_escalation=True, notes=["shop_closed"], obstacles=obstacles)
        if money is not None and int(money) <= 0:
            return _out(cur, "escalate_to_main_llm", "shopping", str(target["map_name"]), intent,
                        DestinationSpec(map_name=str(target["map_name"]), area_type="shop_no_money"),
                        "none", "escalate_main_llm", "none",
                        escalation_reason="身上没钱，买东西必须先有钱（主 LLM 决定先卖货还是别的）",
                        needs_escalation=True, notes=["no_money"], obstacles=obstacles)
        return _out(cur, "cross_map_known_entity", "shopping", str(target["map_name"]), intent,
                    DestinationSpec(map_name=str(target["map_name"]), area_type=str(target.get("area_type") or "shop")),
                    "cross_map_then_act", "escalate_main_llm", "none",
                    escalation_reason="到达商店后是 ShopMenu 复杂界面，买卖决策由主 LLM 用交互工具完成",
                    needs_escalation=True, obstacles=obstacles)

    # ---- 5. 作物 / 采集 ----
    if kind == "crop":
        maps = brief.get("crop_maps") or []
        ready = [m for m in maps if m.get("target_tile")]
        wants_water = any(k in intent for k in ("浇水", "灌", "浇一遍", "水池"))
        wants_clean = any(k in intent for k in ("清理", "除草", "砍", "砸"))
        if wants_water:
            dest_map = cur if cur in ("Farm", "Greenhouse") else (ready[0]["map_name"] if ready else cur)
            return _out(cur, "exact_local_entity" if dest_map == cur else "cross_map_known_entity",
                        "farming", "water_crops", intent,
                        DestinationSpec(map_name=dest_map, area_type="farm_crop_area"),
                        "move_to_area" if dest_map == cur else "cross_map_then_act",
                        "local_primitive", "water_crops", {"count": 300}, repeat=1, obstacles=obstacles)
        if wants_clean:
            dest_map = cur if cur in ("Farm", "Greenhouse") else (ready[0]["map_name"] if ready else cur)
            return _out(cur, "exact_local_entity" if dest_map == cur else "cross_map_known_entity",
                        "farming", "clear_debris", intent,
                        DestinationSpec(map_name=dest_map, area_type="farm_crop_area"),
                        "move_to_area" if dest_map == cur else "cross_map_then_act",
                        "local_primitive", "use_tool", {"tool": "scythe"}, repeat=1, obstacles=obstacles)
        if not ready:
            return _out(cur, "escalate_to_main_llm", "farming", "ready_crop", intent,
                        DestinationSpec(map_name=cur, area_type="no_ready_crop"), "none", "escalate_main_llm", "none",
                        escalation_reason="真实地图里没有成熟可收获的作物（可能已收完或还没长好）",
                        needs_escalation=True, notes=["no_ready_crop"], obstacles=obstacles)
        target = ready[0]
        dest_map = str(target["map_name"])
        return _out(cur, "exact_local_entity" if dest_map == cur else "cross_map_known_entity",
                    "farming", "ready_crop", intent,
                    DestinationSpec(map_name=dest_map, area_type="farm_crop_area",
                                    target_tile=tuple(target["target_tile"]) if target.get("target_tile") else None),
                    "move_to_tile" if dest_map == cur else "cross_map_then_act",
                    "local_primitive", "harvest", {"count": 1}, repeat=1, obstacles=obstacles)

    if kind == "forage":
        maps = brief.get("forage_maps") or []
        if not maps:
            return _out(cur, "escalate_to_main_llm", "foraging", "forage_item", intent,
                        DestinationSpec(map_name=cur, area_type="no_forage"), "none", "escalate_main_llm", "none",
                        escalation_reason="真实地图上没有可采集物（当前可达范围都没有）",
                        needs_escalation=True, notes=["no_forage"], obstacles=obstacles)
        cur_has = next((m for m in maps if str(m.get("map_name")) == cur), None)
        if cur_has is not None:
            return _out(cur, "exact_local_entity", "foraging", "forage_item", intent,
                        DestinationSpec(map_name=cur, area_type=str(cur_has.get("area_type") or "forage_area"),
                                        target_tile=tuple(cur_has["target_tile"]) if cur_has.get("target_tile") else None),
                        "move_to_tile", "local_primitive", "collect_forage", {}, obstacles=obstacles)
        cands = [
            SearchCandidate(map_name=str(m["map_name"]), area_type=str(m.get("area_type") or "forage_area"),
                            target_tile=tuple(m["target_tile"]) if m.get("target_tile") else None,
                            reason=str(m.get("reason") or ""), confidence=round(max(0.35, 0.85 - i * 0.15), 2))
            for i, m in enumerate(maps[:5])
            if m.get("map_name")
        ]
        first = cands[0]
        return _out(cur, "search_candidates_unknown_location", "foraging", "forage_item", intent,
                    DestinationSpec(map_name=first.map_name, area_type=first.area_type,
                                    target_tile=first.target_tile, search_candidates=cands),
                    "cross_map_then_act", "local_primitive", "collect_forage", {},
                    notes=[f"按真实采集物分布巡检 {len(cands)} 个地点"], obstacles=obstacles)

    # ---- 6. 回家睡觉 ----
    if kind == "home" or str(step.get("goal_type")) == "return_and_rest":
        home = (brief.get("home") or {}).get("map_name") or "FarmHouse"
        return _out(cur, "exact_local_entity" if home == cur else "cross_map_known_entity",
                    "return_and_rest", "home", intent,
                    DestinationSpec(map_name=home, area_type="farmhouse_interior"),
                    "move_to_tile" if home == cur else "cross_map_then_act",
                    "local_primitive", "sleep", {}, obstacles=obstacles)

    # ---- 7. 节日 ----
    if kind == "festival":
        fest = brief.get("festival") or {}
        if not fest.get("is_festival"):
            return _out(cur, "escalate_to_main_llm", "festival", "festival_grounds", intent,
                        DestinationSpec(map_name=cur, area_type="not_festival_day"), "none", "escalate_main_llm", "none",
                        escalation_reason="今天不是节日（真实节日状态 false），不需要去节日现场",
                        needs_escalation=True, notes=["not_festival_day"], obstacles=obstacles)
        if not fest.get("map_name"):
            return _out(cur, "escalate_to_main_llm", "festival", "festival_grounds", intent,
                        DestinationSpec(map_name=cur, area_type="festival_map_missing"), "none", "escalate_main_llm", "none",
                        escalation_reason="节日状态为真，但没有真实节日地图快照（需先抓一次 festival_snapshot），不能编造现场",
                        needs_escalation=True, notes=["festival_map_missing"], obstacles=obstacles)
        return _out(cur, "cross_map_known_entity", "festival", str(fest.get("festival_id") or "festival"), intent,
                    DestinationSpec(map_name=str(fest.get("map_name")), area_type="festival_grounds"),
                    "cross_map_then_act", "escalate_main_llm", "none",
                    escalation_reason="节日现场会弹出节日菜单/活动选项，由主 LLM 决策",
                    needs_escalation=True, obstacles=obstacles)

    # ---- 8. 探索 / 兜底 ----
    if kind in ("exploration", "area") or str(step.get("goal_type")) == "area_exploration":
        reach = brief.get("reachable_maps") or {}
        picks = [m for m, h in sorted(reach.items(), key=lambda kv: kv[1]) if m != cur][:4]
        if not picks:
            return _out(cur, "escalate_to_main_llm", "exploration", cur, intent,
                        DestinationSpec(map_name=cur, area_type="no_reachable_map"), "none", "escalate_main_llm", "none",
                        escalation_reason="没有可达的其它地图", needs_escalation=True, obstacles=obstacles)
        return _out(cur, "cross_map_known_entity", "exploration", picks[0], intent,
                    DestinationSpec(map_name=picks[0], area_type="exploration_target",
                                    search_candidates=[
                                        SearchCandidate(map_name=m, area_type="exploration_target", reason="可达地图",
                                                        confidence=round(max(0.3, 0.7 - i * 0.15), 2))
                                        for i, m in enumerate(picks[1:])
                                    ]),
                    "cross_map_then_act", "local_primitive", "explore", {}, obstacles=obstacles)

    return _out(cur, "escalate_to_main_llm", str(step.get("goal_type") or "unknown"), name or kind, intent,
                DestinationSpec(map_name=cur, area_type="needs_clarification"), "none",
                "escalate_main_llm", "none",
                escalation_reason="小计划缺少可接地的真实目标（kind 不明确或索引缺失），交主 LLM 澄清",
                needs_escalation=True, obstacles=obstacles)
