"""WT v3 单入口服务：严格校验 + 纯物理坐标锚定，零静默改写。"""
from __future__ import annotations

import json
import urllib.request
from typing import Any, Callable, Dict, List, Optional, Tuple

from ..schemas_v2 import (
    ArrivalActionSpec,
    ContractError,
    DestinationSpec,
    MacroPlanStep,
    RawAuditLogger,
    SearchCandidate,
    WTOutputV2,
)
from .wt_index import GroundedWorldIndex
from .wt_schema import (
    WT_V2_JSON_SCHEMA,
    WT_V3_SYSTEM_PROMPT,
    WTv2ValidationReport,
    _clock_int,
    valid_maps_for_input,
)
from .wt_taxonomy import KIND_TO_PRIMITIVES, LOCAL_PRIMITIVES, PRIMITIVE_REQUIRED_TOOL

class WTError(RuntimeError):
    """WT 链路基类异常：调用方必须显式处理，禁止吞掉后继续执行。"""

# 区域型原语：target_tile 是区域中心/一角，越界时置空交给执行器按玩家位置补默认区域
AREA_PRIMITIVES = frozenset({
    "clear_area", "harvest", "water_crops", "till_area", "plant_seeds", "collect_forage",
})

class WTUnavailableError(WTError):
    """WT 模型未配置/不可达。"""

class WTRejectedError(WTError):
    """WT 输出被只读校验拒收。errors 即真实错题，必须回传日志与主 LLM。"""

    def __init__(self, errors: List[str], raw_text: str, report: WTv2ValidationReport) -> None:
        super().__init__("; ".join(errors))
        self.errors = list(errors)
        self.raw_text = raw_text
        self.report = report

def _as_bool(value: Any) -> Optional[bool]:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("true", "1", "yes"):
            return True
        if lowered in ("false", "0", "no"):
            return False
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    return None

class WorldTranslatorV3Service:
    """部署：llama-server -m Qwen3-1.7B-WTv3-Q4_K_M.gguf --port 8089 -ngl 99 --ctx-size 4096。"""

    def __init__(
        self,
        world_index: GroundedWorldIndex,
        endpoint_url: Optional[str] = None,
        model_name: str = "Qwen/Qwen3-1.7B",
        request_timeout: float = 120.0,
        audit_logger: Optional[RawAuditLogger] = None,
        constrained_decoding: bool = True,
        live_meta_fn: Optional[Callable[[], Dict[str, Any]]] = None,
    ) -> None:
        self.world_index = world_index
        self.endpoint_url = endpoint_url
        self.request_timeout = float(request_timeout)
        self.model_name = model_name
        self.audit = audit_logger or RawAuditLogger()
        self.constrained_decoding = constrained_decoding
        self._live_meta_fn = live_meta_fn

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
        """装配一条 WT 输入（macro_step/player_context/brief/local_snapshot）。"""
        extra = dict(extra_context or {})
        clock_int = _clock_int(clock)
        ctx: Dict[str, Any] = {
            "map": current_map,
            "position": [int(player_pos[0]), int(player_pos[1])],
            "weather": weather,
            "clock": f"{clock_int // 100:02d}:{clock_int % 100:02d}",
            "inventory_tools": list(inventory_tools),
        }
        for key in ("has_rod", "money", "energy", "max_energy", "health", "max_health", "menu",
                    "is_festival", "in_mine", "mine_level", "free_slots"):
            if key in extra:
                ctx[key] = extra[key]
        return {
            "macro_step": step.to_dict(),
            "player_context": ctx,
            "world_index_brief": self._brief_for_step(step, current_map, weather, clock_int, player_pos=player_pos),
            "local_snapshot": {
                "objects": list(local_objects)[:16],
                "dynamic_entities": list(local_entities)[:12],
            },
        }

    def _brief_for_step(self, step: MacroPlanStep, current_map: str, weather: str, clock: int,
                        player_pos: Optional[Tuple[int, int]] = None) -> Dict[str, Any]:
        brief = self.world_index.build_brief_for_step(step, current_map, weather, clock, player_pos=player_pos)
        for key, limit in (("shops", 10), ("mine_entrances", 4), ("forage_maps", 6), ("crop_maps", 6),
                           ("npc_schedule_candidates", 6), ("pet_candidates", 4), ("fishing_maps", 6)):
            val = brief.get(key)
            if isinstance(val, dict):
                brief[key] = dict(list(val.items())[:limit])
            elif isinstance(val, list):
                brief[key] = val[:limit]
        spots = brief.get("fishing_spots")
        if isinstance(spots, dict):
            brief["fishing_spots"] = {k: (v[:6] if isinstance(v, list) else v) for k, v in list(spots.items())[:6]}
        return brief

    def validate_output(self, wt_input: Dict[str, Any], output: WTOutputV2) -> WTv2ValidationReport:
        """只读硬校验 WT 输出，返回错误清单，绝不修改输出。"""
        errors: List[str] = []
        ctx = wt_input.get("player_context") or {}
        step = wt_input.get("macro_step") or {}
        cur_map = str(ctx.get("map") or "")
        step_id_hint = str(((step.get("target_hint") or {}).get("kind") or ""))
        hint_location = str(((step.get("target_hint") or {}).get("location_hint") or "unknown"))
        reachable = valid_maps_for_input(wt_input)
        known_maps = set(self.world_index.known_maps()) if self.world_index is not None else set()
        snap = wt_input.get("local_snapshot") or {}
        local_obj_ids = {str(o.get("id")) for o in (snap.get("objects") or []) if o.get("id")}
        local_ent_ids = {str(e.get("id")) for e in (snap.get("dynamic_entities") or []) if e.get("id")}

        mode = str(output.destination_resolution_mode)
        dest = output.destination

        if str(output.map) != cur_map:
            errors.append(f"map 字段与真实当前地图不符: {output.map!r} != {cur_map!r}")

        if not isinstance(output.arrival_action.primitive_args, dict):
            errors.append("primitive_args 必须是对象")

        escalating = mode == "escalate_to_main_llm"
        needs_esc = bool((output.needs_escalation or {}).get("required"))
        if escalating != needs_esc:
            errors.append("destination_resolution_mode 与 needs_escalation.required 不一致")
        if output.arrival_action.execution_owner == "escalate_main_llm" and not escalating:
            errors.append("execution_owner=escalate_main_llm 但解析模式不是 escalate_to_main_llm")

        inside_known = cur_map in known_maps if known_maps else True

        if not escalating:
            if not dest.map_name:
                errors.append("非升级模式必须给出 destination.map_name")
            elif reachable and dest.map_name not in reachable:
                errors.append(f"编造不存在/不可达的地图名: {dest.map_name!r}")
            if hint_location not in ("", "unknown") and step_id_hint != "home":
                if hint_location not in reachable:
                    errors.append(f"主 LLM 的 location_hint 不可达: {hint_location!r}")
                elif dest.map_name != hint_location:
                    errors.append(
                        f"目的地与主 LLM 明确给定的 location_hint 不一致: {dest.map_name!r} != {hint_location!r}"
                    )
            if mode == "exact_local_entity" and dest.map_name != cur_map:
                errors.append("exact_local_entity 但目的地不是当前地图")
            if mode == "cross_map_known_entity" and dest.map_name == cur_map:
                errors.append("cross_map_known_entity 但目的地就是当前地图")
            if mode == "search_candidates_unknown_location" and not dest.search_candidates:
                errors.append("search_candidates_unknown_location 必须提供至少 1 个真实候选地点")
        else:
            if not str(output.arrival_action.escalation_reason or "").strip() and not str(
                (output.needs_escalation or {}).get("reason") or ""
            ).strip():
                errors.append("升级模式必须写明 escalation_reason")

        for idx, cand in enumerate(dest.search_candidates):
            if reachable and cand.map_name not in reachable:
                errors.append(f"search_candidates[{idx}] 编造地图: {cand.map_name!r}")
            errors.extend(self._tile_errors(f"search_candidates[{idx}]", cand.map_name, cand.target_tile, known_maps))

        if dest.target_tile is not None:
            errors.extend(self._tile_errors("destination.target_tile", str(dest.map_name or ""), dest.target_tile, known_maps))

        cmd = str(output.arrival_action.primitive_cmd)
        if cmd not in LOCAL_PRIMITIVES:
            errors.append(f"非法本地原语: {cmd!r}")
        if not escalating and cmd == "none":
            errors.append("非升级模式不允许 primitive_cmd=none（无动作必须升级）")

        if cmd != "none" and cmd in KIND_TO_PRIMITIVES.get(step_id_hint, frozenset()):
            pass
        elif cmd != "none" and step_id_hint in KIND_TO_PRIMITIVES:
            errors.append(f"动作与目标类型不一致: kind={step_id_hint!r} 不允许 primitive_cmd={cmd!r}")

        if cmd in PRIMITIVE_REQUIRED_TOOL and not self._has_tool(ctx, PRIMITIVE_REQUIRED_TOOL[cmd]):
            errors.append(f"缺少必需工具 {PRIMITIVE_REQUIRED_TOOL[cmd]}，不允许本地执行 {cmd}")

        if mode == "exact_local_entity":
            eid = dest.target_entity_id
            if output.move_strategy == "track_entity" or eid:
                if not eid:
                    errors.append("exact_local_entity + track_entity 必须给 target_entity_id")
                elif eid not in local_ent_ids:
                    errors.append(f"目标实体不在当前地图真实快照里: {eid!r}")
        elif mode == "cross_map_known_entity" and dest.target_entity_id:
            eid = str(dest.target_entity_id)
            if not eid.startswith(("npc:", "pet:")):
                errors.append(f"跨图实体 ID 必须是 npc:/pet: 前缀: {eid!r}")
            elif eid.split(":", 1)[1] not in self._brief_entity_names(wt_input):
                errors.append(f"跨图实体名称不在真实候选里: {eid!r}")

        for obj in output.relevant_objects:
            oid = str(obj.get("id") or "")
            if oid not in local_obj_ids:
                errors.append(f"relevant_objects 幻觉 ID: {oid!r}")
        for ent in output.dynamic_entities_summary:
            eid = str(ent.get("id") or "")
            if eid not in local_ent_ids:
                errors.append(f"dynamic_entities_summary 幻觉 ID: {eid!r}")

        return WTv2ValidationReport(valid=not errors, errors=errors)

    def _tile_errors(self, label: str, map_name: str, tile: Any, known_maps: set) -> List[str]:
        """校验目标坐标是否落在真实地图范围内。"""
        if tile is None:
            return []
        if not isinstance(tile, (list, tuple)) or len(tile) != 2:
            return [f"{label} 必须是二元坐标: {tile!r}"]
        try:
            x, y = int(tile[0]), int(tile[1])
        except (TypeError, ValueError):
            return [f"{label} 坐标不是整数: {tile!r}"]
        if not map_name:
            return [f"{label} 有坐标但没有地图名"]
        if not self.world_index or not self.world_index.map_size(map_name):
            return [f"{label} 指向的地图没有真实尺寸，坐标无法校验: {map_name!r}"]
        size = self.world_index.map_size(map_name)
        if not (0 <= x < size[0] and 0 <= y < size[1]):
            return [f"{label} 超出真实地图范围: {map_name} ({x},{y}) 尺寸 {size}"]
        return []

    @staticmethod
    def normalize_entity_id(hint_kind: str, entity_id: Any) -> Optional[str]:
        """把 WT 的 target_entity_id 归一化：非实体意图只保留合法的 npc:/pet: ID。"""
        eid = str(entity_id or "").strip()
        if not eid:
            return None
        if str(hint_kind or "") in ("npc", "pet", "animal"):
            return eid
        if eid.startswith(("npc:", "pet:")):
            return eid
        return None

    @staticmethod
    def _has_tool(ctx: Dict[str, Any], tool: str) -> bool:
        """判断玩家背包里是否真有指定工具。"""
        wanted = tool.lower()
        if wanted == "fishingrod" and ctx.get("has_rod") is not None:
            if not ctx.get("has_rod"):
                return False
        for raw in ctx.get("inventory_tools") or []:
            name = str(raw).strip().lower()
            if not name:
                continue
            if wanted in name or (wanted == "wateringcan" and ("喷壶" in name or "水壶" in name)):
                return True
            if wanted == "axe" and "斧" in name:
                return True
            if wanted == "pickaxe" and "镐" in name:
                return True
            if wanted == "fishingrod" and ("鱼竿" in name or "rod" in name):
                return True
        return False

    @staticmethod
    def _brief_entity_names(wt_input: Dict[str, Any]) -> set:
        """收集 brief 里真实出现过的 NPC/宠物名字。"""
        brief = wt_input.get("world_index_brief") or {}
        names = set()
        for key in ("npc_schedule_candidates", "pet_candidates"):
            for c in brief.get(key) or []:
                if c.get("name"):
                    names.add(str(c["name"]))
        live = brief.get("entity_live_location") or {}
        if live.get("name"):
            names.add(str(live["name"]))
        # 注意：不能把 macro_step.target_hint.name 加进来。那是主 LLM 给的意图描述，
        # 不是真实世界索引里的实体名；放进白名单会让"编造不存在的 NPC 名"通过校验。
        return names

    def bind_live_coordinates(self, out: WTOutputV2) -> WTOutputV2:
        """只给合法输出补实时坐标，不改地图、动作与归属。"""
        cmd = str(out.arrival_action.primitive_cmd)
        dest = out.destination
        if dest.target_tile:
            return out
        if cmd == "pet_animal":
            meta = (self._live_meta_fn() if self._live_meta_fn else None) or {}
            pets = list(meta.get("pets") or [])
            target_id = str(dest.target_entity_id or "")
            want = target_id.split(":", 1)[1] if ":" in target_id else str(
                (out.arrival_action.primitive_args or {}).get("target_name") or ""
            )
            if not want:
                return out
            pet = next((p for p in pets if want in str(p.get("name") or "")), None)
            if pet is not None and pet.get("x") is not None and pet.get("y") is not None:
                if str(pet.get("location") or "") in ("", str(out.map)):
                    dest.target_tile = (int(pet["x"]), int(pet["y"]))
        elif cmd == "ship_items":
            if self.world_index is not None:
                bin_tile = self.world_index.shipping_bin_tile("Farm")
                if bin_tile:
                    dest.target_tile = (int(bin_tile[0]), int(bin_tile[1]))
        return out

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
        """调用 WT 模型并硬校验；拒收抛 WTRejectedError。"""
        wt_input = self.build_input(
            step, current_map, player_pos, weather, clock,
            inventory_tools, local_objects, local_entities, extra_context,
        )
        if not self.endpoint_url:
            raise WTUnavailableError("WT 端点未配置：禁止用确定性规则冒充模型输出")

        try:
            raw = self._call_constrained_local_model(wt_input)
        except Exception as exc:
            self.audit.record("wt_v3", f"<request failed: {type(exc).__name__}: {exc}>", False, [str(exc)], step.step_id)
            raise WTUnavailableError(f"WT 模型调用失败: {type(exc).__name__}: {exc}") from exc

        out = self._parse_wt_json(raw, step.step_id)
        # 商店/设施类目标：WT 会把 handler/action 写进 target_entity_id，
        # 而跨图实体校验只认 npc:/pet:。非实体目标统一归一化成 None，避免连续误杀。
        hint_kind = str(((wt_input.get("macro_step") or {}).get("target_hint") or {}).get("kind") or "")
        out.destination.target_entity_id = self.normalize_entity_id(hint_kind, out.destination.target_entity_id)
        cmd0 = str(out.arrival_action.primitive_cmd)
        # 探索类目标落到不存在/临时地图（例如夜市里的 Temp）时，收敛为探索当前地图：
        # 不是替玩家决定玩法，只是把“未知地图上的 explore”变成合法动作，避免无意义拒收。
        if cmd0 == "explore" and out.destination.map_name and self.world_index is not None:
            if self.world_index.map_size(str(out.destination.map_name)) is None:
                out.map = current_map
                out.destination.map_name = current_map
                out.destination.target_tile = (int(player_pos[0]), int(player_pos[1]))
        if (cmd0 == "fish" or cmd0 in AREA_PRIMITIVES) and out.destination.map_name \
                and out.destination.target_tile is not None and self.world_index is not None:
            size = self.world_index.map_size(str(out.destination.map_name))
            tx, ty = out.destination.target_tile[0], out.destination.target_tile[1]
            if size and not (0 <= int(tx) < size[0] and 0 <= int(ty) < size[1]):
                out.destination.target_tile = None
        report = self.validate_output(wt_input, out)
        self.audit.record("wt_v3", raw, report.valid, report.errors, step.step_id)
        if not report.valid:
            raise WTRejectedError(report.errors, raw, report)
        try:
            return self.bind_live_coordinates(out), report
        except (TypeError, ValueError) as exc:
            raise WTRejectedError([f"物理坐标锚定失败: {exc}"], raw, report) from exc

    def _call_constrained_local_model(self, wt_input: Dict[str, Any]) -> str:
        """按 json_schema 约束解码调用本地 WT 服务。"""
        payload: Dict[str, Any] = {
            "model": self.model_name,
            "temperature": 0.0,
            "max_tokens": 768,
            "messages": [
                {"role": "system", "content": WT_V3_SYSTEM_PROMPT},
                {"role": "user", "content": json.dumps(wt_input, ensure_ascii=False, separators=(",", ":"))},
            ],
            "chat_template_kwargs": {"enable_thinking": False},
        }
        if self.constrained_decoding:
            payload["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "WTOutputV3", "strict": True, "schema": WT_V2_JSON_SCHEMA},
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
        with urllib.request.urlopen(req, timeout=self.request_timeout) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        content = body["choices"][0]["message"]["content"]
        if not isinstance(content, str) or not content.strip():
            raise WTError("WT 模型返回空 content")
        if body["choices"][0].get("finish_reason") == "length":
            raise WTError("WT 输出被 max_tokens 截断（finish_reason=length）")
        return content

    def _parse_wt_json(self, raw_json: str, step_id: str) -> WTOutputV2:
        """严格反序列化 WT JSON，契约违规直接抛错。"""
        try:
            d = json.loads(raw_json)
        except Exception as exc:
            self.audit.record("wt_v3_parse", raw_json, False, [f"JSON 解析失败: {exc}"], step_id)
            raise WTRejectedError([f"WT JSON 解析失败: {type(exc).__name__}: {exc}"], raw_json,
                                  WTv2ValidationReport(False, [str(exc)])) from exc
        try:
            if not isinstance(d, dict):
                raise ContractError(f"顶层必须是对象，实际 {type(d).__name__}")
            dest_d = d["destination"]
            arr_d = d["arrival_action"]
            cands = [
                SearchCandidate(
                    map_name=str(c["map_name"]),
                    area_type=str(c["area_type"]),
                    target_tile=tuple(c["target_tile"]) if c.get("target_tile") else None,
                    reason=str(c.get("reason") or ""),
                    confidence=float(c["confidence"]) if c.get("confidence") is not None else 0.5,
                )
                for c in (dest_d.get("search_candidates") or [])
            ]
            tile = dest_d.get("target_tile")
            return WTOutputV2(
                schema_version=int(d["schema_version"]),
                map=str(d["map"]),
                destination_resolution_mode=d["destination_resolution_mode"],
                semantic_intent=dict(d["semantic_intent"]),
                destination=DestinationSpec(
                    map_name=dest_d.get("map_name"),
                    area_type=str(dest_d["area_type"]),
                    target_tile=(int(tile[0]), int(tile[1])) if tile else None,
                    target_entity_id=dest_d.get("target_entity_id"),
                    entry_portal_id=dest_d.get("entry_portal_id"),
                    search_candidates=cands,
                ),
                move_strategy=d["move_strategy"],
                arrival_action=ArrivalActionSpec(
                    execution_owner=arr_d["execution_owner"],
                    primitive_cmd=str(arr_d["primitive_cmd"]),
                    primitive_args=dict(arr_d.get("primitive_args") or {}),
                    repeat_budget=int(arr_d.get("repeat_budget") or 0),
                    escalation_reason=str(arr_d.get("escalation_reason") or ""),
                ),
                relevant_objects=list(d["relevant_objects"]),
                dynamic_entities_summary=list(d["dynamic_entities_summary"]),
                environment_summary=dict(d["environment_summary"]),
                needs_escalation=dict(d["needs_escalation"]),
            )
        except (ContractError, KeyError, TypeError, ValueError) as exc:
            message = f"WT 契约违规: {type(exc).__name__}: {exc}"
            self.audit.record("wt_v3_parse", raw_json, False, [message], step_id)
            raise WTRejectedError([message], raw_json, WTv2ValidationReport(False, [message])) from exc
