# -*- coding: utf-8 -*-
"""WT v2 服务：输入构建、约束解码模型调用、输出修复与严格校验。"""
from __future__ import annotations

import json
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

from ..schemas_v2 import (
    ArrivalActionSpec,
    DestinationSpec,
    LOCAL_SIMPLE_PRIMITIVES,
    MacroPlanStep,
    RawAuditLogger,
    SearchCandidate,
    WTOutputV2,
)
from .wt_anchor import anchor_location_hint
from .wt_index import GroundedWorldIndex
from .wt_reference import resolve_reference
from .wt_schema import (
    WT_V2_JSON_SCHEMA,
    WT_V2_SYSTEM_PROMPT,
    WTv2ValidationReport,
    _clock_int,
    valid_maps_for_input,
)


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
        request_timeout: float = 120.0,
        audit_logger: Optional[RawAuditLogger] = None,
        constrained_decoding: bool = True,
    ) -> None:
        self.world_index = world_index
        self.endpoint_url = endpoint_url
        self.request_timeout = float(request_timeout)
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
        # 实时状态优先于落盘快照（节日是否开启、当前地图等）
        if "is_festival" in extra and isinstance(brief.get("festival"), dict):
            brief["festival"] = dict(brief["festival"])
            brief["festival"]["is_festival"] = bool(extra["is_festival"])
        # 控长：brief 是 WT 慢的主因（1500+ token 的 prefill），只保留最相关的条目。
        # 这一步不改变语义（都是真实数据里挑最相关的），只是把长尾裁掉。
        for key, limit in (("reachable_maps", 24), ("shops", 6), ("mine_entrances", 4),
                           ("forage_maps", 6), ("crop_maps", 6), ("npc_schedule_candidates", 6),
                           ("pet_candidates", 4), ("fishing_maps", 6)):
            val = brief.get(key)
            if isinstance(val, dict):
                brief[key] = dict(list(val.items())[:limit])
            elif isinstance(val, list):
                brief[key] = val[:limit]
        spots = brief.get("fishing_spots")
        if isinstance(spots, dict):
            brief["fishing_spots"] = {k: (v[:6] if isinstance(v, list) else v) for k, v in list(spots.items())[:6]}
        return brief

    # ---------------- 意图硬约束（模型把 water_shore 误判成 fish 时纠正） ----------------
    def _intent_guard(self, wt_input: Dict[str, Any], step: Any, out: WTOutputV2) -> WTOutputV2:
        try:
            intent = str(getattr(step, "intent_text", "") or "")
            kind = str(getattr(getattr(step, "target_hint", None), "kind", "") or "")
            refill = any(k in intent for k in ("灌水", "灌满", "装水", "补水", "水壶", "喷壶",
                                               "refill", "watering can", "water can"))
            water_crop = any(k in intent for k in ("浇水", "浇地", "浇", "补水"))
            if kind == "water_shore" and refill:
                # 保留模型选的真实岸边站位；没有就取 world_index_brief 里的钓点 stand。
                target = out.destination.target_tile
                if not target:
                    spots = (wt_input.get("world_index_brief") or {}).get("fishing_spots") or {}
                    cur = str(out.map)
                    if cur in spots and spots.get(cur):
                        target = tuple(spots[cur][0].get("stand") or ()) or None
                out.destination.target_tile = target
                out.destination.map_name = str(out.destination.map_name or out.map)
                out.destination.area_type = "water_shore"
                out.arrival_action.primitive_cmd = "refill_can"
                out.arrival_action.execution_owner = "local_primitive"
                out.arrival_action.primitive_args = {}
                out.move_strategy = "move_to_tile" if target else "none"
                out.semantic_intent["intent_type"] = "refill_can"
                out.semantic_intent["target"] = "water_shore"
            elif kind == "crop" and water_crop:
                out.arrival_action.primitive_cmd = "water_crops"
                out.arrival_action.execution_owner = "local_primitive"
                out.arrival_action.primitive_args = {"count": 300}
                out.semantic_intent["intent_type"] = "farming"
                out.semantic_intent["target"] = "water_crops"
        except Exception:  # noqa: BLE001
            pass
        return out

    # ---------------- 输出修复（只在语义明确可修时才动） ----------------
    def _repair_output(self, wt_input: Dict[str, Any], out: WTOutputV2) -> Tuple[WTOutputV2, str]:
        """把"明显自相矛盾"的输出改到合法，而不是直接回退成确定性接地。"""
        try:
            brief = wt_input.get("world_index_brief") or {}
            reachable = valid_maps_for_input(wt_input)
            note = ""
            # 1) 自理类原语不该用 track_entity：有落点 → move_to_tile，没落点 → none
            self_cmds = ("tidy_backpack", "store_items", "ship_item", "sell", "sleep", "wait", "none")
            if str(out.move_strategy) == "track_entity" and not out.destination.target_entity_id:
                if out.destination.target_tile:
                    out.move_strategy = "move_to_tile"
                    note = "自理步骤 track_entity → move_to_tile"
                elif str(out.arrival_action.primitive_cmd) in self_cmds:
                    out.move_strategy = "none"
                    note = "自理步骤 track_entity → none"
                else:
                    out.move_strategy = "move_to_area"
                    note = "track_entity 缺实体 ID → move_to_area"
            # ---- 统一的「动作 + 目的地」解析（唯一优先级，后面的规则不得再改 primitive_cmd）----
            cur_map_now = str((wt_input.get("player_context") or {}).get("map") or "")
            step_now = wt_input.get("macro_step") or {}

            # 移动类"原语"不是动作：移动由 MD 负责
            _MOVE_LIKE = ("move_to", "move_to_tile", "walk_path", "walk_tiles", "track_entity",
                          "track", "goto", "go_to", "travel", "cross_warp")
            if str(out.arrival_action.primitive_cmd) in _MOVE_LIKE:
                note = (note + "；" if note else "") + f"原语 {out.arrival_action.primitive_cmd} 属移动 → none"
                out.arrival_action.primitive_cmd = "none"
                out.arrival_action.primitive_args = {}

            # P1（已移除）：主 LLM 不再指定原语，动作完全由 WT 决定；
            # 旧版 arrive_primitive 契约只保留在脚本兼容层，运行时不再读取。

            action = str(out.arrival_action.primitive_cmd)
            home_map = ""
            if isinstance(brief.get("home"), dict):
                home_map = str(brief["home"].get("map_name") or "")
            fishing_maps = [str(m) for m in (brief.get("fishing_maps") or [])]

            def _chest_map() -> str:
                """真实有箱子的地图：当前图优先，其次所有已知地图（不硬编码）。"""
                idx = getattr(self, "world_index", None)
                store = getattr(idx, "world", None) or idx
                others = list(brief.get("reachable_maps") or brief.get("known_maps") or [])
                cands = [cur_map_now] + [m for m in others if m != cur_map_now]
                for cand in cands:
                    try:
                        payload = store.map_payload(str(cand)) if store is not None else None
                    except Exception:  # noqa: BLE001
                        payload = None
                    if not payload:
                        continue
                    for obj in (payload.get("objects") or []):
                        nm = str(obj.get("name") or "").lower()
                        if "chest" in nm or "箱子" in nm:
                            return str(cand)
                return ""

            # P1.5：NPC/宠物已经接好地点时，不能只升级“让主 LLM 去聊”，要给出 interact；
            # 否则主 LLM 会反复规划“和潘妮聊几句”，永远不会真的打开对话。
            kind_now = str((step_now.get("target_hint") or {}).get("kind") or "")
            area_now = str(out.destination.area_type or "")
            if kind_now in ("npc", "pet") or area_now.startswith("entity_live"):
                name_now = (str((step_now.get("target_hint") or {}).get("name") or "")
                            or str(out.arrival_action.primitive_args.get("target_name") or ""))
                if name_now:
                    # NPC 目的地：当前图真实看到 > 相近时段日程候选 > 可能过期的 live 观测。
                    brief_now = wt_input.get("world_index_brief") or {}
                    local_now = (wt_input.get("local_snapshot") or {}).get("dynamic_entities") or []
                    seen_here = any(str(e.get("name") or "") == name_now and str(e.get("map") or "") == cur_map_now
                                    for e in local_now)
                    schedule_now = brief_now.get("npc_schedule_candidates") or []
                    if seen_here:
                        out.destination.map_name = cur_map_now
                        out.destination.target_tile = None
                    elif schedule_now:
                        first = schedule_now[0]
                        out.destination.map_name = str(first.get("map_name") or out.destination.map_name)
                        out.destination.target_tile = first.get("target_tile")
                    else:
                        live_now = brief_now.get("entity_live_location") or {}
                        if str(live_now.get("name") or "") == name_now and live_now.get("map_name"):
                            out.destination.map_name = str(live_now["map_name"])
                            out.destination.target_tile = None
                    same_map = out.destination.map_name == cur_map_now
                    out.destination.target_entity_id = f"npc:{name_now}"
                    out.destination.target_tile = None
                    out.destination_resolution_mode = "exact_local_entity" if same_map else "cross_map_known_entity"
                    out.move_strategy = "track_entity" if same_map else "cross_map_then_track"
                    out.arrival_action.primitive_cmd = "interact"
                    out.arrival_action.primitive_args = {"npc": name_now}
                    out.arrival_action.execution_owner = "local_primitive"
                    out.arrival_action.repeat_budget = 1
                    out.arrival_action.escalation_reason = ""
                    if isinstance(out.needs_escalation, dict):
                        out.needs_escalation["required"] = False
                        out.needs_escalation["reason"] = ""
                    else:
                        out.needs_escalation.required = False
                        out.needs_escalation.reason = ""
                    action = "interact"
                    note = (note + "；" if note else "") + f"NPC 动作兜底 → interact({name_now})"
            area_now = str(out.destination.area_type or "")
            if area_now == "mine_entrance" and action not in ("enter_mine", "explore_mine"):
                out.arrival_action.primitive_cmd = "enter_mine"
                out.arrival_action.primitive_args = {}
                out.arrival_action.repeat_budget = 1
                out.arrival_action.execution_owner = "local_primitive"
                action = "enter_mine"
                note = (note + "；" if note else "") + "矿洞入口动作兜底 → enter_mine"
            elif area_now == "mine_interior" and action not in ("descend_mine", "explore_mine"):
                out.arrival_action.primitive_cmd = "descend_mine"
                out.arrival_action.primitive_args = {}
                out.arrival_action.repeat_budget = 1
                out.arrival_action.execution_owner = "local_primitive"
                action = "descend_mine"
                note = (note + "；" if note else "") + "矿洞内动作兜底 → descend_mine"
            elif area_now == "farmhouse_interior" and action not in ("sleep", "store_items", "tidy_backpack"):
                out.arrival_action.primitive_cmd = "sleep"
                out.arrival_action.primitive_args = {}
                out.arrival_action.execution_owner = "local_primitive"
                action = "sleep"
                note = (note + "；" if note else "") + "回家动作兜底 → sleep"

            # P2：动作 → 目的地（只由动作推导）
            if action in ("store_items", "tidy_backpack"):
                chest_map = _chest_map()
                if chest_map:
                    same = chest_map == cur_map_now
                    out.destination.map_name = chest_map
                    out.destination.target_tile = None
                    out.destination_resolution_mode = "exact_local_entity" if same else "cross_map_known_entity"
                    out.move_strategy = "none" if same else "cross_map_then_act"
                    note = (note + "；" if note else "") + f"{action} 目的地 → 有箱子的 {chest_map}"
            elif action == "sleep":
                if home_map:
                    same = home_map == cur_map_now
                    out.destination.map_name = home_map
                    out.destination.target_tile = None
                    out.destination_resolution_mode = "exact_local_entity" if same else "cross_map_known_entity"
                    out.move_strategy = "none" if same else "cross_map_then_act"
                    note = (note + "；" if note else "") + f"sleep 目的地 → {home_map}"
            elif action == "fish":
                if fishing_maps and out.destination.map_name not in fishing_maps:
                    target = cur_map_now if cur_map_now in fishing_maps else fishing_maps[0]
                    same = target == cur_map_now
                    out.destination.map_name = target
                    out.destination.target_tile = None
                    out.destination_resolution_mode = "exact_local_entity" if same else "cross_map_known_entity"
                    out.move_strategy = "move_to_tile" if same else "cross_map_then_act"
                    note = (note + "；" if note else "") + f"fish 目的地 → 可钓地图 {target}"
            elif action in ("none", "", "None"):
                kind_now = str((step_now.get("target_hint") or {}).get("kind") or "")
                if kind_now == "water_shore" and fishing_maps:
                    target = cur_map_now if cur_map_now in fishing_maps else fishing_maps[0]
                    if out.destination.map_name not in fishing_maps:
                        same = target == cur_map_now
                        out.destination.map_name = target
                        out.destination.target_tile = None
                        out.destination_resolution_mode = "exact_local_entity" if same else "cross_map_known_entity"
                        out.move_strategy = "move_to_tile" if same else "cross_map_then_act"
                        note = (note + "；" if note else "") + f"water_shore 对齐到可钓地图 {target}"

            # 2) exact_local_entity 却指到别的地图：改成 cross_map_known_entity（地图真实可达时）
            if (str(out.destination_resolution_mode) == "exact_local_entity"
                    and out.destination.map_name
                    and out.destination.map_name != cur_map_now
                    and (not reachable or out.destination.map_name in reachable)):
                out.destination_resolution_mode = "cross_map_known_entity"
                note = (note + "；" if note else "") + "exact_local_entity 指向别图 → cross_map_known_entity"

            # 3) 目的地必须真实可达
            if reachable and out.destination.map_name and out.destination.map_name not in reachable:
                out.destination.map_name = cur_map_now
                out.destination.target_tile = None
                note = (note + "；" if note else "") + f"目的地不在可达集合 → 回当前地图 {cur_map_now}"

            # 4) 终局：没有可执行动作就不能伪装成完成
            goal_type_now = str(step_now.get("goal_type") or "")
            pure_arrival = (goal_type_now == "area_exploration"
                            and str(out.move_strategy) in ("move_to_tile", "move_to_area", "cross_map_then_act"))
            if (str(out.arrival_action.primitive_cmd) in ("none", "", "None")
                    and not pure_arrival
                    and str(out.destination_resolution_mode) != "escalate_to_main_llm"):
                out.destination_resolution_mode = "escalate_to_main_llm"
                out.arrival_action.execution_owner = "escalate_main_llm"
                out.needs_escalation = {"required": True, "reason": "WT 未给出可执行动作（none）"}
                out.destination.map_name = None
                out.destination.target_tile = None
                out.move_strategy = "none"
                note = (note + "；" if note else "") + "无动作可执行 → escalate_to_main_llm"

            return out, note
        except Exception as exc:  # noqa: BLE001
            return out, f"修复异常 {type(exc).__name__}: {exc}"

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
            # 自理类原语（整理背包/存箱/出货/睡觉/等待）不需要追踪任何实体
            self_action = str(output.arrival_action.primitive_cmd) in (
                "tidy_backpack", "store_items", "ship_item", "sell", "sleep", "wait", "none",
            )
            # 只有"追踪实体"才强制要有真实实体 ID；本地作物/岸边/床这些是 tile 目标
            if (output.move_strategy == "track_entity" or eid) and not self_action:
                if not eid or eid not in local_ent_ids:
                    errors.append(f"exact_local_entity 目标 ID 不存在于当前地图: {eid!r}")
        for obj in output.relevant_objects:
            if str(obj.get("id")) not in local_obj_ids:
                errors.append(f"relevant_objects 幻觉 ID: {obj.get('id')}")
        for ent in output.dynamic_entities_summary:
            if str(ent.get("id")) not in local_ent_ids:
                errors.append(f"dynamic_entities_summary 幻觉 ID: {ent.get('id')}")
        if (str(output.arrival_action.primitive_cmd) in ("none", "", "None")
                and str(output.destination_resolution_mode) != "escalate_to_main_llm"
                and str(output.move_strategy) not in ("move_to_tile", "move_to_area", "cross_map_then_act",
                                                      "cross_map_then_track", "track_entity")):
            errors.append("没有可执行动作（none）也没有移动：必须 escalate_to_main_llm")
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
        # 不做"确定性前置升级"：背包满/时间紧这些事实已经放进 brief（free_slots/clock/health），
        # 由模型自己判断该不该升级，再由主 LLM 决定怎么做。
        if self.endpoint_url:
            try:
                raw = self._call_constrained_local_model(wt_input)
            except Exception as exc:  # noqa: BLE001
                self.audit.record("wt_v2", f"<request failed: {exc}>", False, [str(exc)], step.step_id)
                self.last_mode = "fallback_model_unreachable"
                fb = anchor_location_hint(wt_input, resolve_reference(wt_input))
                return fb, self.validate_output(wt_input, fb)
            out = self._parse_wt_json(raw)
            if out is None:
                self.audit.record("wt_v2", raw, False, ["WT v2 JSON 解析失败"], step.step_id)
                fallback = anchor_location_hint(wt_input, resolve_reference(wt_input))
                self.last_mode = "fallback_parse_error"
                return fallback, self.validate_output(wt_input, fallback)
            out, repaired = self._repair_output(wt_input, out)
            out = anchor_location_hint(wt_input, out)
            out = self._intent_guard(wt_input, step, out)
            report = self.validate_output(wt_input, out)
            if repaired:
                report = WTv2ValidationReport(report.valid, list(report.errors) + [f"已自动修复：{repaired}"])
            self.audit.record("wt_v2", raw, report.valid, report.errors, step.step_id)
            if not report.valid:
                self.last_mode = "fallback_validation_error"
                fb = anchor_location_hint(wt_input, resolve_reference(wt_input))
                return fb, self.validate_output(wt_input, fb)
            self.last_mode = "model"
            return out, report

        self.last_mode = "deterministic"
        ref = anchor_location_hint(wt_input, resolve_reference(wt_input))
        return ref, self.validate_output(wt_input, ref)

    def _call_constrained_local_model(self, wt_input: Dict[str, Any]) -> str:
        payload: Dict[str, Any] = {
            "model": self.model_name,
            "temperature": 0.0,
            "max_tokens": 384,
            "messages": [
                {"role": "system", "content": WT_V2_SYSTEM_PROMPT},
                {"role": "user", "content": json.dumps(wt_input, ensure_ascii=False, separators=(",", ":"))},
            ],
            # Qwen3 默认会先输出  thinking…<｜end▁of▁thinking｜> 再给 JSON；llama-server(--jinja) 认这个字段，
            # 本地 python 服务会忽略它。关掉思考后同一个请求从 33s 降到 ~2s。
            "chat_template_kwargs": {"enable_thinking": False},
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
        with urllib.request.urlopen(req, timeout=float(getattr(self, "request_timeout", 60.0))) as resp:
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
