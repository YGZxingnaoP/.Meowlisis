# -*- coding: utf-8 -*-
"""v2 执行器：把 WorldTranslator v2 的四态接地结果落到真实的 52 个 Mod 原语上。

职责边界：
- 只做"去 → 走到 → 到达后简单原语"，不擅自处理对话/商店/节日菜单；
- 遇到复杂界面、缺前提、全部候选落空 -> 立即返回 needs_escalation，交主 LLM；
- 单图移动优先用 MD v3（若注入），否则用 Mod 自带 A*（move_to / travel_to）；
- 所有坐标/地点名都来自 WT 输出（本身已过真实索引校验），不在这里造坐标。
"""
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
            result.ok = True
            return finish()

        complex_menu = self._complex_menu(meta)
        if complex_menu:
            result.needs_escalation = True
            result.escalation_reason = f"当前已有复杂界面 {complex_menu}，交主 LLM 决策"
            result.ok = True
            return finish()

        # 节日现场不是普通地图：必须走 festival enter，进去后立刻交主 LLM 选活动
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

        # 搜索巡检：按真实候选顺序逐图找，命中即追踪 + 原语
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

        # 纯到达步骤（WT 没给动作，但目的地是另一张图）：执行器负责走过去即可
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
                result.ok = True
                return finish()
            result.ok = self._run_primitive(wt, step, result, progress, target_tile=tile, target_name=entity_name)
            self._apply_owner(wt, result)
            return finish()

        # 宠物/动物：WT 常常只给"摸摸它"而不给坐标 → 用实时宠物索引补上坐标，
        # 由 MoveDecision 走到它旁边，再发 interact（否则 Mod 会因缺 x,y 直接拒绝）。
        # 宠物/动物会走动：滚动重读实时位置，贴近到相邻格再交互（最多 3 轮）
        if kind in ("pet", "animal") and wt.arrival_action.primitive_cmd in ("pet_animal", "interact", "collect_forage"):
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
                    # 走到"它旁边可站的一格"，不要往宠物身上走（宠物占格，MD 会走不过去）
                    stand = self._adjacent_stand(self._map(self._meta()), ptile)
                    if not stand:
                        if progress:
                            progress(f"{entity_name} 周围没有可站格，直接尝试交互")
                    elif not self._walk_to(stand, result, progress):
                        if progress:
                            progress(f"走到 {stand} 失败：{result.message[:60]}")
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

        if wt.arrival_action.primitive_cmd == "fish" and not tile:
            # WT 只给“水边”没给站位：先问游戏实时 fishing_spots，MD 走到真实岸点再抛竿。
            tile = self._repair_fish_tile(dest_map or self._map(meta), self._pos(meta), progress)
        if tile and wt.move_strategy in ("move_to_tile", "cross_map_then_act", "move_to_area"):
            # 钓点来自数据导出，实时地图上可能不可站：先按「实时可站 + 可达」重选
            if wt.arrival_action.primitive_cmd == "fish":
                tile = self._repair_fish_tile(dest_map or self._map(meta), tile, progress) or tile
            if not self._walk_to(tile, result, progress):
                return finish()
        result.ok = self._run_primitive(wt, step, result, progress, target_tile=tile)
        self._apply_owner(wt, result)
        return finish()
