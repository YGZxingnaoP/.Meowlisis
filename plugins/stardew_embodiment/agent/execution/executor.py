"""v2 执行器：把 WorldTranslator v2 的四态接地结果落到真实的 52 个 Mod 原语上。"""
from __future__ import annotations

import time
from typing import Any, Dict, List, Optional, Tuple

from ..schemas_v2 import MacroPlanStep, WTOutputV2

from .exec_base import ExecutorBaseMixin
from .exec_places import ExecutorPlacesMixin
from .exec_primitives import ExecutorPrimitivesMixin
from .exec_types import ExecResult, ProgressFn

class StardewExecutorV2(ExecutorBaseMixin, ExecutorPrimitivesMixin, ExecutorPlacesMixin):
    def execute(self, wt: WTOutputV2, step: Optional[MacroPlanStep] = None,
                on_progress: Optional[ProgressFn] = None) -> ExecResult:
        started = time.time()
        result = ExecResult(mode=str(wt.destination_resolution_mode))
        progress = on_progress
        meta = self._meta()
        result.final_map = self._map(meta)
        result.final_pos = self._pos(meta)

        def finish() -> ExecResult:
            meta2 = self._meta()
            result.final_map = self._map(meta2)
            result.final_pos = self._pos(meta2)
            result.elapsed_sec = time.time() - started
            return result

        if wt.destination_resolution_mode == "escalate_to_main_llm" or (
            wt.arrival_action.execution_owner == "escalate_main_llm" and wt.move_strategy == "none"
        ):
            result.needs_escalation = True
            result.escalation_reason = (
                wt.arrival_action.escalation_reason
                or (wt.needs_escalation or {}).get("reason")
                or "需主 LLM 决策"
            )
            # 升级不是成功：ok=True 会让主 LLM 把“没做的事”当成已完成。
            result.ok = False
            return finish()

        complex_menu = self._complex_menu(meta)
        if complex_menu:
            result.needs_escalation = True
            result.escalation_reason = f"当前已有复杂界面 {complex_menu}，交主 LLM 决策"
            result.ok = True
            return finish()

        if str(wt.destination.area_type) == "festival_grounds":
            if progress:
                progress("进入节日现场")
            resp = self._command("festival", {"action": "enter"}, timeout=600.0)
            result.steps += 1
            result.action = "festival_enter"
            result.message = str(resp.get("result") or "")[:200]
            result.ok = bool(resp.get("ok"))
            result.needs_escalation = True
            result.escalation_reason = (
                wt.arrival_action.escalation_reason
                or "已进入节日现场，节日菜单/活动由主 LLM 选择"
            )
            return finish()

        dest_map = str(wt.destination.map_name or "")
        tile = tuple(wt.destination.target_tile) if wt.destination.target_tile else None
        entity_name = ""
        if wt.destination.target_entity_id and ":" in str(wt.destination.target_entity_id):
            entity_name = str(wt.destination.target_entity_id).split(":", 1)[1]
        entity_name = entity_name or str(wt.arrival_action.primitive_args.get("target_name") or "")
        kind = "pet" if str(wt.arrival_action.primitive_cmd) == "pet_animal" else "npc"

        if wt.destination_resolution_mode == "search_candidates_unknown_location":
            cands: List[Dict[str, Any]] = [{"map_name": dest_map, "target_tile": tile}]
            cands += [{"map_name": c.map_name, "target_tile": c.target_tile} for c in wt.destination.search_candidates]
            seen: List[str] = []
            for cand in cands:
                m = str(cand.get("map_name") or "")
                if not m or m in seen:
                    continue
                seen.append(m)
                result.searched.append(m)
                if not self._travel(m, result, progress):
                    continue
                found = self._find_entity(self._meta(), kind, entity_name)
                if not found:
                    time.sleep(0.5)
                    found = self._find_entity(self._meta(), kind, entity_name)
                if found:
                    if self._track(kind, entity_name, result, progress):
                        result.ok = self._run_primitive(wt, step, result, progress, target_tile=None, target_name=entity_name)
                    else:
                        result.message = f"在 {m} 发现 {entity_name} 但没追上"
                    return finish()
            result.needs_escalation = True
            result.escalation_reason = f"巡检完 {len(seen)} 个真实候选地点仍未找到 {entity_name or '目标'}，交主 LLM"
            result.ok = True
            return finish()

        if str(wt.arrival_action.primitive_cmd) == "sleep":
            game_s = meta.get("game") or {}
            player_s = meta.get("player") or {}
            try:
                clock_s = int(game_s["time"])
                energy_s = int(player_s["energy"])
            except (KeyError, TypeError, ValueError):
                clock_s, energy_s = 2200, 0
            if 600 <= clock_s < 2000 and energy_s > 40:
                result.needs_escalation = True
                result.escalation_reason = (
                    f"现在是 {clock_s // 100:02d}:{clock_s % 100:02d}、体力 {energy_s}，不是睡觉时间（未浪费时间回家）"
                )
                result.ok = False
                return finish()

        if (str(wt.arrival_action.primitive_cmd) in ("none", "")
                and dest_map and dest_map != self._map(self._meta())):
            if progress:
                progress(f"这一步只是到达 {dest_map}，先过去")
            if not self._travel(dest_map, result, progress):
                return finish()
            result.action = "travel"
            result.ok = True
            return finish()

        if dest_map and dest_map != self._map(meta):
            if not self._travel(dest_map, result, progress):
                return finish()

        if entity_name and (wt.move_strategy == "track_entity" or (wt.move_strategy == "cross_map_then_track" and entity_name)):
            if not self._track(kind, entity_name, result, progress):
                result.needs_escalation = True
                result.escalation_reason = f"到了 {dest_map} 但追不到 {entity_name or '目标实体'}，交主 LLM"
                return finish()
            # NPC 会走：track 结束后用它的实时坐标交互，不能用 WT 当初的静态 tile
            live = self._live_entity(entity_name) or self._find_entity(self._meta(), kind, entity_name)
            if live:
                pos = live.get("position") or [live.get("x"), live.get("y")]
                if isinstance(pos, (list, tuple)) and len(pos) >= 2 and pos[0] is not None:
                    tile = (int(pos[0]), int(pos[1]))
            result.ok = self._run_primitive(wt, step, result, progress, target_tile=tile, target_name=entity_name)
            self._apply_owner(wt, result)
            return finish()

        if kind in ("pet", "animal") and wt.arrival_action.primitive_cmd in ("pet_animal", "interact", "collect_forage"):
            ptile = tile
            tried_stands: set = set()
            for round_i in range(3):
                pet = self._live_pet(entity_name)
                if not pet or not pet.get("tile"):
                    break
                pet_map = str(pet.get("map") or "")
                if pet_map and pet_map != self._map(self._meta()):
                    if progress:
                        progress(f"宠物在 {pet_map}{pet['tile']}，跨图过去（第 {round_i+1} 轮）")
                    if not self._travel(pet_map, result, progress):
                        return finish()
                ptile = tuple(pet["tile"])
                if progress:
                    progress(f"宠物实时位置 {pet_map}{ptile}（第 {round_i+1} 轮）")
                me0 = self._pos(self._meta())
                if abs(ptile[0] - me0[0]) + abs(ptile[1] - me0[1]) > 1:
                    stands = self._adjacent_stands(self._map(self._meta()), ptile,
                                                   exclude=tried_stands)
                    moved = False
                    for stand in stands[:4]:
                        tried_stands.add(stand)
                        if progress:
                            progress(f"走到 {entity_name or '宠物'} 旁边 {stand}")
                        if self._walk_to(stand, result, progress):
                            moved = True
                            break
                    if not moved:
                        if progress:
                            progress(f"{entity_name} 周围可站格都走不到，提前放弃")
                        break
                now = self._live_pet(entity_name)
                me = self._pos(self._meta())
                if now and now.get("tile"):
                    nt = tuple(now["tile"])
                    if abs(nt[0] - me[0]) + abs(nt[1] - me[1]) <= 1:
                        ptile = nt
                        break
                    ptile = nt
                if abs(ptile[0] - me[0]) + abs(ptile[1] - me[1]) <= 1:
                    break
            if ptile is None:
                result.needs_escalation = True
                result.escalation_reason = f"拿不到 {entity_name or '宠物'} 的实时坐标，交主 LLM"
                return finish()
            me = self._pos(self._meta())
            if abs(ptile[0] - me[0]) + abs(ptile[1] - me[1]) > 1:
                # 站格都走不到时不能硬调 Mod interact：Mod 会因“禁止内部寻路”直接失败。
                result.needs_escalation = True
                result.escalation_reason = (
                    f"追不到 {entity_name or '宠物'}：最近可站格走不到，距离仍 >1，交主 LLM"
                )
                return finish()
            result.ok = self._run_primitive(wt, step, result, progress, target_tile=ptile, target_name=entity_name)
            self._apply_owner(wt, result)
            return finish()

        if not tile and kind in ("pet", "animal"):
            pet = self._live_pet(entity_name)
            if pet and pet.get("tile"):
                pet_map = str(pet.get("map") or "")
                if pet_map and pet_map != self._map(meta):
                    if progress:
                        progress(f"宠物在 {pet_map}{pet['tile']}，先跨图过去")
                    if not self._travel(pet_map, result, progress):
                        return finish()
                    meta = self._meta()
                tile = tuple(pet["tile"])
                if progress:
                    progress(f"宠物实时位置 {pet_map}{tile}")

        fish_dir: Optional[int] = None
        if wt.arrival_action.primitive_cmd == "fish":
            cur_m = dest_map or self._map(self._meta())
            repaired = self._repair_fish_tile(cur_m, tile or self._pos(meta), progress)
            if repaired is not None:
                tile, fish_dir = repaired
        area_cmds = {"water_crops", "harvest", "plant_seeds", "till_area", "clear_area"}
        if (tile and wt.move_strategy in ("move_to_tile", "cross_map_then_act", "move_to_area")
                and wt.arrival_action.primitive_cmd not in area_cmds):
            walk_target = tile
            if wt.arrival_action.primitive_cmd in (
                "interact", "pet_animal", "chop_tree", "mine_rock", "use_tool",
                "store_items", "tidy_backpack", "ship_items"
            ):
                stand = self._adjacent_stand(self._map(self._meta()), tile)
                if stand is not None:
                    walk_target = stand
            if not self._walk_to(walk_target, result, progress):
                return finish()
        result.ok = self._run_primitive(wt, step, result, progress, target_tile=tile, target_dir=fish_dir)
        self._apply_owner(wt, result)
        return finish()
